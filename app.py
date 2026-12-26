#!/usr/bin/env python3
"""
Clip Cutter by TAG - cut clips from very large video and audio files on a Mac,
or take sections out and save what is left as one file.

Install (one line, Intel and Apple Silicon):

  python3 -m pip install sounddevice "imageio-ffmpeg==0.4.9; platform_machine=='x86_64'" "imageio-ffmpeg==0.6.0; platform_machine=='arm64'"

Run:

  python3 app.py

imageio-ffmpeg supplies a ready-made ffmpeg, so Homebrew is not needed. If
ffmpeg is already installed (Homebrew or otherwise), that one is used instead.
sounddevice is only for hearing audio in the preview; everything else works
without it.

The file is never loaded into memory: ffmpeg seeks to the requested spot and
streams small preview frames through a pipe.
"""

import array
import glob
import importlib.util
import json
import math
import operator
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque

try:
    import tkinter as tk
    from tkinter import filedialog, font, messagebox, ttk
except ImportError:
    sys.exit("This Python has no tkinter. Install Python from https://www.python.org/downloads/macos/ "
             "and run this again.")

IS_MAC = sys.platform == "darwin"
APP_NAME = "Clip Cutter"
VIDEO_EXTS = ("mp4", "mov", "m4v", "mkv")
AUDIO_EXTS = ("mp3", "m4a", "wav", "aac", "aif", "aiff", "flac", "caf", "ogg", "opus")
INSTALL_LINE = ("python3 -m pip install sounddevice "
                "\"imageio-ffmpeg==0.4.9; platform_machine=='x86_64'\" "
                "\"imageio-ffmpeg==0.6.0; platform_machine=='arm64'\"")
MIN_CLIP = 0.05
FADE = 0.008                                 # seconds of fade at a join, so it never clicks
RUN_UP = 0.3                                # start reading this much early: the first moments of a seek can be silent
SAMPLE_RATE = 48000

# Colors from the TAG palette: silver, white, ink, slate and teal
BG, PANEL, FIELD, LINE = "#E6EBEE", "#F8FAFB", "#FFFFFF", "#C5CFD6"
TEXT, MUTED, ACCENT, ACCENT_HI = "#20293A", "#566575", "#2D5D73", "#347289"
TEAL, TINT, WARN = "#418FA2", "#D5E5EA", "#94530A"
GONE, GONE_LINE = "#F3E6DA", "#D8B48E"       # sections that are cut out
INK = "#141B27"                              # behind the big waveform


# ---------------------------------------------------------------- helpers

def find_ffmpeg():
    """Return the first ffmpeg that actually starts on this machine, or None."""
    candidates = [shutil.which("ffmpeg"), "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg",
                  os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffmpeg")]
    # Locate the bundled binary directly: importing older imageio_ffmpeg
    # releases fails on Python 3.12+.
    spec = importlib.util.find_spec("imageio_ffmpeg")
    if spec and spec.submodule_search_locations:
        for folder in spec.submodule_search_locations:
            candidates += sorted(glob.glob(os.path.join(folder, "binaries", "ffmpeg-*")))
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            if not os.access(path, os.X_OK):
                os.chmod(path, 0o755)
            if subprocess.run([path, "-version"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=60).returncode == 0:
                return path
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def fmt_time(t, decimals=2):
    scale = 10 ** decimals
    units = int(round(max(0.0, t) * scale))
    secs, frac = divmod(units, scale)
    out = "%d:%02d:%02d" % (secs // 3600, secs // 60 % 60, secs % 60)
    return out + (".%0*d" % (decimals, frac) if decimals else "")


def parse_time(text):
    """Accepts 1:02:03.5, 62:03 or 3723.5. Returns seconds or None."""
    parts = text.strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(re.match(r"^(\d+\.?\d*|\.\d+)$", p.strip()) for p in parts):
        return None
    total = 0.0
    for p in parts:
        total = total * 60 + float(p)
    return total


def next_name(name):
    """Interview_2of30 -> Interview_3of30; Intro_4 -> Intro_5; otherwise ''."""
    m = re.match(r"^(.*?)(\d+)(\s*of\s*)(\d+)(.*)$", name, re.I)
    if m:
        n, total = int(m.group(2)) + 1, int(m.group(4))
        if n > total:
            return ""
        return m.group(1) + str(n).zfill(len(m.group(2))) + m.group(3) + m.group(4) + m.group(5)
    m = re.match(r"^(.*?)(\d+)$", name)
    return m.group(1) + str(int(m.group(2)) + 1).zfill(len(m.group(2))) if m else ""


def safe_filename(name):
    name = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "-", name).strip().lstrip(".")
    return name[:180] or "clip"


def human_size(n):
    return "%.1f GB" % (n / 1e9) if n >= 1e9 else "%.0f MB" % (n / 1e6)


class Media:
    """What we need to know about a file, read from `ffmpeg -i` (no ffprobe)."""

    def __init__(self, ffmpeg, path):
        res = subprocess.run([ffmpeg, "-nostdin", "-hide_banner", "-i", path], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
        info = res.stderr.decode("utf-8", "replace")
        dur = re.search(r"^\s*Duration: (\d+):(\d+):(\d+\.\d+)", info, re.M)
        video = sound = None
        self.audio = []
        for m in re.finditer(r"^\s*Stream #0:(\d+)\S*: (Video|Audio): (.*)$", info, re.M):
            idx, kind, desc = int(m.group(1)), m.group(2), m.group(3)
            if kind == "Video" and video is None and "attached pic" not in desc:
                video = desc
            # "none" = a codec ffmpeg can't identify (e.g. iPhone spatial audio)
            elif kind == "Audio" and not desc.startswith("none"):
                self.audio.append(idx)
                sound = sound or desc
        if not dur or (video is None and not self.audio):
            lines = [l for l in info.strip().splitlines() if "At least one output" not in l]
            raise ValueError(lines[-1].strip() if lines else "No video or sound found in this file.")
        self.path = path
        self.has_video = video is not None
        self.duration = int(dur.group(1)) * 3600 + int(dur.group(2)) * 60 + float(dur.group(3))
        start = re.search(r"^\s*Duration: .*?, start: (-?[\d.]+)", info, re.M)
        self.start = float(start.group(1)) if start else 0.0
        rate = re.search(r"(\d+) Hz", sound or "")
        self.rate = int(rate.group(1)) if rate else SAMPLE_RATE
        self.codec = re.match(r"\w*", sound or "").group(0)
        self.mono, self.stereo = " mono" in (sound or ""), " stereo" in (sound or "")
        self.deep = bool(re.search(r"pcm_[sf](24|32|64)|\bs32|24 bit", sound or ""))   # more than 16 bits
        self.bytes = os.path.getsize(path)
        self.tbr = 0.0
        if not self.has_video:
            self.fps, self.width, self.height, self.heavy = 50.0, 0, 0, False    # "frames" are 0.02 s steps
            return
        tbr = re.search(r"([\d.]+)(k?) tbr", video)
        self.tbr = float(tbr.group(1)) * (1000 if tbr.group(2) else 1) if tbr else 0.0
        fps = re.search(r"([\d.]+)(k?) fps", video) or tbr
        self.fps = float(fps.group(1)) * (1000 if fps.group(2) else 1) if fps else 30.0
        if not 1 <= self.fps <= 480:
            self.fps = 30.0
        size = re.search(r"\b(\d{2,5})x(\d{2,5})\b", video)
        self.width, self.height = (int(size.group(1)), int(size.group(2))) if size else (0, 0)
        self.heavy = video.startswith("hevc") or max(self.width, self.height) > 2000

    def seek(self, t):
        """ffmpeg arguments that open this file at t. Older versions of ffmpeg lose the first
        moment of some sound files when told to seek to 0, so don't."""
        return (["-ss", "%.6f" % t] if t > 0 else []) + ["-i", self.path]


# Shrink presets: total kilobits per second allowed, x264 quality target, audio kbps per track
SHRINK = {"best": (5000, 17, 192), "good": (3300, 20, 192), "preview": (800, 26, 96)}
SHRINK_SOUND = {"best": 192, "good": 128, "preview": 64}


def sound_codec(ext, kbps, media):
    """Encoder arguments to save sound from this media in a file with this extension."""
    own = media.path.lower().endswith(ext) and media.codec.startswith("pcm_")     # keep its own kind of samples
    if ext == ".wav":
        return ["-c:a", media.codec if own else "pcm_s24le" if media.deep else "pcm_s16le", "-rf64", "auto"]
    if ext in (".aif", ".aiff"):
        return ["-c:a", media.codec if own else "pcm_s24be" if media.deep else "pcm_s16be"]
    if ext == ".flac":
        return ["-c:a", "flac"]
    args = ["-ar", "48000"] if media.rate > 48000 else []
    if kbps < 80:
        args += ["-ac", "1"]
    elif media.mono:
        kbps = min(kbps, 128)
    elif ext == ".mp3" and not media.stereo:
        args += ["-ac", "2"]
    if ext == ".mp3":
        return ["-c:a", "libmp3lame", "-b:a", "%dk" % kbps] + args
    return ["-c:a", "aac", "-b:a", "%dk" % kbps, "-movflags", "+faststart"] + args


def to_stereo(media):
    """Filter that makes two channels. Left to itself ffmpeg turns a single channel down by 3 dB."""
    return "pan=stereo|c0=c0|c1=c0" if media.mono else "aformat=channel_layouts=stereo"


class Shrink:
    """Settings for making small copies. Quality-based, with a hard ceiling that keeps files under max_mb."""

    def __init__(self, media, quality="best", height=1080, fast=False, max_mb=400.0, sound_ext=".mp3"):
        self.media, self.height, self.fast, self.max_mb = media, height, fast, max_mb
        self.ext = ".mp4"
        if not media.has_video:
            self.total, self.fast, self.ext = SHRINK_SOUND[quality], False, sound_ext
            return
        self.total, self.crf, self.audio = SHRINK[quality]
        tracks = len(media.audio)
        self.total += self.audio * max(0, tracks - 1)
        # Steady standard frame rate, 30 at most: easier to edit, half the work for 60 fps sources.
        fps = media.fps / 2 if 47 <= media.fps <= 61 else media.fps
        near = [(f, t) for f, t in ((23.976, "24000/1001"), (24, "24"), (25, "25"),
                                    (29.97, "30000/1001"), (30, "30")) if abs(f - fps) < 0.02]
        self.fps = near[0][1] if near else "30"
        # Only re-time frames when the rate really changes: otherwise every frame is kept as it was.
        self.resample = not near or abs(near[0][0] - media.fps) > 0.02

    def max_length(self):
        return self.max_mb * 0.95 * 8000 / self.total

    def kbps(self, length):
        """Total rate for a file of this length that still fits the limit."""
        return min(self.total, self.max_mb * 0.95 * 8000 / length)

    def sections(self):
        """(count, how far each cut may move to reach a pause)"""
        d, most = self.media.duration, self.max_length()
        if d <= most:
            return 1, 0.0
        slack = min(15.0, most * 0.1)
        return int(-(-d // (most - 2 * slack))), slack

    def arguments(self, length, fast, start=0.0):
        if not self.media.has_video:
            steps = (24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192)
            return sound_codec(self.ext, max([k for k in steps if k <= self.kbps(length)] or [24]), self.media)
        video = max(150, int(self.kbps(length) - self.audio * len(self.media.audio)))
        if self.height:
            h = self.height
            size = ("scale=w='if(gt(iw,ih),-2,trunc(min(%d,iw)/2)*2)':h='if(gt(iw,ih),trunc(min(%d,ih)/2)*2,-2)'"
                    % (h, h))
        else:
            size = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
        filters = size
        if self.resample:
            # Put the new frames on the whole video's grid, so pieces fit back together exactly.
            num, _, den = self.fps.partition("/")
            step = float(den or 1) / float(num)
            filters = "fps=%s:start_time=%.6f,%s" % (self.fps, math.ceil(start / step - 0.001) * step - start, size)
        args = ["-vf", filters, "-vsync", "0", "-pix_fmt", "yuv420p"]
        if fast:
            args += ["-c:v", "h264_videotoolbox", "-allow_sw", "1", "-b:v", "%dk" % (video * 0.93)]
        else:
            args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(self.crf),
                     "-maxrate", "%dk" % video, "-bufsize", "%dk" % (video * 4)]
        return args + ["-g", "60", "-c:a", "aac", "-b:a", "%dk" % self.audio, "-movflags", "+faststart"]


def find_pause(ffmpeg, media, target, slack):
    """Middle of the longest quiet moment within `slack` seconds of target, else target."""
    if not media.audio or slack <= 0:
        return target
    begin = max(0.0, target - slack)
    for level in (-40, -32, -26):
        cmd = [ffmpeg, "-nostdin", "-hide_banner", "-ss", "%.3f" % begin, "-i", media.path, "-t", "%.3f" % (2 * slack),
               "-map", "0:%d" % media.audio[0], "-af", "silencedetect=noise=%ddB:d=0.25" % level, "-f", "null", "-"]
        try:
            log = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                 timeout=120).stderr.decode("utf-8", "replace")
        except (OSError, subprocess.TimeoutExpired):
            return target
        found = re.findall(r"silence_end: ([\d.]+) \| silence_duration: ([\d.]+)", log)
        if found:
            end, length = max(((float(a), float(b)) for a, b in found), key=lambda x: x[1])
            return min(max(begin + end - length / 2, target - slack), target + slack)
    return target


def time_left(seconds):
    if seconds < 90:
        return "about a minute left"
    if seconds < 5400:
        return "about %d min left" % round(seconds / 60)
    return "about %.1f hours left" % (seconds / 3600)


class Clip:
    def __init__(self, name, start, end, max_mb=None):
        self.name, self.start, self.end, self.status = name, start, end, ""
        self.max_mb = max_mb                 # size limit to check after export, if any


def split_points(duration, length):
    """Back-to-back (start, end) pieces; a leftover under a second joins the last piece."""
    count = max(1, int(duration // length) + (duration % length >= 1.0))
    return [(i * length, duration if i == count - 1 else (i + 1) * length) for i in range(count)]


def tidy_cuts(cuts, duration):
    """Sections to leave out, in order, with overlapping and touching ones put together."""
    out = []
    for a, b in sorted((max(0.0, min(x)), min(duration, max(x))) for x in cuts):
        if b - a < 0.001:
            continue
        if out and a <= out[-1][1] + 0.001:
            out[-1] = (out[-1][0], max(b, out[-1][1]))
        else:
            out.append((a, b))
    return out


def kept_spans(cuts, duration, start=0.0):
    """What is left from `start` on, as (from, to) pairs. Slivers too short to notice are dropped."""
    out, at = [], start
    for a, b in cuts:
        if a - at >= MIN_CLIP:
            out.append((at, a))
        at = max(at, b)
    if duration - at >= MIN_CLIP:
        out.append((at, duration))
    return out


# ---------------------------------------------------------------- preview

def scale_filter(size):
    w, h = size
    return ("scale=%d:%d:force_original_aspect_ratio=decrease:flags=fast_bilinear,"
            "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:black,setsar=1" % (w, h, w, h))


def kill(proc):
    if proc is not None:
        try:
            proc.kill()
        except OSError:
            pass


class StillGrabber:
    """Fetches single frames in the background; only the newest request matters."""

    def __init__(self, ffmpeg):
        self.ffmpeg = ffmpeg
        self.cond = threading.Condition()
        self.request = None
        self.serial = 0
        self.results = queue.Queue()
        threading.Thread(target=self._run, daemon=True).start()

    def ask(self, media, t, size, exact=True):
        if not media.has_video:
            self.cancel()
            return
        with self.cond:
            self.serial += 1
            self.request = (self.serial, media, t, size, exact)
            self.cond.notify()

    def cancel(self):
        with self.cond:
            self.serial += 1
            self.request = None

    def _grab(self, media, t, size, exact):
        # Aim a quarter frame early so rounding never skips the wanted frame.
        cmd = [self.ffmpeg, "-nostdin", "-v", "error"] + ([] if exact else ["-noaccurate_seek"])
        cmd += ["-ss", "%.6f" % max(0.0, t - 0.25 / media.fps), "-i", media.path, "-map", "0:V:0",
                "-frames:v", "1", "-vf", "setpts=PTS-STARTPTS," + scale_filter(size), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
        try:
            out = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=60).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        return out if len(out) == size[0] * size[1] * 3 else None

    def _run(self):
        while True:
            with self.cond:
                while self.request is None:
                    self.cond.wait()
                serial, media, t, size, exact = self.request
                self.request = None
            data = None
            for back in (0, 0.25, 1.0):      # the last moments of a file may hold no frame
                data = self._grab(media, max(0.0, t - back), size, exact)
                if data or self.request is not None:
                    break
            self.results.put((serial, size, data))


class Playback:
    """One run of playback: an ffmpeg pipe for pictures, another for sound.

    spans are the stretches of the file to play, one straight after the other, so sections that
    are cut out are skipped the way they will be in the saved file."""

    def __init__(self, ffmpeg, media, spans, size, volume=True):
        self.ffmpeg, self.media, self.spans, self.size = ffmpeg, media, spans, size
        self.begins, self.total = [], 0.0    # where each span starts, counted in playing time
        for a, b in spans:
            self.begins.append(self.total)
            self.total += b - a
        self.fps = min(media.fps, 30.0)
        self.stop_flag = threading.Event()
        self.lock = threading.Lock()
        self.video_ready = threading.Event()
        self.audio_ready = threading.Event()
        self.t0 = None                       # monotonic time at which playing time was 0
        self.sound_error = None
        self.procs = set()                   # every ffmpeg that is running for this playback
        self.video = {"at": 0.0, "frames": queue.Queue(maxsize=8), "done": True, "procs": [], "dead": False}
        self.use_hw = IS_MAC and media.heavy
        self.last_restart = 0.0
        if media.has_video:
            self._start_video(0.0)
        else:
            self.video_ready.set()
        if volume and media.audio:
            threading.Thread(target=self._audio_loop, daemon=True).start()
        else:
            self.audio_ready.set()

    # -- clock
    def running(self):
        """Starts the clock as soon as both picture and sound have data."""
        if self.t0 is None and self.video_ready.is_set() and self.audio_ready.is_set():
            self.t0 = time.monotonic()
        return self.t0 is not None

    def played(self):
        return 0.0 if self.t0 is None else min(self.total, max(0.0, time.monotonic() - self.t0))

    def position(self):
        """Where in the file we are."""
        t = self.played()
        i = max(i for i, at in enumerate(self.begins) if at <= t)
        return min(self.spans[i][0] + t - self.begins[i], self.spans[i][1])

    def ended(self):
        t = self.played()
        return t >= self.total or (self.media.has_video and self.finished() and t >= self.total - 0.1)

    def _ffmpeg(self, before, after, owner=None):
        with self.lock:
            if self.stop_flag.is_set() or (owner and owner["dead"]):
                return None
            proc = subprocess.Popen([self.ffmpeg, "-nostdin", "-v", "error"] + before + after,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    bufsize=1 << 20)
            self.procs.add(proc)
            if owner:
                owner["procs"].append(proc)
            return proc

    def _close(self, proc):
        if proc is not None:
            kill(proc)
            proc.stdout.close()
            proc.wait()
            with self.lock:
                self.procs.discard(proc)

    # -- picture
    def _start_video(self, at):
        v = {"at": at, "frames": queue.Queue(maxsize=8), "done": False, "procs": [], "dead": False}
        self.video = v
        threading.Thread(target=self._video_loop, args=(v,), daemon=True).start()

    def _video_proc(self, v, a, b, hw):
        cut = ["-t", "%.6f" % (b - a)] if b < self.media.duration - 0.01 else []
        return self._ffmpeg((["-hwaccel", "videotoolbox"] if hw else []) + cut + self.media.seek(a),
                            ["-map", "0:V:0", "-vf", "fps=%.5f:start_time=0,%s" % (self.fps, scale_filter(self.size)),
                             "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"], v)

    def _video_loop(self, v):
        nbytes = self.size[0] * self.size[1] * 3
        todo = [(at + max(0.0, v["at"] - at), a + max(0.0, v["at"] - at), b)
                for at, (a, b) in zip(self.begins, self.spans) if at + b - a > v["at"] + 0.001]
        stopped = lambda: self.stop_flag.is_set() or v["dead"]
        following = None                     # the next span's ffmpeg starts early, so it is ready in time
        try:
            for n, (at, a, b) in enumerate(todo):
                index = 0
                for hw in ([True, False] if self.use_hw else [False]):
                    proc, following = following or self._video_proc(v, a, b, hw), None
                    if proc is None:
                        return
                    if n + 1 < len(todo):
                        following = self._video_proc(v, todo[n + 1][1], todo[n + 1][2], self.use_hw)
                    while not stopped() and (n + 1 == len(todo) or index / self.fps < b - a - 0.001):
                        data = proc.stdout.read(nbytes)
                        if len(data) < nbytes:
                            break
                        item = (at + index / self.fps, data)
                        index += 1
                        while not stopped():
                            try:
                                v["frames"].put(item, timeout=0.1)
                                self.video_ready.set()
                                break
                            except queue.Full:
                                pass
                    self._close(proc)
                    if index or stopped() or not hw:
                        break
                    self.use_hw = False      # hardware decoding gave nothing: use software
                    self._close(following)
                    following = None
                if stopped():
                    return
        except (OSError, ValueError):
            pass
        finally:
            self._close(following)
            v["done"] = True
            self.video_ready.set()

    def next_frame(self):
        """Newest frame that is due now as (time, rgb), or None."""
        v, pos, due = self.video, self.played(), None
        while True:
            try:
                head = v["frames"].queue[0]
            except IndexError:
                break
            if head[0] > pos + 0.005:
                break
            due = v["frames"].get_nowait()
        # A slow Mac can't always decode in real time: jump the picture ahead
        # so it stays with the sound.
        now = time.monotonic()
        if due and pos - due[0] > 1.0 and not v["done"] and now - self.last_restart > 2.0:
            self.last_restart = now
            with self.lock:
                v["dead"] = True
                for proc in v["procs"]:
                    kill(proc)
            self._start_video(min(pos + 0.7, max(0.0, self.total - 0.2)))
        return due

    def finished(self):
        return self.video["done"] and self.video["frames"].empty()

    # -- sound
    def _open_stream(self):
        import sounddevice as sd
        args = dict(samplerate=SAMPLE_RATE, channels=2, dtype="int16", latency=0.12)
        try:
            stream = sd.RawOutputStream(**args)
        except Exception:                    # e.g. headphones were unplugged: rescan devices
            sd._terminate()
            sd._initialize()
            stream = sd.RawOutputStream(**args)
        stream.start()
        return stream

    def _audio_proc(self, n):
        if n >= len(self.spans):
            return None
        a, b = self.spans[n]
        early = min(a, RUN_UP)
        fades = "aresample=async=1:first_pts=0,atrim=start=%f,asetpts=PTS-STARTPTS,%s" % (early, to_stereo(self.media))
        if n:
            fades += ",afade=t=in:d=%g" % FADE
        if n + 1 < len(self.spans):
            fades += ",afade=t=out:st=%.6f:d=%g" % (b - a - FADE, FADE)
        return self._ffmpeg(self.media.seek(a - early), ["-map", "0:%d" % self.media.audio[0], "-t", "%.6f" % (b - a),
                                                         "-af", fades, "-f", "s16le", "-ar", str(SAMPLE_RATE),
                                                         "pipe:1"])

    def _sound(self):
        """The sound of all spans, in 40 ms pieces, each span exactly as long as it should be."""
        chunk, waiting = 1920 * 4, deque()
        try:
            for n, (a, b) in enumerate(self.spans):
                while len(waiting) < 3 and n + len(waiting) < len(self.spans):
                    waiting.append(self._audio_proc(n + len(waiting)))
                proc = waiting.popleft()
                left = int(round((self.begins[n] + b - a) * SAMPLE_RATE)) - int(round(self.begins[n] * SAMPLE_RATE))
                left *= 4
                last = n + 1 == len(self.spans)
                while left > 0 and proc is not None and not self.stop_flag.is_set():
                    data = proc.stdout.read(min(chunk, left))
                    if not data:
                        if last:
                            break
                        data = bytes(min(chunk, left))      # the sound ran out: silence up to the join
                    left -= len(data)
                    yield data
                self._close(proc)
                if self.stop_flag.is_set():
                    return
        finally:
            for proc in waiting:
                self._close(proc)

    def _audio_loop(self):
        stream, sound = None, self._sound()
        try:
            stream = self._open_stream()
            data = next(sound, b"")
            self.audio_ready.set()
            while self.t0 is None and not self.stop_flag.is_set():
                time.sleep(0.003)
            written = 0
            while data and not self.stop_flag.is_set():
                stream.write(data[:len(data) // 4 * 4])
                written += len(data) // 4
                if written > SAMPLE_RATE // 4:
                    # Sound is the master clock; nudge the picture clock to it.
                    heard = written / SAMPLE_RATE - float(stream.latency)
                    error = (time.monotonic() - self.t0) - heard
                    if abs(error) > 0.06:
                        self.t0 += error
                data = next(sound, b"")
            if not self.stop_flag.is_set():
                stream.stop()                # let the tail play out
        except Exception as e:
            self.sound_error = str(e) or type(e).__name__
        finally:
            self.audio_ready.set()
            sound.close()
            if stream is not None:
                try:
                    stream.abort()
                    stream.close()
                except Exception:
                    pass

    def stop(self):
        with self.lock:
            self.stop_flag.set()
            for proc in self.procs:
                kill(proc)


class Waveform(threading.Thread):
    """Reads how loud the sound is, 200 times a second, for drawing."""

    RATE, STEP = 8000, 40

    def __init__(self, ffmpeg, media):
        super().__init__(daemon=True)
        self.ffmpeg, self.media = ffmpeg, media
        self.per_second = self.RATE // self.STEP
        self.peaks = bytearray()
        self.top = 1
        self.done = False
        self.seconds = None                  # the real length, once everything has been read
        self.stopped = threading.Event()
        self.proc = None

    def run(self):
        cmd = [self.ffmpeg, "-nostdin", "-v", "error", "-i", self.media.path, "-map", "0:%d" % self.media.audio[0],
               "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", str(self.RATE), "-f", "s16le", "pipe:1"]
        step, block = self.STEP, self.STEP * 200 * 2
        samples = 0
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, bufsize=1 << 18)
            while not self.stopped.is_set():
                data = self.proc.stdout.read(block)
                if not data:
                    break
                a = array.array("h")
                a.frombytes(data[:len(data) // 2 * 2])
                if sys.byteorder == "big":
                    a.byteswap()
                samples += len(a)
                found = bytearray()
                for i in range(0, len(a), step):
                    part = a[i:i + step]
                    found.append(min(255, max(max(part), -min(part)) >> 7))
                self.top = max(self.top, max(found))
                self.peaks += found
            self.proc.stdout.close()
            if self.proc.wait() == 0 and samples and not self.stopped.is_set():
                self.seconds = samples / float(self.RATE)
        except (OSError, ValueError):
            pass
        self.done = True

    def stop(self):
        self.stopped.set()
        kill(self.proc)

    def loud(self, t0, t1):
        """Loudest moment between two times, 0 to 1."""
        i = max(0, int(t0 * self.per_second))
        part = self.peaks[i:max(i + 1, int(t1 * self.per_second))]
        return max(part) / float(self.top) if part else 0.0


# ---------------------------------------------------------------- export

def run_ffmpeg(owner, cmd, out, progress):
    """Runs one encode, calling progress(seconds done). Returns an error text or None. The owner's
    `proc` and `cancelled` let it be stopped from outside."""
    tail = deque(maxlen=4)
    try:
        owner.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if owner.cancelled.is_set():
            kill(owner.proc)
        for raw in owner.proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            m = re.match(r"out_time=(-?)(\d+):(\d+):([\d.]+)", line)
            if m and not m.group(1):
                progress(int(m.group(2)) * 3600 + int(m.group(3)) * 60 + float(m.group(4)))
            elif line and not re.match(r"^\w+=", line):
                tail.append(line)
        owner.proc.stdout.close()
        code = owner.proc.wait()
    except OSError as e:
        return str(e)
    if code:
        return "\n".join(tail) or "ffmpeg stopped with code %d" % code
    return None if os.path.exists(out) and os.path.getsize(out) else "ffmpeg produced no output"


class Exporter(threading.Thread):
    """Cuts clips one after another and reports through self.events."""

    def __init__(self, ffmpeg, media, jobs, mode, shrink=None):
        super().__init__(daemon=True)
        self.ffmpeg, self.media, self.jobs, self.mode = ffmpeg, media, jobs, mode     # copy, exact or sound
        self.shrink = shrink
        self.fast = bool(shrink and shrink.fast)
        self.events = queue.Queue()
        self.cancelled = threading.Event()
        self.proc = None

    def command(self, start, length, out):
        cmd = [self.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-y"]
        if self.mode != "copy" and (self.mode == "sound" or not self.media.has_video):
            early = min(start, RUN_UP)
            cmd += self.media.seek(start - early) + ["-t", "%.6f" % length, "-map", "0:%d" % self.media.audio[0],
                                                     "-af", "atrim=start=%f,asetpts=PTS-STARTPTS" % early]
            cmd += self.shrink.arguments(length, False) if self.shrink else sound_codec(
                os.path.splitext(out)[1].lower(), 192 if self.mode == "sound" else 256, self.media)
            return cmd + ["-progress", "pipe:1", "-nostats", out]
        cmd += self.media.seek(start) + ["-t", "%.6f" % length]
        if not self.media.has_video:
            return cmd + ["-map", "0:%d" % self.media.audio[0], "-c", "copy", "-progress", "pipe:1", "-nostats", out]
        cmd += ["-map", "0:V:0"]
        for idx in self.media.audio:
            cmd += ["-map", "0:%d" % idx]
        if self.shrink:
            cmd += self.shrink.arguments(length, self.fast, start)
        elif self.mode == "exact":
            cmd += ["-vsync", "0", "-c:v", "libx264", "-preset", "fast", "-crf", "17", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "256k"]
        else:
            cmd += ["-c", "copy"]
        return cmd + ["-progress", "pipe:1", "-nostats", out]

    def run(self):
        for clip, start, end, out in self.jobs:
            if self.cancelled.is_set():
                break
            self.events.put(("progress", clip, 0.0))
            folder, base = os.path.split(out)
            part = os.path.join(folder, ".partial-%d-%s" % (os.getpid(), base))
            error = self._cut(clip, start, end - start, part)
            if error and self.fast and not self.cancelled.is_set():
                self.fast = False            # the video chip refused: use the slower encoder
                error = self._cut(clip, start, end - start, part)
            if not error and not self.cancelled.is_set():
                try:
                    os.replace(part, out)
                except OSError as e:
                    error = str(e)
            if os.path.exists(part):
                try:
                    os.remove(part)
                except OSError:
                    pass
            if self.cancelled.is_set():
                self.events.put(("cancelled", clip, None))
                break
            self.events.put(("failed", clip, error) if error else ("done", clip, out))
        self.events.put(("finished", None, None))

    def _cut(self, clip, start, length, part):
        return run_ffmpeg(self, self.command(start, length, part), part,
                          lambda t: self.events.put(("progress", clip, min(0.99, t / length))))

    def cancel(self):
        self.cancelled.set()
        kill(self.proc)


# ---------------------------------------------------------------- one file without the cut-out sections

RATES = ((23.976, "24000/1001"), (24, "24"), (25, "25"), (29.97, "30000/1001"), (30, "30"), (47.952, "48000/1001"),
         (48, "48"), (50, "50"), (59.94, "60000/1001"), (60, "60"), (119.88, "120000/1001"), (120, "120"))


def steady_rate(media):
    """The steady frame rate to save at, as ffmpeg text. The same as the video's, unless that wanders."""
    near = [text for f, text in RATES if abs(f - media.fps) < 0.03]
    if near:
        return near[0]
    if abs(media.tbr - media.fps) < 0.5:
        return "%g" % media.tbr
    return next((text for f, text in RATES if f >= media.fps - 0.05), "%g" % media.fps)


def first_frame(ffmpeg, media):
    """When the first picture shows. Usually 0, but some files start a little later."""
    out = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-copyts", "-i", media.path, "-map", "0:V:0",
                          "-frames:v", "20", "-c", "copy", "-f", "framecrc", "pipe:1"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120).stdout.decode()
    tb = re.search(r"#tb 0: (\d+)/(\d+)", out)
    pts = [int(l.split(",")[2]) for l in out.splitlines() if l.strip() and not l.startswith("#")]
    return max(0.0, min(pts) * int(tb.group(1)) / float(tb.group(2)) - media.start) if tb and pts else 0.0


class Renderer(threading.Thread):
    """Saves the parts of a file that are kept as one new file. Reports through self.events.

    Pictures are counted, not timed: every kept part starts and ends on a whole frame, and its sound
    is cut to the very same length. So picture and sound can't drift apart, however many cuts."""

    def __init__(self, ffmpeg, media, spans, out, picture=True, fast=False):
        super().__init__(daemon=True)
        self.ffmpeg, self.media, self.spans, self.out, self.fast = ffmpeg, media, spans, out, fast
        self.picture = picture and media.has_video
        self.tracks = media.audio if self.picture else media.audio[:1]
        self.total = sum(b - a for a, b in spans)
        self.events = queue.Queue()
        self.cancelled = threading.Event()
        self.proc = None

    def plan(self):
        """Turns the spans into groups, one ffmpeg input each: (open at, first picture, frames, spans, gaps)."""
        if not self.picture:
            groups = [[(a, b, 0, 0) for a, b in self.spans]]
            step = first = 0.0
        else:
            self.rate_text = steady_rate(self.media)
            num, _, den = self.rate_text.partition("/")
            step = float(den or 1) / float(num)
            first = first_frame(self.ffmpeg, self.media) % step
            number = lambda t: max(0, int(math.ceil((t - first) / step - 0.25)))     # the picture on screen at t
            spans = []
            for a, b in self.spans:
                na, nb = number(a), number(b)
                if nb > na:
                    # The edges lie halfway between two pictures, so there's no doubt about which are in.
                    spans.append((max(0.0, first + (na - 0.5) * step) if na else first, first + (nb - 0.5) * step, na, nb))
            # Skip over long gaps by opening the file again further on. Not too often: each one takes memory.
            wide = sorted((y[0] - x[1], i) for i, (x, y) in enumerate(zip(spans, spans[1:]), 1))
            breaks = sorted(i for gap, i in wide[-5:] if gap > 20)
            groups = [spans[i:j] for i, j in zip([0] + breaks, breaks + [len(spans)])]
        self.groups = [g for g in groups if g]
        self.step, self.first = step, first
        if self.picture:
            self.total = sum(nb - na for g in self.groups for _, _, na, nb in g) * step

    def command(self, fast, part):
        m, step, f = self.media, self.step, "%.6f"
        ext = os.path.splitext(self.out)[1].lower()
        cmd, chains, vs, tracks = [self.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-y"], [], [], []
        rate = 48000 if self.picture or (m.rate > 48000 and ext in (".mp3", ".m4a")) else m.rate
        for g, spans in enumerate(self.groups):
            at = spans[0][0] - RUN_UP if self.picture and spans[0][0] > 2 else 0.0
            if at:
                cmd += ["-t", f % (spans[-1][1] - at + 1)]
            cmd += m.seek(at)
            if self.picture:
                gaps = [(x[1] - at, y[0] - at, (y[2] - x[3]) * step) for x, y in zip(spans, spans[1:])]
                begin, end = self.first + spans[0][2] * step - at, spans[-1][1] - at
                chain = "[%d:V:0]select='gte(t,%f)*lt(t,%f)" % (g, begin - step / 2, end)
                chain += "".join("*not(gte(t,%f)*lt(t,%f))" % (x, y) for x, y, _ in gaps)
                chain += "',setpts='PTS-(%.9f%s)/TB'" % (begin, "".join("+gte(T,%f)*%.9f" % (y, d) for _, y, d in gaps))
                frames = sum(nb - na for _, _, na, nb in spans)
                chain += ",fps=%s:start_time=0,tpad=stop=-1:stop_mode=clone,trim=end_frame=%d" % (self.rate_text, frames)
                chain += ",scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p[v%d]" % g
                chains.append(chain)
                vs.append("[v%d]" % g)
            for k, idx in enumerate(self.tracks):
                name = "%d_%d" % (g, k)
                n = len(spans)
                chain = "[%d:%d]aresample=%d:async=1:first_pts=0" % (g, idx, rate)
                chain += ",asplit=%d" % n + "".join("[s%s_%d]" % (name, i) for i in range(n)) if n > 1 else "[s%s_0]" % name
                chains.append(chain)
                for i, (a, b, _, _) in enumerate(spans):
                    chain = "[s%s_%d]atrim=start=%f:end=%f,asetpts=PTS-STARTPTS" % (name, i, a - at, b - at)
                    if a > 0.001:
                        chain += ",afade=t=in:d=%g" % FADE
                    if b < m.duration - 0.05:
                        chain += ",afade=t=out:st=%f:d=%g" % (b - a - FADE, FADE)
                    chains.append(chain + "[p%s_%d]" % (name, i))
                chain = "".join("[p%s_%d]" % (name, i) for i in range(n))
                chain += "concat=n=%d:v=0:a=1" % n if n > 1 else "anull"
                if self.picture:
                    # Exactly as long as this group's pictures, even if the sound stops early.
                    length = sum(b - a for a, b, _, _ in spans)
                    chain += ",apad,atrim=end=%f" % length
                chains.append(chain + "[a%s]" % name)
        count = len(self.groups)
        if self.picture:
            num, _, den = self.rate_text.partition("/")
            chains.append("%s%s,settb=%s/%s,setpts=N[v]" % ("".join(vs), "concat=n=%d:v=1:a=0" % count if count > 1
                                                            else "null", den or 1, num))
        for k in range(len(self.tracks)):
            chain = "".join("[a%d_%d]" % (g, k) for g in range(count))
            chain += "concat=n=%d:v=0:a=1" % count if count > 1 else "anull"
            if self.picture:
                chain += ",apad,atrim=end=%f" % self.total
            chains.append(chain + "[a%d]" % k)
            tracks += ["-map", "[a%d]" % k]
        cmd += ["-filter_complex", ";".join(chains)]
        if self.picture:
            cmd += ["-map", "[v]"] + tracks
            if fast:
                kbps = m.bytes * 8 / max(1.0, m.duration) / 1000
                cmd += ["-c:v", "h264_videotoolbox", "-allow_sw", "1", "-b:v", "%dk" % max(2000, min(kbps, 24000))]
            else:
                cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "17"]
            cmd += ["-pix_fmt", "yuv420p", "-g", str(max(1, int(round(2 / step)))), "-c:a", "aac", "-b:a", "256k",
                    "-movflags", "+faststart"]
        else:
            cmd += tracks + sound_codec(ext, 192, m)
        return cmd + ["-progress", "pipe:1", "-nostats", part]

    def run(self):
        folder, base = os.path.split(self.out)
        part = os.path.join(folder, ".partial-%d-%s" % (os.getpid(), base))
        note = None
        try:
            self.plan()
            error = self.encode(self.fast, part) if self.groups else "Nothing is left to save."
            if error and self.fast and not self.cancelled.is_set():
                error = self.encode(False, part)     # the video chip refused: use the slower encoder
            if not error and not self.cancelled.is_set():
                self.events.put(("checking", None))
                note = self.check(part)
            if not error and not self.cancelled.is_set():
                os.replace(part, self.out)
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            error = str(e)
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass
        if self.cancelled.is_set():
            self.events.put(("cancelled", None))
        elif error:
            self.events.put(("failed", error))
        else:
            self.events.put(("done", note))

    def encode(self, fast, part):
        return run_ffmpeg(self, self.command(fast, part), part,
                          lambda t: self.events.put(("progress", min(0.99, t / max(0.1, self.total)))))

    def check(self, part):
        """Something to warn about in the new file, or None."""
        try:
            done = Media(self.ffmpeg, part)
        except ValueError:
            return "the new file can't be read back"
        if not self.picture:
            return None if abs(done.duration - self.total) < 0.15 else \
                "it is %s long, not %s" % (fmt_time(done.duration), fmt_time(self.total))
        v_end, a_end, gaps = stream_ends(self.ffmpeg, part)
        if abs(v_end - self.total) > 2 * self.step or gaps:
            return "the picture is %s long, not %s" % (fmt_time(v_end), fmt_time(self.total))
        if self.tracks and abs(a_end - v_end) > 0.08:
            return "the sound ends %.2f seconds away from the picture" % abs(a_end - v_end)
        return None

    def cancel(self):
        self.cancelled.set()
        kill(self.proc)


# ---------------------------------------------------------------- join

def file_types():
    exts = VIDEO_EXTS + AUDIO_EXTS
    pats = tuple("*." + e for e in exts) + tuple("*." + e.upper() for e in exts)
    return [("Video and sound files", pats), ("All files", "*")]


def with_ext(path, ext):
    return path if path.lower().endswith(ext) else path + ext


def natural_key(text):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", text)]


def frame_step(fps):
    for nominal in (24, 30, 48, 60, 120):
        if abs(fps - nominal * 1000 / 1001.0) < 0.01:
            return 1001.0 / (nominal * 1000)
    return 1.0 / fps


def first_frame_at(ffmpeg, media, t):
    """Time of the first picture at or after t in a video, read from its packets."""
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-copyts", "-ss", "%.6f" % max(0.0, t - 1.5), "-i", media.path,
           "-map", "0:V:0", "-frames:v", "500", "-c", "copy", "-f", "framecrc", "pipe:1"]
    try:
        out = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=120).stdout.decode()
    except (OSError, subprocess.TimeoutExpired):
        return None
    tb = re.search(r"#tb 0: (\d+)/(\d+)", out)
    if not tb:
        return None
    unit = int(tb.group(1)) / int(tb.group(2))
    times = sorted(int(l.split(",")[2]) * unit - media.start for l in out.splitlines()
                   if l.strip() and not l.startswith("#"))
    later = [x for x in times if x >= t - 0.0005]
    return later[0] if later and times[0] < t else None


def find_split(paths):
    """If these files are pieces of one video cut by this app, return
    (original video or None, [(in, out) for each path]). Otherwise None."""
    want = [os.path.basename(p).lower() for p in paths]
    stems = [re.sub(r"( \d+)?(_small)?$", "", os.path.splitext(w)[0]) for w in want]
    for folder in sorted({os.path.dirname(p) for p in paths}):
        for jf in sorted(glob.glob(os.path.join(folder, "*.json")))[:80]:
            try:
                if os.path.getsize(jf) > 4e6:
                    continue
                with open(jf, encoding="utf-8") as f:
                    data = json.load(f)
                by_file, by_name = {}, {}
                for c in data["clips"]:
                    span = (float(c["in"]), float(c["out"]))
                    if c.get("file"):
                        by_file[str(c["file"]).lower()] = span
                    by_name[safe_filename(str(c["name"])).lower()] = span
                spans = [by_file.get(w) or by_name.get(st) for w, st in zip(want, stems)]
                video = str(data.get("video", ""))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            if all(spans):
                if not os.path.isfile(video):
                    beside = os.path.join(folder, os.path.basename(video))
                    video = beside if os.path.isfile(beside) else None
                return video, spans
    # Names like Interview_03of18: pieces of one video, even without a list.
    found = [re.match(r"^(.*?)_?(\d+)of(\d+)$", st) for st in stems]
    if len(paths) > 1 and all(found) and len({(m.group(1), m.group(3)) for m in found}) == 1:
        return False, None
    return None


class Joiner(threading.Thread):
    """Joins clips end to end into one file, then checks the joins. Reports through self.events.

    items: [(Media, length, original_in or None)]. In split mode each piece is trimmed to its
    exact length and pictures and sound are joined separately, so nothing drifts."""

    def __init__(self, ffmpeg, items, out, split, quality, fast, check, original):
        super().__init__(daemon=True)
        self.ffmpeg, self.items, self.out, self.split = ffmpeg, items, out, split
        self.quality, self.fast, self.check, self.original = quality, fast, check, original
        self.events = queue.Queue()
        self.cancelled = threading.Event()
        self.proc = None
        first = items[0][0]
        self.size = (first.width // 2 * 2 or 1280, first.height // 2 * 2 or 720)
        self.fps = first.fps
        self.sound = not first.has_video     # joining sound files, no picture
        self.total = sum(length for _, length, _ in items)
        self.phases = [0.0] * len(items)

    def find_phases(self, original):
        """A piece cut without re-encoding starts at the first picture after its in point, not
        exactly on it. How far after, for each piece; from the original when we have it."""
        phases = []
        for m, length, at in self.items:
            step = frame_step(m.fps)
            if at is None or not self.split or self.sound:
                phases.append(0.0)
                continue
            same_rate = original and abs(original.fps - m.fps) < 0.05
            found = first_frame_at(self.ffmpeg, original, at) if same_rate else None
            if found is None:
                found = math.ceil(at / step - 0.001) * step
            phases.append(min(max(0.0, found - at), step))
        return phases

    def graph(self):
        w, h = self.size
        fit = ("scale=%d:%d:force_original_aspect_ratio=decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2,setsar=1"
               % (w, h, w, h))
        parts, vs, auds = [], [], []
        for i, (m, length, _) in enumerate(self.items):
            v = "[%d:V:0]" % i
            if self.sound:
                pass
            elif self.split:
                # Keep exactly the pictures that fall between this piece's in and out points.
                f = "trim=start=0,setpts=PTS-STARTPTS,trim=end=%.6f" % (length - self.phases[i] - 0.0005)
                if (m.width, m.height) != (w, h):
                    f += "," + fit
                parts.append("%s%s,format=yuv420p[v%d]" % (v, f, i))
            else:
                parts.append("%s%s,fps=%.6f,format=yuv420p,setpts=PTS-STARTPTS[v%d]" % (v, fit, self.fps, i))
            if m.audio:
                a = "[%d:%d]aresample=48000,aformat=sample_fmts=fltp,%s" % (i, m.audio[0], to_stereo(m))
            else:
                a = "anullsrc=r=48000:cl=stereo"
            if self.split:
                a += ",atrim=start=0:end=%.6f,asetpts=N/SR/TB" % length
            else:
                a += (",atrim=end=%.6f,asetpts=N/SR/TB,afade=t=in:d=0.008,afade=t=out:st=%.6f:d=0.008"
                      % (length, max(0.0, length - 0.008)))
            parts.append(a + "[a%d]" % i)
            vs.append("[v%d]" % i)
            auds.append("[a%d]" % i)
        n = len(self.items)
        if self.sound:
            parts.append("%sconcat=n=%d:v=0:a=1[a]" % ("".join(auds), n))
        elif self.split:
            # Pictures and sound joined on their own: each stays exactly on the original's timeline.
            parts.append("%sconcat=n=%d:v=1:a=0[v]" % ("".join(vs), n))
            parts.append("%sconcat=n=%d:v=0:a=1[a]" % ("".join(auds), n))
        else:
            parts.append("%sconcat=n=%d:v=1:a=1[v][a]" % ("".join(x + y for x, y in zip(vs, auds)), n))
        return ";".join(parts)

    def command(self, fast, part):
        cmd = [self.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-y"]
        for m, _, _ in self.items:
            cmd += ["-i", m.path]
        if self.sound:
            ext = os.path.splitext(self.out)[1].lower()
            return cmd + ["-filter_complex", self.graph(), "-map", "[a]"] + sound_codec(
                ext, 256 if self.quality == "high" else 128, self.items[0][0]) + [
                "-progress", "pipe:1", "-nostats", part]
        cmd += ["-filter_complex", self.graph(), "-map", "[v]", "-map", "[a]", "-vsync", "0" if self.split else "1"]
        if not self.split:
            cmd += ["-r", "%.6f" % self.fps]
        if fast:
            rate = sum(m.bytes for m, _, _ in self.items) * 8 / max(1.0, sum(m.duration for m, _, _ in self.items))
            cmd += ["-c:v", "h264_videotoolbox", "-allow_sw", "1", "-b:v", "%dk" % max(2000, min(rate / 1000, 24000))]
        else:
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "17" if self.quality == "high" else "22"]
        g = max(1, int(round(self.fps * 2)))
        return cmd + ["-pix_fmt", "yuv420p", "-g", str(g), "-c:a", "aac", "-b:a", "256k",
                      "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", part]

    def run(self):
        if self.split:
            self.events.put(("progress", 0.0))
            ref = None
            if self.original:
                try:
                    ref = Media(self.ffmpeg, self.original)
                except (ValueError, OSError, subprocess.TimeoutExpired):
                    ref = None
            self.phases = self.find_phases(ref)
        folder, base = os.path.split(self.out)
        part = os.path.join(folder, ".partial-%d-%s" % (os.getpid(), base))
        error = self.encode(self.fast, part)
        if error and self.fast and not self.cancelled.is_set():
            error = self.encode(False, part)
        if not error and not self.cancelled.is_set():
            try:
                os.replace(part, self.out)
            except OSError as e:
                error = str(e)
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass
        if self.cancelled.is_set():
            self.events.put(("cancelled", None))
        elif error:
            self.events.put(("failed", error))
        else:
            report = None
            if self.check:
                self.events.put(("checking", 0.0))
                try:
                    report = check_joins(self.ffmpeg, self.out, self.items, self.original, self.split,
                                         lambda f: self.events.put(("checking", f)), self.cancelled)
                except Exception as e:      # a failed check must not lose the finished file
                    report = {"lines": [("bad", "The check couldn't run: %s" % e)], "problems": 0, "summary": ""}
            self.events.put(("done", report))

    def encode(self, fast, part):
        return run_ffmpeg(self, self.command(fast, part), part,
                          lambda t: self.events.put(("progress", min(0.995, t / max(0.1, self.total)))))

    def cancel(self):
        self.cancelled.set()
        kill(self.proc)


# -- checking joins

THUMB = (32, 18)
AUDIO_RATE = 2000


def grab_frames(ffmpeg, path, start, length, fps=None):
    """Tiny gray pictures of every frame in a stretch, for comparing."""
    w, h = THUMB
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-ss", "%.6f" % max(0.0, start), "-i", path, "-t", "%.6f" % length,
           "-map", "0:V:0", "-vf", ("fps=%.6f," % fps if fps else "") + "scale=%d:%d:flags=area,format=gray" % THUMB,
           "-vsync", "0",
           "-f", "rawvideo", "pipe:1"]
    out = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         timeout=300).stdout
    n = w * h
    return [out[i:i + n] for i in range(0, len(out) - n + 1, n)]


def grab_sound(ffmpeg, path, start, length, stream=None):
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-ss", "%.6f" % max(0.0, start), "-i", path, "-t", "%.6f" % length,
           "-map", "0:%d" % stream if stream is not None else "0:a:0", "-ac", "1", "-ar", str(AUDIO_RATE),
           "-f", "s16le", "pipe:1"]
    out = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         timeout=300).stdout
    a = array.array("h")
    a.frombytes(out[:len(out) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    return a


def difference(a, b):
    return sum(map(abs, map(operator.sub, a, b)))


def frame_offsets(outs, refs, base, reach=3):
    """For each output picture, which nearby original picture it is (None when too still to tell)."""
    found = []
    for i, f in enumerate(outs):
        scores = sorted((difference(f, refs[i + base + o]), o) for o in range(-reach, reach + 1)
                        if 0 <= i + base + o < len(refs))
        if len(scores) < 2 * reach + 1:
            found.append(None)
            continue
        best, second = scores[0][0], scores[1][0]
        found.append(scores[0][1] if second > 400 and best < 0.6 * second else None)
    return found


def most_common(values):
    values = [v for v in values if v is not None]
    if len(values) < 3:
        return None
    top = max(set(values), key=values.count)
    return top if values.count(top) >= 0.6 * len(values) else None


def sound_lag(seg, ref, at, reach):
    """How many samples seg sits after position `at` in ref. None if seg is too quiet."""
    n = len(seg)
    if n < 100 or sum(map(operator.mul, seg, seg)) < n * 40 ** 2:
        return None

    def score(lag):
        s = at + lag
        if s < 0 or s + n > len(ref):
            return -1.0
        r = ref[s:s + n]
        return sum(map(operator.mul, seg, r)) / (math.sqrt(sum(map(operator.mul, r, r))) + 1e-9)

    best = max(range(-reach, reach + 1), key=score)
    return best if score(best) > 0 else None


def stream_ends(ffmpeg, path):
    """Length of the picture and of the sound, and how many gaps the picture has."""
    out = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-i", path, "-map", "0:V:0", "-map", "0:a:0?",
                          "-c", "copy", "-f", "framecrc", "pipe:1"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=1800).stdout.decode()
    tb, ends, pts = {}, {}, []
    for line in out.splitlines():
        m = re.match(r"#tb (\d+): (\d+)/(\d+)", line)
        if m:
            tb[int(m.group(1))] = int(m.group(2)) / int(m.group(3))
            continue
        if line.startswith("#") or not line.strip():
            continue
        f = [x.strip() for x in line.split(",")]
        st, p, d = int(f[0]), int(f[2]), int(f[3])
        ends[st] = max(ends.get(st, 0.0), (p + d) * tb.get(st, 1.0))
        if st == 0:
            pts.append(p * tb.get(0, 1.0))
    pts.sort()
    steps = [b - a for a, b in zip(pts, pts[1:])]
    usual = sorted(steps)[len(steps) // 2] if steps else 0
    gaps = sum(1 for s in steps if usual and s > usual * 1.6)
    return ends.get(0, 0.0), ends.get(1, 0.0), gaps


def sound_jump(ffmpeg, out, at, original, src, stream):
    """Compares the sound around a join with the original: (jump in ms, distance after it in ms)."""
    ref = grab_sound(ffmpeg, original, src - 0.9, 1.8, stream)
    snd = grab_sound(ffmpeg, out, at - 0.6, 1.2)
    r0 = int(round(min(0.9, src) * AUDIO_RATE))
    o0 = int(round(min(0.6, at) * AUDIO_RATE))
    w0, w1 = int(0.05 * AUDIO_RATE), int(0.55 * AUDIO_RATE)
    lb = sound_lag(snd[max(0, o0 - w1):o0 - w0], ref, r0 - (o0 - max(0, o0 - w1)), int(0.15 * AUDIO_RATE))
    la = sound_lag(snd[o0 + w0:o0 + w1], ref, r0 + w0, int(0.15 * AUDIO_RATE))
    if lb is None or la is None:
        return None, None
    return (la - lb) * 1000.0 / AUDIO_RATE, abs(la) * 1000.0 / AUDIO_RATE


def check_joins(ffmpeg, out, items, original, split, progress=lambda f: None, cancelled=None):
    """Looks at every join for skipped or repeated pictures and for sound that jumps or drifts."""
    lines, problems, sync = [], 0, []
    sound = not items[0][0].has_video
    fd = 1.0 / items[0][0].fps
    joins, t = [], 0.0
    for k in range(1, len(items)):
        t += items[k - 1][1]
        prev, nxt = items[k - 1], items[k]
        joined_in_original = (split and prev[2] is not None and nxt[2] is not None
                              and abs(prev[2] + prev[1] - nxt[2]) < 0.01)
        joins.append((k, t, nxt[2] if joined_in_original else None))
    ref_stream = ref_fps = None
    if original:
        try:
            ref = Media(ffmpeg, original)
            ref_stream = ref.audio[0]
            ref_fps = None if abs(ref.fps - items[0][0].fps) < 0.05 else items[0][0].fps
        except (ValueError, OSError, IndexError, subprocess.TimeoutExpired):
            original = None
    half, pad = 0.5, 0.3
    for n, (k, at, src) in enumerate(joins):
        if cancelled is not None and cancelled.is_set():
            break
        progress(n / max(1, len(joins)))
        notes = []
        if sound:
            if src is not None and original:
                jump, off = sound_jump(ffmpeg, out, at, original, src, ref_stream)
                if jump is None:
                    notes.append(("ok", "too quiet to compare"))
                elif abs(jump) > 40:
                    notes.append(("bad", "sound jumps %d ms" % round(jump)))
            else:
                notes.append(("ok", "not compared"))
            bad = [x for kind, x in notes if kind == "bad"]
            problems += bool(bad)
            lines.append(("bad" if bad else "ok", "Join %d at %s: %s" % (k, fmt_time(at, 1), "; ".join(
                bad or [x for _, x in notes] or ["smooth"]))))
            continue
        outs = grab_frames(ffmpeg, out, at - half, 2 * half)
        cut = int(round(min(half, at) / fd))
        if src is not None and original:
            refs = grab_frames(ffmpeg, original, src - half - pad, 2 * (half + pad), ref_fps)
            base = int(round((min(half + pad, src) - min(half, at)) / fd))
            offs = frame_offsets(outs, refs, base)
            before, after = most_common(offs[:max(0, cut - 1)]), most_common(offs[cut + 1:])
            if before is None or after is None:
                notes.append(("ok", "picture too still to compare"))
            elif after != before:
                d = after - before
                notes.append(("bad", "%d frame%s %s" % (abs(d), "" if abs(d) == 1 else "s",
                                                       "skipped" if d > 0 else "repeated")))
            jump, off = sound_jump(ffmpeg, out, at, original, src, ref_stream)
            if jump is not None:
                sync.append(off)
                if abs(jump) > 12:
                    notes.append(("bad", "sound jumps %d ms" % round(jump)))
                elif off > 45:
                    notes.append(("bad", "sound %d ms off the picture" % round(off)))
            else:
                notes.append(("ok", "too quiet to compare the sound"))
        elif src is not None or (split and original is False):
            # No original to compare with: look for a frozen or jumping picture at the join.
            diffs = [difference(a, b) for a, b in zip(outs, outs[1:])]
            if len(diffs) > 6 and 0 < cut < len(diffs) + 1:
                at_join = diffs[cut - 1]
                rest = sorted(diffs[:cut - 1] + diffs[cut:])
                usual = rest[len(rest) // 2]
                if usual < 300:
                    notes.append(("ok", "picture too still to compare"))
                elif at_join < 0.15 * usual:
                    notes.append(("bad", "a frame may repeat"))
                elif at_join > 5 * usual and at_join > 2000:
                    notes.append(("bad", "the picture may jump"))
        else:
            notes.append(("ok", "different clips, not compared"))
        bad = [x for kind, x in notes if kind == "bad"]
        problems += bool(bad)
        lines.append(("bad" if bad else "ok", "Join %d at %s: %s" % (k, fmt_time(at, 1), "; ".join(
            bad or [x for _, x in notes] or ["smooth"]))))
    progress(1.0)
    expect = sum(length for _, length, _ in items)
    if sound:
        length = Media(ffmpeg, out).duration
        good = abs(length - expect) < 0.15
        problems += not good
        lines.append(("ok" if good else "bad", "Length: %s, expected %s" % (fmt_time(length, 2), fmt_time(expect, 2))))
        v_end, a_end, gaps = expect, expect, 0
    else:
        v_end, a_end, gaps = stream_ends(ffmpeg, out)
    if sound:
        pass
    elif abs(v_end - expect) > 2 * fd or abs(a_end - expect) > 0.06 or gaps:
        problems += 1
        lines.append(("bad", "Length: picture %s, sound %s, expected %s%s" % (
            fmt_time(v_end, 2), fmt_time(a_end, 2), fmt_time(expect, 2), ", %d gaps" % gaps if gaps else "")))
    else:
        lines.append(("ok", "Length: %s for picture and sound, as expected" % fmt_time(expect, 2)))
    if sync:
        worst = math.ceil(max(sync))
        lines.append(("bad", "Sound drifts up to %d ms from the original" % worst) if worst > 45 else
                     ("ok", "Sound within %d ms of the original at every join" % worst))
    checked = sum(1 for _, _, src in joins if src is not None)
    if problems:
        summary = "%d problem%s found. See below." % (problems, "" if problems == 1 else "s")
    elif not joins:
        summary = "Only one clip, so there are no joins."
    elif checked:
        summary = "All %d joins look seamless." % len(joins)
    else:
        summary = "Lengths are right. Different clips can't be compared, so only the lengths were checked."
    return {"lines": lines, "problems": problems, "summary": summary}


# ---------------------------------------------------------------- controls

def rounded(canvas, x0, y0, x1, y1, radius, **kw):
    r = min(radius, (x1 - x0) / 2, (y1 - y0) / 2)
    pts = []
    for x, y, dx, dy in ((x0, y0, 1, 1), (x1, y0, -1, 1), (x1, y1, -1, -1), (x0, y1, 1, -1)):
        corner = [(x, y + dy * r), (x, y), (x + dx * r, y)]
        if dx * dy < 0:
            corner.reverse()
        pts += [corner[0]] + corner + [corner[-1]]
    return canvas.create_polygon([v for p in pts for v in p], smooth=True, **kw)


class Button(tk.Canvas):
    """Rounded button that looks the same on every Mac. kind: primary, plain or quiet."""

    def __init__(self, parent, text, command, fnt, kind="plain", pad=13):
        self.text, self.command, self.kind, self.pad = text, command, kind, pad
        self.font = font.Font(font=fnt)
        self.enabled, self.over = True, False
        super().__init__(parent, bg=parent["bg"], highlightthickness=0, bd=0, takefocus=0,
                         width=self._wanted(), height=self.font.metrics("linespace") + (8 if kind == "quiet" else 14))
        self.bind("<Configure>", lambda e: self.draw())
        self.bind("<Enter>", lambda e: self._hover(True))
        self.bind("<Leave>", lambda e: self._hover(False))
        self.bind("<ButtonRelease-1>", self._release)

    def _wanted(self):
        return self.font.measure(self.text) + 2 * self.pad

    def _hover(self, over):
        self.over = over
        self.draw()

    def _release(self, e):
        if self.enabled and 0 <= e.x < self.winfo_width() and 0 <= e.y < self.winfo_height():
            self.command()

    def set_text(self, text):
        if text != self.text:
            self.text = text
            self.configure(width=self._wanted())
            self.draw()

    def enable(self, yes):
        if bool(yes) != self.enabled:
            self.enabled = bool(yes)
            self.draw()

    def draw(self):
        if not self.winfo_exists():
            return
        self.delete("all")
        w, h, hot = self.winfo_width(), self.winfo_height(), self.over and self.enabled
        if self.kind == "primary":
            fill, edge, ink = (ACCENT_HI if hot else ACCENT), "", "white"
            if not self.enabled:
                fill, ink = "#D3DBE0", "#7A8793"
        elif self.kind == "plain":
            fill, edge, ink = (TINT if hot else FIELD), LINE, TEXT if self.enabled else "#93A0AB"
        else:
            fill, edge, ink = (TINT if hot else self["bg"]), "", ACCENT if self.enabled else "#93A0AB"
        rounded(self, 1, 1, w - 2, h - 2, 7, fill=fill, outline=edge)
        self.create_text(w / 2, h / 2, text=self.text, fill=ink, font=self.font)


class PlayButton(tk.Canvas):
    def __init__(self, parent, command, size=50):
        super().__init__(parent, width=size, height=size, bg=parent["bg"], highlightthickness=0, bd=0, takefocus=0)
        self.size, self.playing, self.enabled, self.over = size, False, True, False
        self.bind("<Enter>", lambda e: self.set(over=True))
        self.bind("<Leave>", lambda e: self.set(over=False))
        self.bind("<ButtonRelease-1>", lambda e: self.enabled and command())
        self.set()

    def set(self, **kw):
        self.__dict__.update(kw)
        n = self.size
        self.delete("all")
        fill = "#C3CDD4" if not self.enabled else ACCENT_HI if self.over else ACCENT
        self.create_oval(1, 1, n - 2, n - 2, fill=fill, outline="")
        if self.playing:
            for x in (0.37, 0.54):
                self.create_rectangle(n * x, n * 0.33, n * (x + 0.09), n * 0.67, fill="white", outline="")
        else:
            self.create_polygon(n * 0.40, n * 0.30, n * 0.40, n * 0.70, n * 0.72, n * 0.50, fill="white", outline="")


class Segments(tk.Frame):
    """A row of choices where one is picked. choices: (label, value, available)"""

    def __init__(self, parent, var, choices, fnt, stretch=False):
        super().__init__(parent, bg=LINE, padx=1, pady=1)
        self.var, self.items = var, []
        for i, (text, value, ok) in enumerate(choices):
            lab = tk.Label(self, text=text, font=fnt, padx=12, pady=5, bd=0)
            lab.grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 1, 0))
            if stretch:
                self.columnconfigure(i, weight=1, uniform="s")
            if ok:
                lab.bind("<Button-1>", lambda e, v=value: var.set(v))
                lab.bind("<Enter>", lambda e, l=lab, v=value: var.get() != v and l.configure(bg=TINT))
                lab.bind("<Leave>", lambda e: self.draw())
            self.items.append((lab, value, ok))
        trace = var.trace_add("write", lambda *_: self.draw())
        self.bind("<Destroy>", lambda e: e.widget is self and var.trace_remove("write", trace))
        self.draw()

    def draw(self):
        for lab, value, ok in self.items:
            on = self.var.get() == value
            lab.configure(bg=ACCENT if on else FIELD, fg="white" if on else TEXT if ok else "#93A0AB")


# ---------------------------------------------------------------- join window

class JoinWindow(tk.Toplevel):
    """Pick clips, join them into one file, and check every join."""

    def __init__(self, app):
        super().__init__(app.root, bg=PANEL, padx=22, pady=18)
        self.app, self.ffmpeg = app, app.ffmpeg
        self.title("Join clips")
        self.transient(app.root)
        self.minsize(640, 600)
        self.clips = []                      # [Media]
        self.plan = None
        self.joiner = None
        self.out = None
        self.awake = None
        L, B = app._label, app._button

        L(self, "Join clips", fg=TEXT, fnt=app.f_title, anchor="w").pack(fill="x")
        L(self, "Puts video or sound clips end to end in one file. It re-encodes once, so every join can be exact.",
          fnt=app.f_small, anchor="w").pack(fill="x", pady=(2, 12))

        row = tk.Frame(self, bg=PANEL)
        row.pack(fill="x", pady=(0, 6))
        B(row, "Add clips…", self.add).pack(side="left")
        self.b_up = B(row, "Move up", lambda: self.move(-1), "quiet")
        self.b_down = B(row, "Move down", lambda: self.move(1), "quiet")
        self.b_remove = B(row, "Remove", self.remove, "quiet")
        self.b_sort = B(row, "Sort by name", self.sort, "quiet")
        for b in (self.b_sort, self.b_remove, self.b_down, self.b_up):
            b.pack(side="right")

        box = tk.Frame(self, bg=FIELD, highlightthickness=1, highlightbackground=LINE)
        box.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(box, columns=("name", "len", "size"), show="headings", selectmode="extended",
                                 height=7)
        for col, txt, w, anchor in (("name", "Clip", 330, "w"), ("len", "Length", 90, "e"), ("size", "Size", 90, "e")):
            self.tree.heading(col, text=txt, anchor=anchor)
            self.tree.column(col, width=w, minwidth=50, anchor=anchor, stretch=(col == "name"))
        sb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.empty = tk.Label(box, bg=FIELD, fg=MUTED, font=app.f_small, justify="center",
                              text="Add the clips you want to join.\nPieces from Split evenly or Shrink go back "
                                   "together frame-exact.")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.refresh_buttons())

        self.info = L(self, anchor="w", justify="left", wraplength=590, fnt=app.f_small, height=3)
        self.info.pack(fill="x", pady=(8, 8))

        opts = tk.Frame(self, bg=PANEL)
        opts.pack(fill="x")
        self.v_quality, self.v_speed = tk.StringVar(value="high"), tk.StringVar(value="slow")
        self.v_check = tk.BooleanVar(value=True)
        for i, (lab, widget) in enumerate((
                ("Quality", Segments(opts, self.v_quality, [("High", "high", True), ("Smaller file", "small", True)],
                                     app.f)),
                ("Speed", Segments(opts, self.v_speed, [("Better picture", "slow", True),
                                                        ("Faster (Mac video chip)", "fast", IS_MAC)], app.f)),
                ("Afterwards", tk.Checkbutton(opts, text="Check every join for skips and lag", variable=self.v_check,
                                              bg=PANEL, fg=TEXT, activebackground=PANEL, selectcolor=FIELD,
                                              font=app.f, highlightthickness=0, bd=0)))):
            L(opts, lab, anchor="w").grid(row=i, column=0, sticky="w", padx=(0, 16), pady=4)
            widget.grid(row=i, column=1, sticky="w", pady=4)

        self.bar = ttk.Progressbar(self, maximum=1.0)
        self.status = L(self, fnt=app.f_small, anchor="w", justify="left", wraplength=590)
        self.status.pack(fill="x", pady=(10, 0))
        self.report = tk.Text(self, height=7, bg=FIELD, fg=TEXT, font=app.f_small, relief="flat", wrap="word",
                              highlightthickness=1, highlightbackground=LINE, padx=8, pady=6)
        self.report.tag_configure("bad", foreground=WARN)
        self.report.tag_configure("ok", foreground=TEXT)

        foot = tk.Frame(self, bg=PANEL)
        foot.pack(side="bottom", fill="x", pady=(12, 0))
        self.b_go = B(foot, "Join", self.go, "primary")
        self.b_go.pack(side="right")
        self.b_close = B(foot, "Close", self.close)
        self.b_close.pack(side="right", padx=(0, 8))
        self.b_show = B(foot, "Show file", self.show_file, "quiet")
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda e: self.close())
        self.refresh()
        self.geometry("+%d+%d" % (app.root.winfo_rootx() + 160, app.root.winfo_rooty() + 40))
        self.focus_set()

    # -- the list
    def add(self):
        paths = filedialog.askopenfilenames(parent=self, title="Choose clips to join", filetypes=file_types())
        if not paths:
            return
        self.configure(cursor="watch")
        self.update_idletasks()
        bad = []
        have = {os.path.abspath(m.path) for m in self.clips}
        for p in sorted(paths, key=lambda x: natural_key(os.path.basename(x))):
            if os.path.abspath(p) in have:
                continue
            try:
                self.clips.append(Media(self.ffmpeg, p))
            except (ValueError, OSError, subprocess.TimeoutExpired):
                bad.append(os.path.basename(p))
        self.configure(cursor="")
        if bad:
            messagebox.showerror(APP_NAME, "Couldn't open %s." % ", ".join(bad[:5]), parent=self)
        self.refresh(sort_split=True)

    def selected(self):
        ids = self.tree.get_children()
        return [ids.index(i) for i in self.tree.selection()]

    def move(self, step):
        rows = sorted(self.selected(), reverse=step > 0)
        if not rows or not 0 <= rows[0] + step < len(self.clips):
            return
        for i in rows:
            self.clips[i], self.clips[i + step] = self.clips[i + step], self.clips[i]
        self.refresh(select=[i + step for i in rows])

    def remove(self):
        for i in sorted(self.selected(), reverse=True):
            del self.clips[i]
        self.refresh()

    def sort(self):
        self.clips.sort(key=lambda m: natural_key(os.path.basename(m.path)))
        self.refresh()

    def refresh(self, select=(), sort_split=False):
        self.plan = self.make_plan(sort_split)
        self.tree.delete(*self.tree.get_children())
        for i, m in enumerate(self.clips):
            length = self.plan["items"][i][1] if self.plan else m.duration
            self.tree.insert("", "end", iid=str(i), values=(os.path.basename(m.path), fmt_time(length, 1),
                                                            human_size(m.bytes)))
        self.tree.selection_set([str(i) for i in select])
        if self.clips:
            self.empty.place_forget()
        else:
            self.empty.place(relx=0.5, rely=0.5, anchor="center")
        self.info.configure(text=self.plan["note"] if self.plan else "",
                            fg=WARN if self.plan and self.plan.get("mixed") else MUTED)
        self.refresh_buttons()

    def refresh_buttons(self):
        busy = self.joiner is not None
        sel = bool(self.tree.selection())
        for b in (self.b_up, self.b_down, self.b_remove):
            b.enable(sel and not busy)
        self.b_sort.enable(len(self.clips) > 1 and not busy)
        self.b_go.enable(busy or (len(self.clips) > 1 and self.plan and not self.plan.get("mixed")))
        self.b_go.set_text("Cancel" if busy else "Join")

    def make_plan(self, sort_split):
        """Work out how to join: pieces of one video, or separate clips."""
        if not self.clips:
            return None
        if len({m.has_video for m in self.clips}) > 1:
            return {"split": False, "original": None, "items": [(m, m.duration, None) for m in self.clips],
                    "mixed": True, "note": "These are video and sound files mixed together. Join the videos and "
                                           "the sound files separately."}
        found = find_split([m.path for m in self.clips])
        if found:
            original, spans = found
            if sort_split:
                order = sorted(range(len(self.clips)), key=lambda i: spans[i][0])
                self.clips, spans = [self.clips[i] for i in order], [spans[i] for i in order]
            items = [(m, b - a, a) for m, (a, b) in zip(self.clips, spans)]
            name = os.path.basename(original) if original else "one video"
            note = "These are pieces of %s. Each is trimmed to its exact in and out points" % name
            note += (", and every join is checked against the original." if original else
                     ". The original isn't where it was, so joins are checked within the joined file.")
            gaps = sum(1 for x, y in zip(items, items[1:]) if abs(x[2] + x[1] - y[2]) > 0.01)
            if gaps:
                note += " %d join%s skip%s part of the original." % (gaps, "" if gaps == 1 else "s",
                                                                    "s" if gaps == 1 else "")
            return {"split": True, "original": original, "items": items, "note": note}
        if found is False:
            items, at = [], 0.0
            for m in self.clips:
                items.append((m, m.duration, at))
                at += m.duration
            return {"split": True, "original": None, "items": items,
                    "note": "These look like pieces of one video, joined in this order. Clip Cutter's record "
                            "of where they came from isn't in their folder, so joins are checked within the "
                            "joined file."}
        first = self.clips[0]
        note = "Clips are joined end to end in this order."
        sizes = {(m.width, m.height) for m in self.clips}
        if not first.has_video:
            pass
        elif len(sizes) > 1:
            note += " Their picture sizes differ, so all are fitted to %d x %d with black bars." % (
                first.width, first.height)
        if any(abs(m.fps - first.fps) > 0.05 for m in self.clips):
            note += " All play at %g fps." % round(first.fps, 3)
        return {"split": False, "original": None, "items": [(m, m.duration, None) for m in self.clips],
                "note": note}

    # -- joining
    def go(self):
        if self.joiner:
            self.joiner.cancel()
            return
        plan = self.plan
        if not plan or len(self.clips) < 2 or plan.get("mixed"):
            return
        first = self.clips[0].path
        base = os.path.splitext(os.path.basename(plan["original"] or first))[0]
        base = re.sub(r"_?\d+of\d+(_small)?$", "", base) if plan["split"] else base
        ext, kind = ".mp4", "MP4 video"
        if not self.clips[0].has_video:
            ext = self.app.sound_ext(first)
            kind = ext[1:].upper() + " sound"
        path = filedialog.asksaveasfilename(parent=self, title="Save the joined file", defaultextension=ext,
                                            initialdir=os.path.dirname(first), initialfile=base + "_joined" + ext,
                                            filetypes=[(kind, "*" + ext)])
        if not path:
            return
        path = with_ext(path, ext)
        if any(os.path.exists(path) and os.path.samefile(path, m.path) for m in self.clips):
            messagebox.showerror(APP_NAME, "That's one of the clips. Choose another name.", parent=self)
            return
        try:
            free = shutil.disk_usage(os.path.dirname(path)).free
        except OSError:
            free = None
        need = sum(m.bytes for m in self.clips) * (0.5 if self.v_quality.get() == "small" else 1.0)
        if free is not None and need > free and not messagebox.askyesno(
                APP_NAME, "This may need about %s but only %s is free there. Join anyway?"
                          % (human_size(need), human_size(free)), parent=self):
            return
        self.out = path
        self.joiner = Joiner(self.ffmpeg, plan["items"], path, plan["split"], self.v_quality.get(),
                             self.v_speed.get() == "fast", self.v_check.get(), plan["original"])
        self.began = time.monotonic()
        if IS_MAC:
            try:
                self.awake = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
            except OSError:
                self.awake = None
        self.joiner.start()
        self.report.pack_forget()
        self.b_show.pack_forget()
        self.bar["value"] = 0
        self.bar.pack(fill="x", pady=(12, 0), before=self.status)
        self.status.configure(text="Starting…", fg=MUTED)
        self.refresh_buttons()
        self.poll()

    def poll(self):
        j = self.joiner
        if not j:
            return
        share = 0.9 if j.check else 1.0
        while True:
            try:
                kind, info = j.events.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                self.bar["value"] = info * share
                spent = time.monotonic() - self.began
                text = "Joining… %d%%" % (info * 100)
                if spent > 20 and info > 0.01:
                    text += ", " + time_left(spent * (1 - info) / info)
                self.status.configure(text=text)
            elif kind == "checking":
                self.bar["value"] = share + (1 - share) * info
                self.status.configure(text="Checking the joins… %d%%" % (info * 100))
            else:
                self.finish(kind, info)
                return
        self.after(150, self.poll)

    def finish(self, kind, info):
        self.joiner = None
        kill(self.awake)
        if self.awake:
            self.awake.wait()
            self.awake = None
        self.bar.pack_forget()
        name = os.path.basename(self.out)
        if kind == "cancelled":
            self.status.configure(text="Stopped. Nothing was saved.", fg=WARN)
        elif kind == "failed":
            self.status.configure(text="The join failed.", fg=WARN)
            messagebox.showerror(APP_NAME, "Couldn't join the clips.\n\n%s" % info, parent=self)
        else:
            self.b_show.pack(side="left")
            if info is None:
                self.status.configure(text="Saved %s." % name, fg=MUTED)
            else:
                self.status.configure(text="Saved %s. %s" % (name, info["summary"]),
                                      fg=WARN if info["problems"] else MUTED)
                self.report.configure(state="normal")
                self.report.delete("1.0", "end")
                for tag, line in info["lines"]:
                    self.report.insert("end", ("⚠ " if tag == "bad" else "✓ ") + line + "\n", tag)
                if info["problems"]:
                    self.report.insert("end", "\nSound pieces cut with Lossless can be off by up to 0.1 seconds. "
                                              "Export them again with Exact, then join those."
                                              if self.clips and not self.clips[0].has_video else "\nA repeated or skipped frame at a join usually means a piece "
                                              "was cut by an older version of this app. Cut that piece again, "
                                              "or join from the original.", "ok")
                self.report.configure(state="disabled")
                self.report.pack(fill="both", pady=(8, 0), after=self.status)
        self.refresh_buttons()

    def show_file(self):
        try:
            subprocess.Popen(["open", "-R", self.out] if IS_MAC else ["xdg-open", os.path.dirname(self.out)])
        except OSError:
            pass

    def close(self):
        if self.joiner:
            if not messagebox.askyesno(APP_NAME, "Stop joining and close?", parent=self):
                return
            self.joiner.cancel()
            self.joiner.join(5)
            kill(self.awake)
        self.app.join_window = None
        self.destroy()


# ---------------------------------------------------------------- window

class App:
    def __init__(self, root, ffmpeg):
        self.root, self.ffmpeg = root, ffmpeg
        self.media = None
        self.clips = []
        self.cuts = []                       # sections to leave out, as (from, to), in order
        self.undone = []                     # earlier versions of self.cuts, for Undo
        self.editing = None                  # the Clip whose values are in the fields
        self.cut_on = None                   # or the cut whose values are in them
        self.pos = 0.0
        self.mark_in = self.mark_out = None
        self.play = None
        self.play_end = None
        self.exporter = None
        self.renderer = None                 # saves the file without the cut-out sections
        self.render_out = None
        self.wave = None
        self.view = [0.0, 20.0]              # the stretch of sound on the big waveform: start, length
        self.wave_drawn = None
        self.grab = None                     # what the mouse is dragging: a mark, or a new selection
        self.awake = None
        self.export_limit = None
        self.export_results = []
        self.project_path = None
        self.dirty = False
        self.photo = None
        self.photo_size = None
        self.resize_job = None
        self.drag_resume = None
        self.sound_warned = False
        self.stills = StillGrabber(ffmpeg)
        try:
            found = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60).stdout
        except (OSError, subprocess.TimeoutExpired):
            found = b""
        self.can_mp3 = b"libmp3lame" in found
        self.export_folder = None
        self.join_window = None
        self._style()
        self.name_font = font.Font(font=self.f_small)
        self._build()
        self._bind()
        self._refresh()
        self._tick()

    # -- look
    def _style(self):
        self.root.configure(bg=BG)
        fam = font.nametofont("TkDefaultFont").actual("family")
        mono = "Menlo" if IS_MAC else "DejaVu Sans Mono"
        n = 13 if IS_MAC else 10
        self.f, self.f_small, self.f_bold = (fam, n), (fam, n - 2), (fam, n, "bold")
        self.f_title = (fam, n + 2, "bold")
        self.f_code, self.f_time = (mono, n), (mono, n + 9)   # fixed-width so running times don't jitter
        s = ttk.Style(self.root)
        s.theme_use("clam")
        s.configure(".", background=PANEL, foreground=TEXT, font=self.f, bordercolor=LINE,
                    darkcolor=PANEL, lightcolor=PANEL, troughcolor=BG, focuscolor=PANEL)
        s.configure("TEntry", fieldbackground=FIELD, foreground=TEXT, insertcolor=TEXT, padding=6,
                    bordercolor=LINE, lightcolor=FIELD, selectbackground=TEAL, selectforeground="white")
        s.map("TEntry", bordercolor=[("focus", TEAL)], lightcolor=[("focus", TEAL)])
        s.configure("Treeview", background=FIELD, fieldbackground=FIELD, foreground=TEXT, rowheight=30,
                    bordercolor=LINE, lightcolor=FIELD, darkcolor=FIELD)
        s.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        s.map("Treeview", background=[("selected", TINT)], foreground=[("selected", TEXT)])
        s.configure("Treeview.Heading", background=PANEL, foreground=MUTED, font=self.f_small, relief="flat",
                    padding=(4, 4))
        s.map("Treeview.Heading", background=[("active", PANEL)])
        s.configure("Vertical.TScrollbar", background=LINE, troughcolor=FIELD, arrowcolor=MUTED, bordercolor=FIELD,
                    gripcount=0)
        s.map("Vertical.TScrollbar", background=[("disabled", FIELD), ("active", MUTED)],
              arrowcolor=[("disabled", FIELD)])
        s.configure("Horizontal.TProgressbar", background=TEAL, troughcolor="#DCE3E7", bordercolor=PANEL,
                    lightcolor=TEAL, darkcolor=TEAL, thickness=7)

    def _label(self, parent, text="", fg=MUTED, fnt=None, **kw):
        return tk.Label(parent, text=text, bg=parent["bg"], fg=fg, font=fnt or self.f, **kw)

    def _button(self, parent, text, cmd, kind="plain"):
        return Button(parent, text, cmd, self.f_bold if kind == "primary" else self.f, kind,
                      pad=8 if kind == "quiet" else 13)

    def _build(self):
        r = self.root
        self.images = [tk.PhotoImage(data=LOGO_PNG), tk.PhotoImage(data=ICON_PNG)]
        try:
            r.iconphoto(True, self.images[1])
        except tk.TclError:
            pass

        bar = tk.Frame(r, bg=BG)
        bar.pack(fill="x", padx=18, pady=(14, 12))
        tk.Label(bar, image=self.images[0], bg=BG, bd=0).pack(side="left")
        self.b_open = self._button(bar, "Open file…", self.open_video)
        self.b_open.pack(side="right", padx=(8, 0))
        self._button(bar, "Join clips…", self.join_dialog).pack(side="right", padx=(8, 0))
        self._button(bar, "Load clip list…", self.load_project).pack(side="right", padx=(8, 0))
        self.b_save = self._button(bar, "Save clip list", self.save_project)
        self.b_save.pack(side="right", padx=(8, 0))
        names = tk.Frame(bar, bg=BG)
        names.pack(side="left", fill="x", expand=True, padx=(22, 0))
        self.l_file = self._label(names, fg=TEXT, fnt=self.f_title, anchor="w", width=1)
        self.l_file.pack(fill="x")
        self.l_info = self._label(names, fnt=self.f_small, anchor="w", width=1)
        self.l_info.pack(fill="x")

        # right: mark a clip, the list, export
        right = tk.Frame(r, bg=PANEL, width=400, highlightthickness=1, highlightbackground=LINE)
        right.pack(side="right", fill="y", padx=(0, 18), pady=(0, 18))
        right.pack_propagate(False)
        self.v_tab = tk.StringVar(value="clips")
        Segments(right, self.v_tab, [("Save clips", "clips", True), ("Cut parts out", "cut", True)], self.f,
                 stretch=True).pack(fill="x", padx=16, pady=(14, 0))
        self.v_tab.trace_add("write", lambda *_: self.tab_changed())
        self.p_clips, self.p_cut = tk.Frame(right, bg=PANEL), tk.Frame(right, bg=PANEL)
        ed = tk.Frame(self.p_clips, bg=PANEL)
        ed.pack(fill="x", padx=16, pady=(16, 0))
        ed.columnconfigure((0, 1), weight=1, uniform="half")
        head = tk.Frame(ed, bg=PANEL)
        head.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        self.b_done = self._button(head, "Done", self.deselect, "quiet")
        self.l_length = self._label(head, fnt=self.f_small)
        self.l_length.pack(side="right")
        self.l_mode = self._label(head, fg=TEXT, fnt=self.f_title, anchor="w", width=1)
        self.l_mode.pack(side="left", fill="x", expand=True)
        self.v_in, self.v_out, self.v_name, self.v_goto = (tk.StringVar() for _ in range(4))
        for col, (var, txt, cmd) in enumerate(((self.v_in, "Set in", self.set_in),
                                               (self.v_out, "Set out", self.set_out))):
            cell = tk.Frame(ed, bg=PANEL)
            cell.grid(row=1, column=col, sticky="ew", padx=(0, 5) if col == 0 else (5, 0))
            self._button(cell, txt, cmd).pack(side="left", padx=(0, 6))
            e = ttk.Entry(cell, textvariable=var, font=self.f_code, width=8)
            e.pack(side="left", fill="x", expand=True)
            e.bind("<FocusOut>", lambda ev: self.read_marks(quiet=True))
        row = tk.Frame(ed, bg=PANEL)
        row.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        self._label(row, "Name").pack(side="left", padx=(0, 10))
        self.e_name = ttk.Entry(row, textvariable=self.v_name, font=self.f)
        self.e_name.pack(side="left", fill="x", expand=True)
        row = tk.Frame(ed, bg=PANEL)
        row.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        self.b_update = self._button(row, "Save changes", self.update_clip, "primary")
        self.b_add = self._button(row, "Add clip", self.add_clip, "primary")
        self.b_add_new = self._button(row, "Add as new", self.add_clip)

        shared = tk.Frame(right, bg=PANEL)   # progress and messages, the same for both tabs
        shared.pack(side="bottom", fill="x", padx=16, pady=(0, 14))
        shared.columnconfigure(0, weight=1)
        foot = tk.Frame(self.p_clips, bg=PANEL)
        foot.pack(side="bottom", fill="x", padx=16)
        foot.columnconfigure(0, weight=1)
        self.v_mode = tk.StringVar(value="copy")
        self.f_mode = tk.Frame(foot, bg=PANEL)
        self.f_mode.grid(row=0, column=0, sticky="ew")
        self.l_exact = self._label(foot, fnt=self.f_small, anchor="w", justify="left", wraplength=362)
        self.l_exact.grid(row=1, column=0, sticky="ew", pady=(5, 10))
        self.v_mode.trace_add("write", lambda *_: self.explain_export())
        self.explain_export()
        row = tk.Frame(foot, bg=PANEL)
        row.grid(row=2, column=0, sticky="ew")
        self.b_shrink = self._button(row, "Shrink…", self.shrink_dialog)
        self.b_shrink.pack(side="right", padx=(8, 0))
        self.b_export = self._button(row, "Export all", self.export_all, "primary")
        self.b_export.pack(side="left", fill="x", expand=True)
        self.bar = ttk.Progressbar(shared, maximum=1.0)
        self.bar.grid(row=0, column=0, sticky="ew", pady=(12, 0))
        self.bar.grid_remove()
        row = tk.Frame(shared, bg=PANEL)
        row.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self.b_reveal = self._button(row, "Show files", self.reveal, "quiet")
        self.l_status = self._label(row, fnt=self.f_small, anchor="nw", justify="left", wraplength=270, height=2)
        self.l_status.pack(side="left", fill="x", expand=True)

        head = tk.Frame(self.p_clips, bg=PANEL)
        head.pack(fill="x", padx=16, pady=(20, 6))
        self._label(head, "Clips", fg=TEXT, fnt=self.f_title).pack(side="left")
        self.l_total = self._label(head, fnt=self.f_small)
        self.l_total.pack(side="left", padx=(8, 0), pady=(2, 0))
        self.b_split = self._button(head, "Split evenly…", self.split_dialog, "quiet")
        self.b_split.pack(side="right")
        self.b_delete = self._button(head, "Delete", self.delete_clip, "quiet")
        self.b_delete.pack(side="right")
        lst = tk.Frame(self.p_clips, bg=FIELD, highlightthickness=1, highlightbackground=LINE)
        lst.pack(fill="both", expand=True, padx=16, pady=(0, 14))
        self.tree = ttk.Treeview(lst, columns=("name", "in", "len", "status"), show="headings",
                                 selectmode="browse", height=3)
        for col, txt, w, anchor in (("name", "Name", 134, "w"), ("in", "Starts", 74, "e"),
                                    ("len", "Length", 70, "e"), ("status", "Export", 66, "e")):
            self.tree.heading(col, text=txt, anchor=anchor)
            self.tree.column(col, width=w, minwidth=40, anchor=anchor, stretch=(col == "name"))
        sb = ttk.Scrollbar(lst, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.l_empty = tk.Label(lst, bg=FIELD, fg=MUTED, font=self.f_small, justify="center")
        self._build_cut(self.p_cut)

        # left: picture, timeline, transport
        left = tk.Frame(r, bg=BG)
        left.pack(side="left", fill="both", expand=True, padx=18, pady=(0, 18))
        keys = tk.Frame(left, bg=BG)
        keys.pack(side="bottom", pady=(12, 0))
        for caps, text in ((("space",), "play"), (("←", "→"), "1 sec"), (("shift", "←", "→"), "10 sec"),
                           ((",", "."), "frame"), (("I",), "in"), (("O",), "out"), (("return",), "add clip")):
            for c in caps:
                cap = tk.Label(keys, text=c, bg=FIELD, fg=TEXT, font=self.f_small, padx=5, pady=0,
                               highlightthickness=1, highlightbackground=LINE)
                cap.pack(side="left", padx=(0, 2))
            lab = self._label(keys, text, fnt=self.f_small)
            lab.pack(side="left", padx=(2, 12))
            if text == "frame":
                self.hint_step = lab
        self.hint_last = (cap, lab)          # reads "X cut out" in the other tab
        ctl = tk.Frame(left, bg=BG)
        ctl.pack(side="bottom", fill="x", pady=(4, 0))
        ctl.columnconfigure((0, 2), weight=1, uniform="side")
        times = tk.Frame(ctl, bg=BG)
        times.grid(row=0, column=0, sticky="w")
        self.l_pos = self._label(times, fg=TEXT, fnt=self.f_time, anchor="w")
        self.l_pos.pack(anchor="w")
        self.l_dur = self._label(times, fnt=self.f_small, anchor="w")
        self.l_dur.pack(anchor="w", padx=2)
        mid = tk.Frame(ctl, bg=BG)
        mid.grid(row=0, column=1)
        self.b_play = PlayButton(mid, self.toggle_play)
        self.skips = []
        for item in (-10, -1, None, 1, 10):
            if item is None:
                self.b_play.pack(side="left", padx=8)
                continue
            b = self._button(mid, "%s%ds" % ("+" if item > 0 else "−", abs(item)),
                             lambda d=item: self.seek(self.pos + d), "quiet")
            b.pack(side="left")
            self.skips.append(b)
        jump = tk.Frame(ctl, bg=BG)
        jump.grid(row=0, column=2, sticky="e")
        self._label(jump, "Go to").pack(side="left", padx=(0, 6))
        self.e_goto = ttk.Entry(jump, textvariable=self.v_goto, width=9, font=self.f_code)
        self.e_goto.pack(side="left")
        self.timeline = tk.Canvas(left, height=62, bg=BG, highlightthickness=0)
        self.bottom = 38                     # lower edge of the bar; it is taller when it shows the sound
        self.timeline.pack(side="bottom", fill="x", pady=(10, 0))
        self.hover = None
        self.canvas = tk.Canvas(left, bg="black", highlightthickness=0, width=600, height=300)
        self.canvas.pack(fill="both", expand=True)
        self.c_img = self.canvas.create_image(0, 0, anchor="center")
        self.welcome = tk.Frame(self.canvas, bg="black")
        tk.Label(self.welcome, text="Cut video and audio", bg="black", fg="white",
                 font=(self.f[0], self.f[1] + 9, "bold")).pack()
        tk.Label(self.welcome, text="Opens .mp4, .mov, .mp3, .m4a, .wav and more, any size.\nYour original is never changed.",
                 bg="black", fg="#B4C0C9", font=self.f, justify="center").pack(pady=(8, 18))
        self._button(self.welcome, "Open file…", self.open_video, "primary").pack()
        self.c_msg = self.canvas.create_window(0, 0, window=self.welcome)

        menu = tk.Menu(r)
        fm = tk.Menu(menu, tearoff=0)
        acc = "Command-" if IS_MAC else "Ctrl+"
        fm.add_command(label="Open File…", command=self.open_video, accelerator=acc + "O")
        fm.add_command(label="Load Clip List…", command=self.load_project, accelerator=acc + "L")
        fm.add_command(label="Save Clip List", command=self.save_project, accelerator=acc + "S")
        fm.add_command(label="Save Clip List As…", command=lambda: self.save_project(ask=True))
        fm.add_separator()
        fm.add_command(label="Join Clips…", command=self.join_dialog, accelerator=acc + "J")
        menu.add_cascade(label="File", menu=fm)
        em = tk.Menu(menu, tearoff=0)
        em.add_command(label="Undo Cut", command=self.undo_cut, accelerator=acc + "Z")
        menu.add_cascade(label="Edit", menu=em)
        if IS_MAC:
            r.configure(menu=menu)

    def export_choices(self):
        """Lossless, Exact and, for a video with sound, Sound only."""
        for w in self.f_mode.winfo_children():
            w.destroy()
        m = self.media
        choices = [("Lossless", "copy", True), ("Exact", "exact", True)]
        if m and not m.has_video:
            self.v_mode.set("exact")
            if self.perfect():               # re-encoding these loses nothing, so there's nothing to choose
                choices = [("Lossless and exact", "exact", True)]
        else:
            choices.append(("Sound only", "sound", not m or bool(m.audio)))
            self.v_mode.set("copy")
        Segments(self.f_mode, self.v_mode, choices, self.f, stretch=True).pack(fill="x")
        self.explain_export()

    def perfect(self):
        """Sound that can be saved again without any loss."""
        ext = os.path.splitext(self.media.path)[1].lower()
        return ext == ".flac" or (ext in (".wav", ".aif", ".aiff") and self.media.codec.startswith("pcm_"))

    def explain_export(self):
        sound = self.media and not self.media.has_video
        self.l_exact.configure(text={
            "copy": "No quality loss, but a cut can be off by up to 0.1 seconds." if sound else
                    "Fast, no quality loss. A file can hold a few hidden seconds from before the clip.",
            "exact": "No quality loss, and each clip starts and ends exactly where you set it."
                     if sound and self.perfect() else
                     "Re-encodes each clip, so it starts and ends exactly where you set it." if sound else
                     "Slower. Re-encodes each clip, so nothing from before the clip is in the file.",
            "sound": "Saves just the sound of each clip, as %s." % self.sound_ext()[1:].upper()}[self.v_mode.get()])

    def sound_ext(self, path=None):
        """The kind of sound file to save: like the one at `path` when we can, else MP3."""
        usual = ".mp3" if self.can_mp3 else ".m4a"
        ext = os.path.splitext(path)[1].lower() if path else usual
        if ext in (".wav", ".aif", ".aiff", ".flac", ".m4a") or ext == usual:
            return ext
        return ".m4a" if ext in (".aac", ".caf") else usual

    def reveal(self):
        try:
            if IS_MAC and self.v_tab.get() == "cut" and self.render_out:
                subprocess.Popen(["open", "-R", self.render_out])
            else:
                subprocess.Popen(["open" if IS_MAC else "xdg-open", self.export_folder])
        except OSError:
            pass

    def _bind(self):
        r = self.root
        mod = "Command" if IS_MAC else "Control"
        for key, fn in (("o", self.open_video), ("l", self.load_project), ("s", self.save_project),
                        ("j", self.join_dialog), ("z", self.undo_cut)):
            r.bind("<%s-%s>" % (mod, key), lambda e, fn=fn: (fn(), "break")[1])
        r.bind("<Key>", self.on_key)
        self.e_goto.bind("<Return>", lambda e: (self.goto(), "break")[1])
        self.canvas.bind("<Button-1>", self.canvas_press)
        self.canvas.bind("<B1-Motion>", self.canvas_move)
        self.canvas.bind("<ButtonRelease-1>", self.canvas_release)
        for wheel, by in (("<MouseWheel>", None), ("<Button-4>", 1), ("<Button-5>", -1)):
            self.canvas.bind(wheel, lambda e, by=by: self.zoom(
                (1.25 if by or not IS_MAC else 1.06) ** (-1 if (by or e.delta) > 0 else 1), e.x))
        self.canvas.bind("<Configure>", self.on_resize)
        self.timeline.bind("<Configure>", lambda e: self.draw_timeline())
        self.timeline.bind("<Button-1>", self.drag_start)
        self.timeline.bind("<B1-Motion>", self.drag_move)
        self.timeline.bind("<ButtonRelease-1>", self.drag_end)
        self.timeline.bind("<Motion>", lambda e: self.draw_hover(e.x))
        self.timeline.bind("<Leave>", lambda e: self.draw_hover(None))
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<ButtonRelease-1>", self.on_clip_click)
        self.cut_tree.bind("<<TreeviewSelect>>", self.on_cut_select)
        self.cut_tree.bind("<ButtonRelease-1>", self.on_cut_click)
        r.protocol("WM_DELETE_WINDOW", self.quit)
        if IS_MAC:
            r.createcommand("::tk::mac::Quit", self.quit)

    def on_key(self, e):
        if e.state & 0xC:                    # Control / Command combinations
            return
        key = e.keysym
        if isinstance(e.widget, (ttk.Entry, tk.Entry)):
            if key in ("Return", "KP_Enter"):
                self.commit()
            elif key == "Escape":
                self.canvas.focus_set()
            return
        shift = bool(e.state & 1)
        actions = {
            "space": self.toggle_play, "i": self.set_in, "o": self.set_out,
            "return": self.commit, "kp_enter": self.commit,
            "left": lambda: self.seek(self.pos - (10 if shift else 1)),
            "right": lambda: self.seek(self.pos + (10 if shift else 1)),
            "comma": lambda: self.step(-1), "period": lambda: self.step(1),
            "backspace": self.delete_clip, "delete": self.delete_clip,
            "escape": self.deselect, "x": self.cut_out,
            "minus": lambda: self.zoom(1.5), "equal": lambda: self.zoom(1 / 1.5), "plus": lambda: self.zoom(1 / 1.5),
        }
        if key.lower() in actions:
            actions[key.lower()]()

    # -- files
    def status(self, text, warn=False):
        self.l_status.configure(text=text, fg=WARN if warn else MUTED)

    def confirm_discard(self):
        """Offer to save unsaved work. False means 'stay here'."""
        if not self.dirty or not (self.clips or self.cuts):
            return True
        ans = messagebox.askyesnocancel(APP_NAME, "Save your clip list first?", parent=self.root)
        return False if ans is None else (self.save_project() if ans else True)

    def busy(self):
        busy = bool(self.exporter or self.renderer)
        if busy:
            messagebox.showinfo(APP_NAME, "Please wait for the export to finish, or cancel it first.",
                                parent=self.root)
        return busy

    def ask_video(self, title="Choose a video or sound file"):
        return filedialog.askopenfilename(parent=self.root, title=title, filetypes=file_types())

    def open_video(self):
        if self.busy() or not self.confirm_discard():
            return
        path = self.ask_video()
        if path and self.load_media(path):
            self.clips, self.cuts, self.undone, self.project_path, self.dirty = [], [], [], None, False
            self.deselect()
            self._refresh()

    def load_media(self, path):
        self.root.configure(cursor="watch")
        self.root.update_idletasks()
        try:
            media = Media(self.ffmpeg, path)
        except (ValueError, OSError, subprocess.TimeoutExpired) as e:
            messagebox.showerror(APP_NAME, "Couldn't open this file.\n\n%s" % e, parent=self.root)
            return False
        finally:
            self.root.configure(cursor="")
        self.pause(refresh=False)
        self.media, self.pos = media, 0.0
        if self.wave:
            self.wave.stop()
            self.wave = None
        self.view = [0.0, min(20.0, max(1.0, media.duration))]
        self.photo = self.render_out = None
        self.canvas.itemconfigure(self.c_img, image="")
        self.canvas.itemconfigure(self.c_msg, state="hidden")
        self.canvas.configure(bg="black" if media.has_video else INK)
        self.export_choices()
        self.save_choices()
        self.need_wave()
        self.draw_wave()
        self.hint_step.configure(text="frame" if media.has_video else "tiny step")
        self.canvas.focus_set()
        self.status("")
        self.seek(0)
        return True

    def save_project(self, ask=False):
        if not self.media:
            return False
        path = self.project_path
        if ask or not path:
            stem = os.path.splitext(os.path.basename(self.media.path))[0]
            path = filedialog.asksaveasfilename(parent=self.root, title="Save clip list", defaultextension=".json",
                                                initialdir=os.path.dirname(self.media.path),
                                                initialfile=stem + "_clips.json",
                                                filetypes=[("Clip list", "*.json")])
            if not path:
                return False
        data = {"app": APP_NAME, "version": 1, "video": self.media.path,
                "clips": [dict({"name": c.name, "in": round(c.start, 4), "out": round(c.end, 4)},
                               **({"max_mb": c.max_mb} if c.max_mb else {})) for c in self.clips]}
        if self.cuts:
            data["cut_out"] = [{"in": round(a, 4), "out": round(b, 4)} for a, b in self.cuts]
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        except OSError as e:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
            messagebox.showerror(APP_NAME, "Couldn't save the clip list.\n\n%s" % e, parent=self.root)
            return False
        self.project_path, self.dirty = path, False
        self.status("Saved %s" % os.path.basename(path))
        self._refresh()
        return True

    def load_project(self):
        if self.busy() or not self.confirm_discard():
            return
        path = filedialog.askopenfilename(parent=self.root, title="Load clip list",
                                          filetypes=[("Clip list", "*.json"), ("All files", "*")])
        if path:
            self.load_project_file(path)

    def load_project_file(self, path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            video = str(data["video"])
            clips = [Clip(str(c["name"]), float(c["in"]), float(c["out"]),
                          float(c["max_mb"]) if c.get("max_mb") else None) for c in data["clips"]]
            cuts = [(float(c["in"]), float(c["out"])) for c in data.get("cut_out", [])]
        except (OSError, ValueError, KeyError, TypeError) as e:
            messagebox.showerror(APP_NAME, "This isn't a clip list I can read.\n\n%r" % e, parent=self.root)
            return
        moved = False
        if not os.path.isfile(video):
            beside = os.path.join(os.path.dirname(path), os.path.basename(video))
            moved = True
            if os.path.isfile(beside):
                video = beside
            else:
                messagebox.showinfo(APP_NAME, "The file has moved. Please find:\n\n%s" % os.path.basename(video),
                                    parent=self.root)
                video = self.ask_video("Find " + os.path.basename(video))
        if not video or not self.load_media(video):
            return
        self.clips, self.project_path, self.dirty = clips, path, moved
        self.cuts, self.undone = tidy_cuts(cuts, self.media.duration), []
        self.v_tab.set("cut" if self.cuts and not clips else "clips")
        self.deselect()
        self._refresh()
        over = sum(c.end > self.media.duration + 0.5 for c in clips)
        self.status("%d clips run past the end of this file. Is it the right one?" % over if over
                    else "Loaded %d clips%s" % (len(clips), ", %d cuts" % len(self.cuts) if self.cuts else ""), warn=bool(over))

    def join_dialog(self):
        if self.join_window and self.join_window.winfo_exists():
            self.join_window.lift()
            return
        self.pause()
        self.join_window = JoinWindow(self)

    def quit(self):
        if self.join_window and self.join_window.winfo_exists() and self.join_window.joiner:
            self.join_window.close()
            if self.join_window:
                return
        if (self.exporter or self.renderer) and not messagebox.askyesno(APP_NAME, "An export is running. Stop it and quit?",
                                                     parent=self.root):
            return
        if not self.confirm_discard():
            return
        if self.exporter:
            self.exporter.cancel()
            self.exporter.join(5)
        if self.renderer:
            self.renderer.cancel()
            self.renderer.join(5)
        if self.wave:
            self.wave.stop()
        if self.play:
            self.play.stop()
        self.root.destroy()

    # -- transport
    def box(self):
        """Preview frame size: fits the canvas in the video's shape, at most 960x540-ish."""
        cw, ch = max(160, self.canvas.winfo_width()), max(90, self.canvas.winfo_height())
        k = min(1.0, (960 * 540 / float(cw * ch)) ** 0.5)
        return max(2, int(cw * k) // 2 * 2), max(2, int(ch * k) // 2 * 2)

    def clamp(self, t):
        return min(max(0.0, t), max(0.0, self.media.duration - 1.0 / self.media.fps))

    def show(self, size, rgb):
        self.photo = tk.PhotoImage(data=b"P6 %d %d 255\n" % size + rgb, format="PPM")
        self.canvas.itemconfigure(self.c_img, image=self.photo)

    def seek(self, t, exact=True):
        if not self.media:
            return
        was_playing = self.play is not None
        if was_playing:
            self.pause(refresh=False)
        self.pos = self.clamp(t)
        self.play_end = None
        if was_playing:
            self.start_play(self.pos)
        else:
            self.stills.ask(self.media, self.pos, self.box(), exact)
        self.draw_position()

    def step(self, n):
        if self.media:
            self.pause()
            self.seek((round(self.pos * self.media.fps) + n) / self.media.fps)

    def goto(self):
        t = parse_time(self.v_goto.get())
        if t is None:
            self.status("Type a time like 1:02:30 or 62:30", warn=True)
        elif self.media:
            self.canvas.focus_set()
            self.seek(t)

    def start_play(self, t, end=None):
        if not self.media:
            return
        if self.play:
            self.play.stop()
        self.stills.cancel()
        t = self.clamp(t)
        spans = [(t, self.media.duration)]
        if self.cutting():                   # skip what is cut out, as the saved file will
            spans = kept_spans(self.cuts, self.media.duration, t)
            if not spans:
                self.play = None
                self.b_play.set(playing=False)
                return
        self.pos, self.play_end = spans[0][0], end
        self.play = Playback(self.ffmpeg, self.media, spans, self.box())
        self.b_play.set(playing=True)

    def pause(self, refresh=True):
        if self.play:
            self.play.stop()
            self.play = None
            if refresh:
                self.stills.ask(self.media, self.pos, self.box())
        self.b_play.set(playing=False)

    def toggle_play(self):
        if not self.media:
            return
        if self.play:
            self.pause()
        else:
            at_end = self.pos >= self.media.duration - 2.0 / self.media.fps or (
                self.cutting() and not kept_spans(self.cuts, self.media.duration, self.pos))
            self.start_play(0 if at_end else self.pos)

    def _tick(self):
        p = self.play
        if p:
            if p.running():
                frame = p.next_frame()
                if frame:
                    self.show(p.size, frame[1])
                self.pos = min(p.position(), self.media.duration)
                if self.play_end is not None and self.pos >= self.play_end:
                    self.pos = self.play_end
                    self.play_end = None
                    self.pause()
                elif p.ended():
                    self.pos = self.clamp(p.spans[-1][1])
                    self.pause()
                self.draw_position()
            if p.sound_error and not self.sound_warned:
                self.sound_warned = True
                self.status("No sound in preview (%s). Exported clips still have sound." % p.sound_error, warn=True)
        else:
            latest = None
            while True:
                try:
                    latest = self.stills.results.get_nowait()
                except queue.Empty:
                    break
            # While dragging, show every finished frame; otherwise only the one asked for last.
            if latest and latest[2] and (latest[0] == self.stills.serial or self.drag_resume is not None):
                self.show(latest[1], latest[2])
        self.poll_export()
        self.poll_render()
        self.poll_wave()
        self.root.after(12, self._tick)

    def on_resize(self, e):
        self.canvas.coords(self.c_img, e.width // 2, e.height // 2)
        self.canvas.coords(self.c_msg, e.width // 2, e.height // 2)
        if self.resize_job:
            self.root.after_cancel(self.resize_job)
        self.resize_job = self.root.after(200, self.after_resize)

    def after_resize(self):
        self.resize_job = None
        if self.media:
            if self.play:
                self.start_play(self.pos, self.play_end)
            else:
                self.stills.ask(self.media, self.pos, self.box())
            self.draw_wave()

    # -- timeline
    def x_of(self, t):
        return 8 + (self.timeline.winfo_width() - 16) * min(1.0, t / self.media.duration)

    def t_of(self, x):
        return self.media.duration * min(1.0, max(0.0, (x - 8) / max(1.0, self.timeline.winfo_width() - 16.0)))

    def draw_timeline(self):
        c = self.timeline
        c.delete("all")
        w = c.winfo_width()
        cutting = self.cutting()
        waves = bool(self.wave and self.wave.peaks and (cutting or not self.media.has_video))
        top, bottom = 16, 64 if waves else 38
        if bottom != self.bottom:
            self.bottom = bottom
            c.configure(height=bottom + 24)
        rounded(c, 8, top, w - 8, bottom, 5, fill="#D3DBE0", outline="")
        if not self.media:
            return
        if cutting:                          # the bar is what stays, with the cut-out sections taken away
            for a, b in kept_spans(self.cuts, self.media.duration):
                c.create_rectangle(self.x_of(a), top, self.x_of(b), bottom, fill=TEAL, outline="")
        if waves:
            self.draw_sound(c, 0.0, self.media.duration, 8, w - 8, top + 2, bottom - 2,
                            "#CFE3E8" if cutting else "#8FA3AF")
        if cutting:
            for i, (a, b) in enumerate(self.cuts):
                self.draw_gone(c, self.x_of(a), max(self.x_of(b), self.x_of(a) + 3), top, bottom, i == self.cut_on)
        step = next((s for s in (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200)
                     if s * (w - 16) / self.media.duration >= 74), 14400)
        t = 0
        while t <= self.media.duration:
            x = self.x_of(t)
            c.create_line(x, bottom + 2, x, bottom + 6, fill="#93A0AB")
            if x < w - 44:
                c.create_text(x if t else x - 1, bottom + 15, text=fmt_time(t, 0), fill=MUTED, font=self.f_small,
                              anchor="center" if t else "w")
            t += step
        for clip in [] if cutting else self.clips:
            a, b = self.x_of(clip.start), self.x_of(clip.end)
            on = clip is self.editing
            c.create_rectangle(a, top, max(b, a + 2), bottom, outline=BG, fill=ACCENT if on else TEAL)
            if b - a > 56:
                text = clip.name
                while len(text) > 3 and self.name_font.measure(text) > b - a - 12:
                    text = text[:-2].rstrip("…") + "…"
                c.create_text(a + 6, (top + bottom) / 2, text=text, anchor="w", fill="white", font=self.f_small)
        # In and Out are a silver and a teal ball, joined by a line
        if self.mark_in is not None and self.mark_out is not None and self.mark_out > self.mark_in:
            c.create_line(self.x_of(self.mark_in), 8, self.x_of(self.mark_out), 8, fill=ACCENT, width=2)
        for t, light, dark in ((self.mark_in, "#FFFFFF", "#A9B8C0"), (self.mark_out, "#6FA9B8", "#2D5D73")):
            if t is not None:
                x = self.x_of(t)
                c.create_line(x, 8, x, bottom, fill=ACCENT, width=2)
                c.create_oval(x - 6, 2, x + 6, 14, fill=dark, outline=ACCENT)
                c.create_oval(x - 4, 3, x + 3, 10, fill=light, outline="")
        c.create_line(0, 0, 0, 0, fill=TEXT, width=2, tags="head")
        c.create_polygon(0, 0, 0, 0, 0, 0, fill=TEXT, outline="", tags="knob")
        self.draw_position()

    def draw_hover(self, x):
        c = self.timeline
        c.delete("hover")
        if x is None or not self.media:
            return
        low = self.bottom
        c.create_line(x, 16, x, low, fill=TEXT, dash=(2, 2), tags="hover")
        half = self.name_font.measure("0:00:00") / 2 + 6
        mid = min(max(x, half + 2), c.winfo_width() - half - 2)
        c.create_rectangle(mid - half, low + 6, mid + half, low + 23, fill=TEXT, outline="", tags="hover")
        c.create_text(mid, low + 14.5, text=fmt_time(self.t_of(x), 0), fill="white", font=self.f_small, tags="hover")

    def draw_position(self):
        self.l_pos.configure(text=fmt_time(self.pos))
        if self.media and self.timeline.find_withtag("head"):
            x = self.x_of(self.pos)
            low = self.bottom
            self.timeline.coords("head", x, 12, x, low + 6)
            self.timeline.coords("knob", x - 6, low + 11, x + 6, low + 11, x, low + 2)
        self.draw_badge()
        self.move_wave_head()

    def drag_start(self, e):
        self.canvas.focus_set()
        if self.media and e.y <= 16 and self.grab_mark(e.x, self.x_of):
            return
        self.pressed = e.x
        if self.media:
            self.drag_resume = self.play is not None
            self.pause(refresh=False)
            self.seek(self.t_of(e.x), exact=False)

    def drag_move(self, e):
        if self.grab:
            self.move_mark(self.t_of(e.x))
        elif self.media and self.drag_resume is not None:
            self.seek(self.t_of(e.x), exact=False)

    def drag_end(self, e):
        if self.grab:
            self.drop_mark()
        elif self.media and self.drag_resume is not None:
            resume, self.drag_resume = self.drag_resume, None
            self.seek(self.t_of(e.x))
            if self.cutting() and abs(e.x - self.pressed) < 4 and self.pick_cut(self.t_of(e.x)):
                return
            if resume:
                self.start_play(self.pos)

    def grab_mark(self, x, x_of):
        """Take hold of the In or Out mark if the mouse is on it."""
        near = [(abs(x_of(t) - x), which) for which, t in (("in", self.mark_in), ("out", self.mark_out)) if t is not None]
        self.grab = min(near)[1] if near and min(near)[0] <= 8 else None
        if self.grab:
            self.pause()
        return bool(self.grab)

    def move_mark(self, t):
        t = min(max(0.0, t), self.media.duration)
        a, b = self.mark_in, self.mark_out
        if self.grab == "in":
            a = t if b is None else min(t, b - MIN_CLIP)
        else:
            b = t if a is None else max(t, a + MIN_CLIP)
        self.set_marks(a, b)
        self.pos = self.clamp(a if self.grab == "in" else b)
        self.stills.ask(self.media, self.pos, self.box(), False)
        self.draw_position()

    def drop_mark(self):
        self.grab = None
        self.stills.ask(self.media, self.pos, self.box())
        if self.cut_on is not None:
            self.cut_out()

    # -- the sound as a picture
    def need_wave(self):
        """Start reading the sound when there is somewhere to show it."""
        m = self.media
        if m and m.audio and not self.wave and (self.cutting() or not m.has_video):
            self.wave = Waveform(self.ffmpeg, m)
            self.wave.start()
            self.wave_drawn = (time.monotonic(), 0)

    def poll_wave(self):
        w = self.wave
        if not w or self.wave_drawn is None:
            return
        done, (when, count) = w.done, self.wave_drawn
        if not done and (len(w.peaks) == count or time.monotonic() - when < 0.6):
            return
        self.wave_drawn = None if done else (time.monotonic(), len(w.peaks))
        # Some sound files only state a rough length. Now that it's all been read, use the real one.
        if done and w.seconds and not self.media.has_video and abs(w.seconds - self.media.duration) > 0.05:
            self.pause(refresh=False)
            self.media.duration = w.seconds
            self.cuts = tidy_cuts(self.cuts, w.seconds)
            self.pos = self.clamp(self.pos)
            self._refresh()
            return
        self.draw_timeline()
        self.draw_wave()

    def draw_sound(self, c, t0, t1, x0, x1, top, bottom, color, tag="sound"):
        """The sound between two times as one filled shape."""
        n = int(x1 - x0)
        if n < 2 or not self.wave:
            return
        mid, high, step = (top + bottom) / 2.0, (bottom - top) / 2.0, (t1 - t0) / n
        size = [max(0.5, high * self.wave.loud(t0 + i * step, t0 + (i + 1) * step)) for i in range(n)]
        pts = []
        for i, h in enumerate(size):
            pts += (x0 + i, mid - h)
        for i in range(n - 1, -1, -1):
            pts += (x0 + i, mid + size[i])
        c.create_polygon(pts, fill=color, outline="", tags=tag)

    def draw_gone(self, c, x0, x1, top, bottom, on, dark=False, tag="gone"):
        """A cut-out section: striped, so it reads as taken away."""
        x0, x1 = int(round(x0)), int(round(x1))
        fill, line = ("#2B2A2E", "#6B5645") if dark else (GONE, GONE_LINE)
        c.create_rectangle(x0, top, x1, bottom, fill=fill, outline="", tags=tag)
        h, x = bottom - top, x0 - (bottom - top)
        while x < x1:                        # stripes from lower left to upper right, trimmed to the box
            a, b = max(x, x0), min(x + h, x1)
            if b > a:
                c.create_line(a, bottom - (a - x), b, bottom - (b - x), fill=line, tags=tag)
            x += 9
        c.create_rectangle(x0, top, x1, bottom, fill="", outline=WARN if on else line, width=2 if on else 1, tags=tag)

    def wave_x(self, t):
        return (t - self.view[0]) / self.view[1] * self.canvas.winfo_width()

    def wave_t(self, x):
        return min(self.media.duration, max(0.0, self.view[0] + self.view[1] * x / max(1.0, self.canvas.winfo_width())))

    def set_view(self, start, length):
        length = min(max(5.0, length), max(5.0, self.media.duration))
        self.view = [min(max(0.0, start), max(0.0, self.media.duration - length)), length]
        self.draw_wave()

    def zoom(self, by, x=None):
        if self.media and not self.media.has_video:
            x = min(max(0, self.wave_x(self.pos)), self.canvas.winfo_width()) if x is None else x
            t = self.wave_t(x)
            length = min(max(5.0, self.view[1] * by), max(5.0, self.media.duration))
            self.set_view(t - length * x / max(1.0, self.canvas.winfo_width()), length)

    def draw_wave(self):
        """The big waveform, shown where a video has its picture."""
        c = self.canvas
        c.delete("wave")
        m = self.media
        if not m or m.has_video:
            return
        w, h = c.winfo_width(), c.winfo_height()
        (t0, length), top, bottom = self.view, 34, h - 40
        t1 = min(m.duration, t0 + length)
        cutting = self.cutting()
        if self.mark_in is not None and self.mark_out is not None and self.mark_out > self.mark_in:
            c.create_rectangle(self.wave_x(self.mark_in), top, self.wave_x(self.mark_out), bottom, fill="#24405A",
                               outline="", tags="wave")
        if self.wave and self.wave.peaks:
            self.draw_sound(c, t0, t1, 0, self.wave_x(t1), top + 8, bottom - 8, "#6FB2C2", "wave")
        else:
            c.create_text(w / 2, h / 2, text="Reading the sound…", fill="#B4C0C9", font=self.f, tags="wave")
        if cutting:
            for i, (a, b) in enumerate(self.cuts):
                if b > t0 and a < t1:
                    x0, x1 = max(-4, self.wave_x(a)), min(w + 4, self.wave_x(b))
                    self.draw_gone(c, x0, max(x1, x0 + 2), top, bottom, i == self.cut_on, True, "wave")
                    self.draw_sound(c, max(a, t0), min(b, t1), max(0, x0), min(w, x1), top + 8, bottom - 8, "#56504E",
                                    "wave")
                    if x1 - x0 > 60:
                        c.create_text((max(0, x0) + min(w, x1)) / 2, top + 14, text="Cut out", fill="#E3C3A2",
                                      font=self.f_small, tags="wave")
        for clip in [] if cutting else self.clips:
            a, b = self.wave_x(clip.start), self.wave_x(clip.end)
            if b > 0 and a < w:
                c.create_rectangle(a, bottom - 5, b, bottom, outline="", fill="#FFFFFF" if clip is self.editing else TEAL,
                                   tags="wave")
                if min(b, w) - max(a, 0) > self.name_font.measure(clip.name) + 12:
                    c.create_text(max(a, 0) + 5, bottom - 14, text=clip.name, anchor="w", fill="#FFFFFF",
                                  font=self.f_small, tags="wave")
        for t in (self.mark_in, self.mark_out):
            if t is not None and t0 <= t <= t1:
                x = self.wave_x(t)
                c.create_line(x, top - 4, x, bottom, fill="#FFFFFF", width=2, tags="wave")
                c.create_oval(x - 6, top - 14, x + 6, top - 2, fill="#FFFFFF", outline=TEAL, width=2, tags="wave")
        step = next((s for s in (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600) if s * w / length >= 80), 7200)
        t = math.ceil(t0 / step) * step
        while t <= t1:
            x = self.wave_x(t)
            c.create_line(x, bottom + 2, x, bottom + 7, fill="#7D8C98", tags="wave")
            if 30 < x < w - 30:
                c.create_text(x, bottom + 16, text=fmt_time(t, 0), fill="#9AA8B3", font=self.f_small, tags="wave")
            t += step
        c.create_text(10, 12, anchor="w", fill="#9AA8B3", font=self.f_small, tags="wave",
                      text="Drag across the sound to select a part. Scroll to zoom.")
        c.create_line(0, 0, 0, 0, fill="#FFD27A", width=2, tags=("wave", "whead"))
        self.move_wave_head(False)

    def move_wave_head(self, follow=True):
        m = self.media
        if not m or m.has_video:
            return
        start, length = self.view
        if follow and not self.grab and not start - 1e-6 <= self.pos <= start + length * (0.97 if self.play else 1.0) + 1e-6 \
                and (self.pos < start or start + length < m.duration - 0.01):
            self.view[0] = min(max(0.0, self.pos - length * 0.1), max(0.0, m.duration - length))
            self.draw_wave()
        x = self.wave_x(self.pos)
        self.canvas.coords("whead", x, 24, x, self.canvas.winfo_height() - 34)

    def canvas_press(self, e):
        self.canvas.focus_set()
        if not self.media:
            return
        if self.media.has_video:
            self.toggle_play()
        elif not self.grab_mark(e.x, self.wave_x):
            self.grab = ("new", e.x, self.wave_t(e.x))

    def canvas_move(self, e):
        if isinstance(self.grab, tuple):
            _, x, t = self.grab
            if abs(e.x - x) > 4 or self.mark_in is not None and self.mark_out is not None and self.sweeping:
                if not self.sweeping:
                    self.sweeping = True
                    self.pause()
                    self.deselect()
                self.set_marks(*sorted((t, self.wave_t(e.x))))
        elif self.grab:
            self.move_mark(self.wave_t(e.x))

    def canvas_release(self, e):
        grab, self.grab = self.grab, None
        if isinstance(grab, tuple):
            swept, self.sweeping = self.sweeping, False
            if swept and self.mark_out - self.mark_in >= MIN_CLIP:
                self.seek(self.mark_in)
                if not self.cutting() and not self.v_name.get().strip():
                    self.e_name.focus_set()
                self._refresh_buttons()
            else:
                self.pick(grab[2])
        elif grab:
            self.drop_mark()

    def pick(self, t):
        """A plain click on the big waveform: go there and, on a cut-out section, select it."""
        self.seek(t)
        if self.cutting():
            self.pick_cut(t)

    def pick_cut(self, t):
        i = next((i for i, (a, b) in enumerate(self.cuts) if a <= t <= b), None)
        if i is None:
            return False
        self.pause()
        self.cut_tree.selection_set(str(i))
        return True

    def draw_badge(self):
        """Says so when the picture shown is one that won't be in the final file."""
        show = bool(self.media and self.media.has_video and self.cutting() and not self.play
                    and any(a <= self.pos + 1e-6 < b for a, b in self.cuts))
        if show != bool(self.canvas.find_withtag("badge")):
            self.canvas.delete("badge")
            if show:
                w = self.name_font.measure("Cut out") + 20
                rounded(self.canvas, 14, 14, 14 + w, 38, 6, fill=GONE, outline=GONE_LINE, tags="badge")
                self.canvas.create_text(14 + w / 2, 26, text="Cut out", fill=WARN, font=self.f_small, tags="badge")

    # -- cutting parts out
    def _build_cut(self, p):
        ed = tk.Frame(p, bg=PANEL)
        ed.pack(fill="x", padx=16, pady=(16, 0))
        ed.columnconfigure((0, 1), weight=1, uniform="half")
        head = tk.Frame(ed, bg=PANEL)
        head.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        self.b_cut_done = self._button(head, "Done", self.deselect, "quiet")
        self.l_cut_length = self._label(head, fnt=self.f_small)
        self.l_cut_length.pack(side="right")
        self.l_cut_mode = self._label(head, "Part to cut out", fg=TEXT, fnt=self.f_title, anchor="w", width=1)
        self.l_cut_mode.pack(side="left", fill="x", expand=True)
        for col, (var, txt, cmd) in enumerate(((self.v_in, "Set in", self.set_in),
                                               (self.v_out, "Set out", self.set_out))):
            cell = tk.Frame(ed, bg=PANEL)
            cell.grid(row=1, column=col, sticky="ew", padx=(0, 5) if col == 0 else (5, 0))
            self._button(cell, txt, cmd).pack(side="left", padx=(0, 6))
            e = ttk.Entry(cell, textvariable=var, font=self.f_code, width=8)
            e.pack(side="left", fill="x", expand=True)
            e.bind("<FocusOut>", lambda ev: self.read_marks(quiet=True))
        row = tk.Frame(ed, bg=PANEL)
        row.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        self.b_put = self._button(row, "Put back", self.put_back)
        self.b_cut = self._button(row, "Cut out this part", self.cut_out, "primary")
        self.b_cut.pack(side="left", fill="x", expand=True)

        foot = tk.Frame(p, bg=PANEL)
        foot.pack(side="bottom", fill="x", padx=16)
        row = tk.Frame(foot, bg=PANEL)
        row.pack(fill="x", pady=(0, 10))
        self._label(row, "Final length", fg=TEXT, fnt=self.f_title).pack(side="left")
        self.l_final = self._label(row, fg=ACCENT, fnt=self.f_title)
        self.l_final.pack(side="right")
        self.v_what, self.v_speed, self.v_sound = (tk.StringVar(value=x) for x in ("video", "slow", "mp3"))
        self.v_what.trace_add("write", lambda *_: (self.save_choices(), self._refresh_cut_buttons()))
        self.f_save = tk.Frame(foot, bg=PANEL)
        self.f_save.pack(fill="x")
        self.b_final = self._button(foot, "Save final file…", self.save_final, "primary")
        self.b_final.pack(fill="x", pady=(10, 0))

        head = tk.Frame(p, bg=PANEL)
        head.pack(fill="x", padx=16, pady=(20, 6))
        self._label(head, "Cuts", fg=TEXT, fnt=self.f_title).pack(side="left")
        self.l_cut_total = self._label(head, fnt=self.f_small)
        self.l_cut_total.pack(side="left", padx=(8, 0), pady=(2, 0))
        self.b_undo = self._button(head, "Undo", self.undo_cut, "quiet")
        self.b_undo.pack(side="right")
        lst = tk.Frame(p, bg=FIELD, highlightthickness=1, highlightbackground=LINE)
        lst.pack(fill="both", expand=True, padx=16, pady=(0, 14))
        self.cut_tree = ttk.Treeview(lst, columns=("in", "out", "len"), show="headings", selectmode="browse", height=3)
        for col, txt in (("in", "From"), ("out", "To"), ("len", "Length")):
            self.cut_tree.heading(col, text=txt, anchor="e")
            self.cut_tree.column(col, width=110, minwidth=60, anchor="e", stretch=True)
        sb = ttk.Scrollbar(lst, orient="vertical", command=self.cut_tree.yview)
        self.cut_tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.cut_tree.pack(side="left", fill="both", expand=True)
        self.l_cut_empty = tk.Label(lst, bg=FIELD, fg=MUTED, font=self.f_small, justify="center")
        self.sweeping = False
        self.export_choices()
        self.save_choices()
        self.p_clips.pack(fill="both", expand=True)

    def cutting(self):
        return self.v_tab.get() == "cut"

    def tab_changed(self):
        self.pause()
        cut = self.cutting()
        (self.p_clips if cut else self.p_cut).pack_forget()
        (self.p_cut if cut else self.p_clips).pack(fill="both", expand=True)
        self.hint_last[0].configure(text="X" if cut else "return")
        self.hint_last[1].configure(text="cut out" if cut else "add clip")
        self.canvas.focus_set()
        if not (self.exporter or self.renderer):
            self.status("")
        self.need_wave()
        a, b = self.mark_in, self.mark_out   # a part that's marked stays marked
        kept = self.editing is None and self.cut_on is None
        self.deselect()
        if kept:
            self.set_marks(a, b)
        self._refresh()
        self.draw_position()

    def save_choices(self):
        """What to save, and how: the choices depend on the file."""
        for w in self.f_save.winfo_children():
            w.destroy()
        m = self.media
        video = not m or m.has_video
        rows = []
        if video:
            rows.append((self.v_what, [("Video", "video", True), ("Sound only", "sound", not m or bool(m.audio))]))
        if m and m.has_video and not m.audio and self.v_what.get() == "sound":
            self.v_what.set("video")
            return
        if video and self.v_what.get() == "video":
            rows.append((self.v_speed, [("Better picture", "slow", True), ("Faster (Mac chip)", "fast", IS_MAC)]))
        else:
            if m and not getattr(m, "asked", False):
                m.asked = True               # start with the kind of file he opened, or MP3
                self.v_sound.set({".wav": "wav", ".aif": "wav", ".aiff": "wav", ".flac": "wav"}.get(
                    self.sound_ext(None if video else m.path), self.sound_ext(None if video else m.path)[1:]))
            rows.append((self.v_sound, [("MP3", "mp3", self.can_mp3), ("M4A", "m4a", True), ("WAV", "wav", True)]))
        for i, (var, choices) in enumerate(rows):
            Segments(self.f_save, var, choices, self.f, stretch=True).pack(fill="x", pady=(8 if i else 0, 0))

    def only_sound(self):
        return self.media.has_video and self.v_what.get() == "sound"

    def remember_cuts(self):
        self.undone.append(list(self.cuts))
        del self.undone[:-100]
        self.dirty = True

    def undo_cut(self):
        if self.undone and not self.renderer:
            self.pause()
            self.v_tab.set("cut")
            self.cuts = self.undone.pop()
            self.dirty = True
            self.deselect()
            self.status("Undone")
            self._refresh()
            self.draw_position()

    def cut_out(self):
        """Leave the marked part out. With only one mark, everything before or after it goes."""
        if not self.media or self.renderer:
            return
        if not self.cutting():
            self.status("To leave parts out, choose Cut parts out at the top.", warn=True)
            return
        self.read_marks(quiet=True)
        a, b = self.mark_in, self.mark_out
        if a is None and b is None:
            self.status("Press I where the part starts and O where it ends, then X.", warn=True)
            return
        a, b = a or 0.0, self.media.duration if b is None else min(b, self.media.duration)
        if b - a < MIN_CLIP:
            self.status("The end must come after the start.", warn=True)
            return
        cuts = [c for i, c in enumerate(self.cuts) if i != self.cut_on]
        cuts = tidy_cuts(cuts + [(a, b)], self.media.duration)
        if cuts == self.cuts:
            self.deselect()
            return
        if not kept_spans(cuts, self.media.duration):
            self.status("That would leave nothing. Keep at least one part.", warn=True)
            return
        changed = self.cut_on is not None
        self.pause()
        self.remember_cuts()
        self.cuts = cuts
        self.deselect()
        self.canvas.focus_set()
        self._refresh()
        i = next(i for i, c in enumerate(cuts) if c[0] <= a <= c[1])
        self.cut_tree.see(str(i))
        if changed:
            self.cut_tree.selection_set(str(i))
        else:
            before = kept_spans(cuts, cuts[i][0])
            self.seek(max(cuts[i][0] - 2.0, before[-1][0]) if before else cuts[i][1])
        self.status("%s. Press space to hear how it joins." % ("Changed" if changed else
                    "Cut out %s" % fmt_time(b - a, 1)))

    def put_back(self):
        if self.cut_on is not None and not self.renderer:
            a, b = self.cuts[self.cut_on]
            self.remember_cuts()
            del self.cuts[self.cut_on]
            self.deselect()
            self.status("Put back %s" % fmt_time(b - a, 1))
            self._refresh()
            self.draw_position()

    def on_cut_select(self, e):
        sel = self.cut_tree.selection()
        i = int(sel[0]) if sel else None
        if i is None or i == self.cut_on or i >= len(self.cuts):
            return
        self.cut_on = i
        self.pause(refresh=False)
        self.set_marks(*self.cuts[i])
        self.seek(self.cuts[i][0])
        self._refresh_buttons()

    def on_cut_click(self, e):
        """Clicking a cut in the list plays across it, so you hear the join."""
        iid = self.cut_tree.identify_row(e.y)
        if iid and self.media:
            self.on_cut_select(e)
            self.canvas.focus_set()
            a, b = self.cuts[int(iid)]
            before = kept_spans(self.cuts, a)
            after = kept_spans(self.cuts, self.media.duration, b)
            self.start_play(max(a - 2.0, before[-1][0]) if before else b,
                            min(after[0][0] + 2.0, after[0][1]) if after else None)

    def _refresh_cuts(self):
        rows = [(fmt_time(a), fmt_time(b), fmt_time(b - a, 1)) for a, b in self.cuts]
        old = self.cut_tree.get_children()
        if [tuple(map(str, self.cut_tree.item(i, "values"))) for i in old] != rows:
            self.cut_tree.delete(*old)
            for i, vals in enumerate(rows):
                self.cut_tree.insert("", "end", iid=str(i), values=vals)
        gone = sum(b - a for a, b in self.cuts)
        m = self.media
        self.l_cut_total.configure(text="%d, %s total" % (len(rows), fmt_time(gone, 1)) if rows else "")
        self.l_final.configure(text=fmt_time(sum(b - a for a, b in kept_spans(self.cuts, m.duration)), 1) if m else "")
        if rows:
            self.l_cut_empty.place_forget()
        else:
            self.l_cut_empty.configure(
                text=("Press I where the part starts and O where it ends,\nthen press X to cut it out."
                      + ("" if m.has_video else "\nOr drag across the sound above to select it."))
                if m else "Open a file, then mark the parts\nyou don't want in the final.")
            self.l_cut_empty.place(relx=0.5, rely=0.55, anchor="center")

    def _refresh_cut_buttons(self):
        m, on, busy = self.media, self.cut_on is not None, self.exporter or self.renderer
        self.b_cut.enable(m and not self.renderer)
        self.b_cut.set_text("Save changes" if on else "Cut out this part")
        self.l_cut_mode.configure(text="Cut %d" % (self.cut_on + 1) if on else "Part to cut out")
        self.b_undo.enable(self.undone and not self.renderer)
        self.b_put.pack_forget()
        self.b_cut_done.pack_forget()
        if on:
            self.b_put.pack(side="right", padx=(8, 0))
            self.b_cut_done.pack(side="right", padx=(8, 0), before=self.l_cut_length)
        # With nothing cut out there's still a use for this: the sound of a whole video.
        self.b_final.enable(self.renderer or (m and not busy and (self.cuts or self.only_sound())))
        self.b_final.set_text("Cancel" if self.renderer else "Save final file…")

    # -- saving the final file
    def save_final(self):
        if self.renderer:
            self.renderer.cancel()
            return
        m = self.media
        if not m or self.exporter or not (self.cuts or self.only_sound()):
            return
        picture = m.has_video and self.v_what.get() == "video"
        ext = ".mp4" if picture else "." + self.v_sound.get()
        path = filedialog.asksaveasfilename(
            parent=self.root, title="Save the final file", defaultextension=ext, initialdir=os.path.dirname(m.path),
            initialfile=os.path.splitext(os.path.basename(m.path))[0] + ("_final" if self.cuts else "_sound") + ext,
            filetypes=[("MP4 video" if picture else ext[1:].upper() + " sound", "*" + ext)])
        if path:
            self.save_final_to(with_ext(path, ext), picture)

    def save_final_to(self, path, picture):
        m = self.media
        if os.path.exists(path) and os.path.samefile(path, m.path):
            messagebox.showerror(APP_NAME, "That's the original, which is never changed. Choose another name.",
                                 parent=self.root)
            return
        spans = kept_spans(self.cuts, m.duration)
        length = sum(b - a for a, b in spans)
        rate = m.bytes / m.duration if picture else 24000 if not path.endswith(".wav") else m.rate * 6
        try:
            free = shutil.disk_usage(os.path.dirname(path)).free
        except OSError:
            free = None
        if free is not None and rate * length > free and not messagebox.askyesno(
                APP_NAME, "This may need about %s but only %s is free there. Save anyway?"
                          % (human_size(rate * length), human_size(free)), parent=self.root):
            return
        self.pause()
        self.render_out, self.export_folder = None, os.path.dirname(path)
        self.render_to, self.export_began = path, time.monotonic()
        self.bar["value"] = 0
        self.stay_awake()
        self.renderer = Renderer(self.ffmpeg, m, spans, path, picture, self.v_speed.get() == "fast")
        self.renderer.start()
        self.status("Starting…")
        self._refresh_buttons()

    def poll_render(self):
        while self.renderer:
            try:
                kind, info = self.renderer.events.get_nowait()
            except queue.Empty:
                return
            name = os.path.basename(self.render_to)
            if kind == "progress":
                self.bar["value"] = info
                spent = time.monotonic() - self.export_began
                self.status("Saving %s: %d%%%s" % (name, info * 100, ", " + time_left(spent * (1 - info) / info)
                                                   if spent > 20 and info > 0.005 else ""))
                continue
            if kind == "checking":
                self.status("Checking the new file…")
                continue
            total = self.renderer.total
            self.renderer = None
            self.let_sleep()
            if kind == "done":
                self.render_out = self.render_to
                self.status("Saved %s, but %s." % (name, info) if info else
                            "Saved %s, %s long" % (name, fmt_time(total, 1)), warn=bool(info))
            elif kind == "cancelled":
                self.status("Stopped. Nothing was saved.", warn=True)
            else:
                self.status("Couldn't save the file.", warn=True)
            self._refresh_buttons()
            if kind == "failed":
                messagebox.showerror(APP_NAME, "Couldn't save the file.\n\n%s" % info, parent=self.root)


    # -- marks and clips
    def set_marks(self, a, b):
        self.mark_in, self.mark_out = a, b
        self.v_in.set("" if a is None else fmt_time(a))
        self.v_out.set("" if b is None else fmt_time(b))
        self.show_length()
        self.draw_timeline()
        self.draw_wave()

    def show_length(self):
        a, b = self.mark_in, self.mark_out
        ok = a is not None and b is not None and b > a
        for lab in (self.l_length, self.l_cut_length):
            lab.configure(text=fmt_time(b - a, 1) + " long" if ok else "")

    def set_in(self):
        if self.media:
            self.read_marks(quiet=True)
            out = self.mark_out if self.mark_out is not None and self.mark_out > self.pos else None
            self.set_marks(self.pos, out)

    def set_out(self):
        if self.media:
            self.read_marks(quiet=True)
            self.set_marks(self.mark_in, self.pos)
            if self.cutting():
                self.canvas.focus_set()
            elif not self.v_name.get().strip():
                self.e_name.focus_set()

    def read_marks(self, quiet=False):
        """Take typed In/Out values. Returns True when they form a valid clip."""
        if not self.media:
            return False
        vals = []
        for var, old in ((self.v_in, self.mark_in), (self.v_out, self.mark_out)):
            # Keep full precision when the text wasn't touched.
            same = old is not None and var.get() == fmt_time(old)
            vals.append(old if same else parse_time(var.get()))
        self.mark_in, self.mark_out = vals
        self.show_length()
        self.draw_timeline()
        a, b = vals
        problem = None
        if a is None or b is None:
            problem = "Set both an In and an Out point (like 1:02:30)."
        elif a >= self.media.duration:
            problem = "The In point is past the end of the file."
        elif min(b, self.media.duration) - a < MIN_CLIP:
            problem = "The Out point must come after the In point."
        if problem:
            if not quiet:
                self.status(problem, warn=True)
            return False
        self.mark_out = min(b, self.media.duration)
        return True

    def taken(self, name, ignore=None):
        key = safe_filename(name).lower()
        return any(safe_filename(c.name).lower() == key for c in self.clips if c is not ignore)

    def free_next(self, name):
        name = next_name(name)
        while name and self.taken(name):
            name = next_name(name)
        return name

    def commit(self):
        if self.cutting():
            self.cut_out()
            return
        (self.update_clip if self.editing else self.add_clip)()

    def check_name(self, name, ignore=None):
        if name and not self.taken(name, ignore):
            return True
        self.status("There's already a clip called \"%s\"." % name if name else "Type a clip name.", warn=True)
        self.e_name.focus_set()
        self.e_name.selection_range(0, "end")
        return False

    def add_clip(self):
        if not self.read_marks():
            return
        name = self.v_name.get().strip()
        if self.editing and name == self.editing.name:
            name = self.free_next(name)      # a new clip started from a selected one
            self.v_name.set(name)
        if not self.check_name(name):
            return
        self.clips.append(Clip(name, self.mark_in, self.mark_out))
        self.dirty = True
        self.deselect()
        self.v_name.set(self.free_next(name))
        self.status("Added \"%s\"" % name)
        self.canvas.focus_set()
        self._refresh()
        self.tree.see(self.tree.get_children()[-1])

    def update_clip(self):
        clip = self.editing
        if not clip or not self.read_marks():
            return
        name = self.v_name.get().strip()
        if not self.check_name(name, ignore=clip):
            return
        clip.name, clip.start, clip.end, clip.status = name, self.mark_in, self.mark_out, ""
        self.dirty = True
        self.status("Updated \"%s\"" % name)
        self.canvas.focus_set()
        self._refresh()

    def delete_clip(self):
        if self.cutting():
            self.put_back()
            return
        clip = self.editing
        if clip and messagebox.askyesno(APP_NAME, "Delete \"%s\" from the list?" % clip.name, parent=self.root):
            self.clips.remove(clip)
            self.dirty = True
            self.deselect()
            self._refresh()

    def split_dialog(self):
        """Fill the clip list with equal pieces covering the whole file."""
        if not self.media or self.exporter or self.renderer:
            return
        self.pause()
        m = self.media
        d = tk.Toplevel(self.root, bg=PANEL, padx=22, pady=20)
        d.title("Split Evenly")
        d.transient(self.root)
        d.resizable(False, False)
        v_len, v_mb = tk.StringVar(value="2:20"), tk.StringVar(value="400")
        v_name = tk.StringVar(value=safe_filename(os.path.splitext(os.path.basename(m.path))[0]))
        v_mode = tk.StringVar(value="time")
        rate = m.bytes / m.duration / 1e6    # average MB per second
        Segments(d, v_mode, [("By length", "time", True), ("By file size", "size", True)], self.f, stretch=True).grid(
            row=0, column=0, columnspan=2, sticky="ew", pady=(0, 12))
        for i, (lab, var, mode) in enumerate((("Cut every (min:sec)", v_len, "time"),
                                              ("Size limit (MB)", v_mb, "size"), ("Name", v_name, None)), 1):
            self._label(d, lab, anchor="w").grid(row=i, column=0, sticky="w", padx=(0, 16))
            e = ttk.Entry(d, textvariable=var, font=self.f, width=26)
            e.grid(row=i, column=1, sticky="ew", pady=4)
            if mode:                         # clicking into a box picks that option
                e.bind("<Button-1>", lambda ev, mode=mode: v_mode.set(mode))
        info = self._label(d, anchor="w", justify="left", wraplength=400, height=3)
        info.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(10, 10))

        def values():
            length = parse_time(v_len.get())
            try:
                mb = float(v_mb.get())
            except ValueError:
                mb = 0
            if v_mode.get() == "size":       # 15% headroom: some stretches are busier than average
                length = float(int(mb * 0.85 / rate))
            return (length if length and length >= 1 else None), (mb if mb > 0 else None)

        def preview(*_):
            length, mb = values()
            if not length or not mb:
                info.configure(text="Type a length like 2:20 and a size like 400.", fg=WARN)
                return
            avg = rate * min(length, m.duration)
            text = "%d pieces of %s, about %.0f MB each." % (len(split_points(m.duration, length)),
                                                             fmt_time(min(length, m.duration), 0), avg)
            if avg > mb * 0.9:               # leave room for busier stretches
                text += (" Some may go over %g MB. %s would be safer."
                         % (mb, fmt_time(max(1, int(mb * 0.85 / rate)), 0)))
            info.configure(text=text, fg=WARN if avg > mb * 0.9 else MUTED)

        def apply(*_):
            length, mb = values()
            name = v_name.get().strip()
            if not length or not mb or not name:
                return
            replace = False
            if self.clips:
                replace = messagebox.askyesnocancel(APP_NAME, "Replace the clips already in the list?\n\n"
                                                              "Choose No to keep them too.", parent=d)
                if replace is None:
                    return
            pieces = split_points(m.duration, length)
            n = len(pieces)
            names = ["%s_%0*dof%d" % (name, len(str(n)), i + 1, n) for i in range(n)]
            if not replace and any(self.taken(x) for x in names):
                messagebox.showinfo(APP_NAME, "Some of those names are already in the list. "
                                              "Please use a different name.", parent=d)
                return
            self.clips = ([] if replace else self.clips) + [Clip(x, a, b, mb) for x, (a, b) in zip(names, pieces)]
            self.dirty = True
            d.destroy()
            self.deselect()
            self._refresh()
            self.status("Added %d pieces. Click Export all to cut them." % n)
            self.canvas.focus_set()

        for var in (v_len, v_mb, v_mode):
            var.trace_add("write", preview)
        row = tk.Frame(d, bg=PANEL)
        row.grid(row=5, column=0, columnspan=2, sticky="e")
        self._button(row, "Cancel", d.destroy).pack(side="left", padx=(0, 8))
        self._button(row, "Add pieces", apply, "primary").pack(side="left")
        d.bind("<Return>", apply)
        d.bind("<Escape>", lambda e: d.destroy())
        preview()
        d.geometry("+%d+%d" % (self.root.winfo_rootx() + 240, self.root.winfo_rooty() + 160))
        d.grab_set()
        d.focus_set()

    def shrink_dialog(self):
        """Make small copies of the whole file, or of the listed clips, for uploading."""
        if not self.media or self.exporter or self.renderer:
            return
        self.pause()
        m = self.media
        d = tk.Toplevel(self.root, bg=PANEL, padx=22, pady=20)
        d.title("Shrink")
        d.transient(self.root)
        d.resizable(False, False)
        v_what, v_quality, v_speed = (tk.StringVar(value=x) for x in ("all", "best", "slow"))
        v_size, v_mb = tk.StringVar(value="1080"), tk.StringVar(value="400" if m.has_video else "30")
        groups = [("Shrink", v_what, [("Whole video" if m.has_video else "Whole file", "all"),
                                      ("Clips in the list", "clips")]),
                  ("Quality", v_quality, [("Best", "best"), ("Good", "good"), ("Preview only", "preview")]),
                  ("Picture size", v_size, [("Original", "0"), ("1080p", "1080"), ("720p", "720"), ("360p", "360")]),
                  ("Speed", v_speed, [("Better picture", "slow"), ("Faster (Mac video chip)", "fast")])]
        if not m.has_video:
            groups = groups[:2]
        for i, (lab, var, choices) in enumerate(groups):
            self._label(d, lab, anchor="w").grid(row=i, column=0, sticky="w", padx=(0, 16), pady=6)
            Segments(d, var, [(text, value, not ((value == "clips" and not self.clips) or
                                                 (value == "fast" and not IS_MAC)))
                              for text, value in choices], self.f).grid(row=i, column=1, sticky="w")
        self._label(d, "Keep files under (MB)", anchor="w").grid(row=4, column=0, sticky="w", padx=(0, 16), pady=6)
        ttk.Entry(d, textvariable=v_mb, font=self.f, width=8).grid(row=4, column=1, sticky="w")
        info = self._label(d, anchor="nw", justify="left", wraplength=480, height=3)
        info.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(10, 10))

        def settings():
            try:
                mb = float(v_mb.get())
            except ValueError:
                return None
            if not 5 <= mb <= 100000:
                return None
            return Shrink(m, v_quality.get(), int(v_size.get()), v_speed.get() == "fast", mb,
                          ".mp3" if self.can_mp3 else ".m4a")

        def preview(*_):
            sh = settings()
            if not sh:
                info.configure(text="Type a size limit in MB, like 400.", fg=WARN)
                return
            if v_what.get() == "clips":
                longest = max(c.end - c.start for c in self.clips)
                tight = sh.kbps(longest) < sh.total * 0.6
                text = "%d clips, each under %g MB." % (len(self.clips), sh.max_mb)
                if tight:
                    text += " Your longest clip is %s, so its quality will suffer. Shorter clips are better." \
                            % fmt_time(longest, 0)
                info.configure(text=text, fg=WARN if tight else MUTED)
                return
            n = sh.sections()[0]
            text = ("1 file" if n == 1 else "%d files of about %s" % (n, fmt_time(m.duration / n, 0)))
            text += ", each under %g MB." % sh.max_mb
            if n > 1:
                text += " Cuts are placed at pauses in the talking."
            info.configure(text=text, fg=MUTED)

        def quality_changed(*_):
            if v_quality.get() == "preview":
                v_size.set("360")
            elif v_size.get() == "360":
                v_size.set("1080")

        def go(*_):
            sh = settings()
            if not sh:
                return
            whole = v_what.get() == "all"
            d.destroy()
            folder = filedialog.askdirectory(parent=self.root, title="Save the small copies to",
                                             initialdir=os.path.dirname(m.path))
            if folder:
                self.shrink_to(folder, sh, whole)

        for var in (v_what, v_quality, v_size, v_mb):
            var.trace_add("write", preview)
        v_quality.trace_add("write", quality_changed)
        row = tk.Frame(d, bg=PANEL)
        row.grid(row=6, column=0, columnspan=2, sticky="e")
        self._button(row, "Cancel", d.destroy).pack(side="left", padx=(0, 8))
        self._button(row, "Shrink", go, "primary").pack(side="left")
        d.bind("<Return>", go)
        d.bind("<Escape>", lambda e: d.destroy())
        preview()
        d.geometry("+%d+%d" % (self.root.winfo_rootx() + 200, self.root.winfo_rooty() + 140))
        d.grab_set()
        d.focus_set()

    def shrink_to(self, folder, shrink, whole):
        if not whole:
            self.export_to(folder, shrink=shrink)
            return
        # Looking for pauses takes a few seconds, so do it off the main thread.
        m = self.media
        count, slack = shrink.sections()
        found = []

        def search():
            found.append([find_pause(self.ffmpeg, m, m.duration * i / count, slack) for i in range(1, count)])

        def wait():
            if not found:
                self.root.after(100, wait)
                return
            wait_box.destroy()
            if self.media is not m or self.exporter or self.renderer:
                return
            edges = [0.0] + found[0] + [m.duration]
            stem = safe_filename(os.path.splitext(os.path.basename(m.path))[0])
            names = [stem] if count == 1 else ["%s_%0*dof%d" % (stem, len(str(count)), i + 1, count)
                                              for i in range(count)]
            parts = [Clip(n, a, b) for n, a, b in zip(names, edges, edges[1:])]
            self.export_to(folder, parts, shrink, record=stem + "_sections.json")

        wait_box = tk.Toplevel(self.root, bg=PANEL, padx=30, pady=24)
        wait_box.title(APP_NAME)
        wait_box.transient(self.root)
        wait_box.protocol("WM_DELETE_WINDOW", lambda: None)
        self._label(wait_box, "Finding pauses to cut at…", fg=TEXT).pack()
        wait_box.geometry("+%d+%d" % (self.root.winfo_rootx() + 300, self.root.winfo_rooty() + 220))
        wait_box.grab_set()
        threading.Thread(target=search, daemon=True).start()
        wait()

    def deselect(self):
        self.editing = self.cut_on = None
        self.tree.selection_set(())
        self.cut_tree.selection_set(())
        self.v_name.set("")
        self.set_marks(None, None)
        self._refresh_buttons()

    def clip_of(self, iid):
        return next((c for c in self.clips if str(id(c)) == iid), None)

    def on_select(self, e):
        sel = self.tree.selection()
        clip = self.clip_of(sel[0]) if sel else None
        if clip is None or clip is self.editing:
            return
        self.editing = clip
        self.pause(refresh=False)
        self.v_name.set(clip.name)
        self.set_marks(clip.start, clip.end)
        self.seek(clip.start)
        self._refresh_buttons()

    def on_clip_click(self, e):
        clip = self.clip_of(self.tree.identify_row(e.y))
        if clip and self.media:
            self.on_select(e)                # the selection event may still be on its way
            self.canvas.focus_set()
            self.start_play(clip.start, clip.end)

    def _refresh(self):
        """Bring the list, labels and buttons in line with the data."""
        want = [str(id(c)) for c in self.clips]
        for iid in self.tree.get_children():
            if iid not in want:
                self.tree.delete(iid)
        for i, c in enumerate(self.clips):
            vals = (c.name, fmt_time(c.start, 0), fmt_time(c.end - c.start, 0), c.status)
            if self.tree.exists(want[i]):
                self.tree.item(want[i], values=vals)
            else:
                self.tree.insert("", i, iid=want[i], values=vals)
        total = sum(c.end - c.start for c in self.clips)
        self.l_total.configure(text="%d, %s total" % (len(self.clips), fmt_time(total, 0)) if self.clips else "")
        if self.clips:
            self.l_empty.place_forget()
        else:
            self.l_empty.configure(text="Press I where a clip starts and O where it ends,\nthen name it and press Return."
                                   if self.media else "Open a file to start marking clips.")
            self.l_empty.place(relx=0.5, rely=0.55, anchor="center")
        m = self.media
        self.l_dur.configure(text="of " + fmt_time(m.duration, 0) if m else "")
        self.l_file.configure(text=os.path.basename(m.path) if m else "No file open")
        kind = ("%s x %s, %g fps" % (m.width, m.height, m.fps) if m.has_video else
                "%g kHz %s sound" % (m.rate / 1000.0, "mono" if m.mono else "stereo")) if m else ""
        self.l_info.configure(text="%s, %s%s" % (human_size(m.bytes), kind, ", clip list not saved" if self.dirty
                                                 else "") if m else "")
        self.root.title(APP_NAME + (" - " + os.path.basename(m.path) if m else "") + (" (unsaved)" if self.dirty else ""))
        self._refresh_cuts()
        self.draw_timeline()
        self.draw_wave()
        self._refresh_buttons()

    def _refresh_buttons(self):
        m, editing, busy = self.media, self.editing, self.exporter or self.renderer
        self._refresh_cut_buttons()
        self.b_play.set(enabled=bool(m))
        for b in self.skips + [self.b_save, self.b_add]:
            b.enable(m)
        for b in (self.b_split, self.b_shrink):
            b.enable(m and not busy)
        self.b_delete.enable(editing)
        self.b_export.enable(self.exporter or (m and self.clips and not busy))
        self.b_export.set_text("Cancel" if self.exporter else "Export all")
        # A selected clip gets its own set of buttons, so a new clip never overwrites it by accident.
        for b in (self.b_update, self.b_add, self.b_add_new, self.b_done):
            b.pack_forget()
        if editing:
            self.b_add_new.pack(side="right", padx=(8, 0))
            self.b_update.pack(side="left", fill="x", expand=True)
            self.b_done.pack(side="right", padx=(8, 0), before=self.l_length)
        else:
            self.b_add.pack(side="left", fill="x", expand=True)
        self.l_mode.configure(text=editing.name if editing else "New clip")
        if busy:
            self.bar.grid()
        else:
            self.bar.grid_remove()
        if self.export_folder and not busy and self.v_tab.get() == "cut" and self.render_out:
            self.b_reveal.pack(side="right", anchor="n", before=self.l_status)
        elif self.export_folder and not busy and self.v_tab.get() == "clips" and any(k in ("done", "big") for k, _, _ in self.export_results):
            self.b_reveal.pack(side="right", anchor="n", before=self.l_status)
        else:
            self.b_reveal.pack_forget()

    # -- export
    def export_all(self):
        if self.exporter:
            self.exporter.cancel()
            return
        if not (self.media and self.clips) or self.renderer:
            return
        folder = filedialog.askdirectory(parent=self.root, title="Export clips to",
                                         initialdir=os.path.dirname(self.media.path))
        if folder:
            self.export_to(folder)

    def export_to(self, folder, clips=None, shrink=None, record=None):
        m = self.media
        clips = self.clips if clips is None else clips
        mode = self.v_mode.get()
        ext = os.path.splitext(m.path)[1] or (".mp4" if m.has_video else ".m4a")
        if shrink:
            ext, mode = shrink.ext, "exact"
        elif mode == "sound":
            ext = self.sound_ext()
        elif mode == "exact" and not m.has_video:
            ext = self.sound_ext(m.path)
        jobs, skipped = [], 0
        for c in clips:
            end = min(c.end, m.duration)
            if end - c.start < MIN_CLIP:
                c.status = "Skipped"
                skipped += 1
                continue
            c.status = "Waiting"
            jobs.append([c, c.start, end, os.path.join(folder, safe_filename(c.name) + ("_small" if shrink else "") + ext)])
        existing = [j for j in jobs if os.path.exists(j[3])]
        keep_both = False
        if existing:
            ans = messagebox.askyesnocancel(
                APP_NAME, "%d of these files already exist in that folder.\n\nReplace them? "
                          "Choose No to keep both." % len(existing), parent=self.root)
            if ans is None:
                for c in clips:
                    c.status = ""
                self._refresh()
                return False
            keep_both = not ans
        used = set()
        for j in jobs:
            stem, n = os.path.splitext(j[3])[0], 2
            # The source video itself is never replaced, whatever was answered.
            while (j[3].lower() in used or (keep_both and os.path.exists(j[3]))
                   or (os.path.exists(j[3]) and os.path.samefile(j[3], m.path))):
                j[3] = "%s %d%s" % (stem, n, ext)
                n += 1
            used.add(j[3].lower())
        if shrink:
            need = sum(shrink.kbps(j[2] - j[1]) * (j[2] - j[1]) * 125 for j in jobs)
        else:
            need = m.bytes * sum(j[2] - j[1] for j in jobs) / m.duration
        try:
            free = shutil.disk_usage(folder).free
        except OSError:
            free = None
        if free is not None and need * 1.05 > free and not messagebox.askyesno(
                APP_NAME, "These clips need about %s but only %s is free there. Export anyway?"
                          % (human_size(need), human_size(free)), parent=self.root):
            for c in clips:
                c.status = ""
            self._refresh()
            return False
        self.pause()
        self.export_results = []
        self.export_total, self.export_skipped, self.export_folder = len(jobs), skipped, folder
        self.bar["value"] = 0
        self.export_began = time.monotonic()
        self.export_limit = shrink.max_mb if shrink else None
        self.stay_awake()
        self.exporter = Exporter(self.ffmpeg, m, jobs, mode, shrink)
        self.exporter.start()
        # Where each file sits in the original, as a clip list the app can load. Join uses it
        # to put pieces back together exactly.
        stem = safe_filename(os.path.splitext(os.path.basename(m.path))[0])
        try:
            with open(os.path.join(folder, record or stem + "_exported.json"), "w", encoding="utf-8") as f:
                json.dump({"app": APP_NAME, "version": 1, "video": m.path,
                           "clips": [{"name": j[0].name, "in": round(j[1], 4), "out": round(j[2], 4),
                                      "file": os.path.basename(j[3])} for j in jobs]},
                          f, indent=2, ensure_ascii=False)
        except OSError:
            pass
        self._refresh()
        return True

    def stay_awake(self):
        """Keep the Mac awake until the export ends."""
        if IS_MAC:
            try:
                self.awake = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
            except OSError:
                self.awake = None

    def let_sleep(self):
        kill(self.awake)
        if self.awake:
            self.awake.wait()
            self.awake = None

    def poll_export(self):
        if not self.exporter:
            return
        changed = {}
        finished = False
        while True:
            try:
                kind, clip, info = self.exporter.events.get_nowait()
            except queue.Empty:
                break
            if kind == "finished":
                finished = True
                continue
            if kind == "progress":
                clip.status = "%d%%" % (info * 100)
                n = len(self.export_results)
                self.bar["value"] = (n + info) / max(1, self.export_total)
                text = "%s %d of %d: %s  %s" % ("Shrinking" if self.export_limit else "Exporting", n + 1,
                                                self.export_total, clip.name, clip.status)
                share, spent = float(self.bar["value"]), time.monotonic() - self.export_began
                if spent > 20 and share > 0.005:
                    text += ", " + time_left(spent * (1 - share) / share)
                self.status(text)
            else:
                limit = self.export_limit or clip.max_mb
                if kind == "done" and limit and os.path.getsize(info) > limit * 1e6:
                    kind = "big"
                clip.status = {"big": "Too big", "done": "Done", "failed": "Failed", "cancelled": "Stopped"}[kind]
                self.export_results.append((kind, clip, info))
                self.bar["value"] = len(self.export_results) / max(1, self.export_total)
            changed[id(clip)] = clip
        for clip in changed.values():
            if self.tree.exists(str(id(clip))):
                self.tree.set(str(id(clip)), "status", clip.status)
        if finished:
            self.finish_export()

    def finish_export(self):
        stopped = self.exporter.cancelled.is_set()
        self.let_sleep()
        self.exporter = None
        big = sum(k == "big" for k, _, _ in self.export_results)
        done = big + sum(k == "done" for k, _, _ in self.export_results)
        failed = [(c, i) for k, c, i in self.export_results if k == "failed"]
        for c in self.clips:
            if c.status == "Waiting":
                c.status = ""
        text = "%s%d of %d clips exported to %s" % ("Stopped. " if stopped else "", done, self.export_total,
                                                    os.path.basename(self.export_folder) or self.export_folder)
        if self.export_skipped:
            text += ". %d skipped: past the end of the file" % self.export_skipped
        if big:
            text += ". %d over the size limit: %s" % (big, "set a lower limit and shrink again" if self.export_limit
                                                      else "split again with a shorter length")
        self.status(text, warn=bool(failed or stopped or big or self.export_skipped))
        self._refresh()
        if failed:
            messagebox.showerror(APP_NAME, "%d clip(s) couldn't be exported.\n\n%s:\n%s"
                                 % (len(failed), failed[0][0].name, failed[0][1]), parent=self.root)


# ---------------------------------------------------------------- pictures
# The TAG logo and Dock icon, stored here so the app stays a single file.

LOGO_PNG = (
    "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"
    "XZ8aOHcU3wAAAABJRU5ErkJggg=="
)

ICON_PNG = (
    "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"
)


def main():
    if IS_MAC and tk.TkVersion < 8.6:
        print("Warning: this Python uses Apple's outdated Tk %s, which can show a blank window.\n"
              "If that happens, install Python from https://www.python.org/downloads/macos/" % tk.TkVersion)
    root = tk.Tk()
    root.title(APP_NAME)
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        root.withdraw()
        print("\nffmpeg is missing. Install it with this line, then run the app again:\n\n  %s\n" % INSTALL_LINE)
        messagebox.showerror(APP_NAME, "ffmpeg is missing.\n\nThe Terminal window shows the one line to paste "
                                       "to install it.")
        return
    w, h = min(1360, root.winfo_screenwidth() - 40), min(840, root.winfo_screenheight() - 110)
    root.geometry("%dx%d+20+40" % (w, h))
    root.minsize(1120, 680)
    app = App(root, ffmpeg)
    if len(sys.argv) > 1 and os.path.isfile(sys.argv[1]):
        arg = os.path.abspath(sys.argv[1])
        root.after(200, lambda: app.load_project_file(arg) if arg.lower().endswith(".json")
                   else (app.load_media(arg) and app._refresh()))
    root.mainloop()


if __name__ == "__main__":
    main()
