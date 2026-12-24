# Clip Cutter

A free Mac app for cutting clips out of very large video and audio files, or taking sections out and saving what's left as one file. It opens 10 GB+ files without loading them into memory, and your original is never changed.

![Clip Cutter](screenshot.png)

## What it does

- **Cut parts out**: mark the sections you don't want, and the rest is joined into one new file
- **Open audio files** as well as video, and see the sound as a waveform
- **Mark clips** with the keyboard: `I` for in, `O` for out, then a name and Return
- **Export them all at once**, lossless and fast, re-encoded for exact files, or just the sound
- **Split evenly** by length or by file size
- **Shrink** a long video or recording into small copies for uploading, cut at pauses in the talking
- **Join clips** back into one video, then check every join for skipped or repeated frames and sound drift
- **Save your clip list** and pick up later

## Install

You need macOS 10.15 or newer on an Intel Mac, or macOS 12 or newer on Apple Silicon.

1. Install Python from [python.org](https://www.python.org/downloads/macos/). Use this even if you already have Apple's version, which can show a blank window.
2. Open Terminal, paste this line and press Return:

   ```
   python3 -m pip install sounddevice "imageio-ffmpeg==0.4.9; platform_machine=='x86_64'" "imageio-ffmpeg==0.6.0; platform_machine=='arm64'"
   ```

3. Download `app.py` from this page to your Downloads folder.

## Run

```
python3 ~/Downloads/app.py
```

If `python3` opens an older Python, use the version you installed, for example `python3.15`, in both commands.

ffmpeg comes with the install line. If you already have ffmpeg, the app uses yours.

## Cutting parts out

1. Open a file and choose **Cut parts out** at the top right.
2. Press `I` where the section starts and `O` where it ends, then press `X`. In an audio file you can also drag across the waveform to select a section.
3. Repeat for every section you don't want. They show as striped on the timeline, and **Final length** shows how long the result will be.
4. Press the space bar to play it. Playback skips the cuts, so you hear each join the way it will be saved.
5. Click **Save final file…**.

- With only `O` set, `X` cuts everything before it. With only `I` set, it cuts everything after it.
- Click a cut in the list to hear its join. Drag its two balls on the timeline to change it, or click **Put back**.
- **Undo** (Cmd + Z) takes back the last change.
- A video can be saved as a video or as sound only (MP3, M4A or WAV).
- Cuts are made on whole frames, and the sound is cut to the same length, so picture and sound stay together however many cuts there are. Each join has a very short fade so it doesn't click.

## Keyboard shortcuts

| Key | Action |
|---|---|
| Space | Play or pause |
| ← → | Move 1 second |
| Shift + ← → | Move 10 seconds |
| , . | Move one frame (0.02 seconds in audio) |
| I / O | Set in / out |
| X | Cut out the marked section (in Cut parts out) |
| − = | Zoom the waveform out or in (audio) |
| Cmd + Z | Undo the last cut |
| Return | Add the clip, or save changes to the selected one |
| Delete | Delete the selected clip, or put back the selected cut |
| Esc | Deselect the clip |
| Cmd + J | Join clips |

## Lossless or exact?

**Lossless** copies the video without touching the quality. A lossless cut has to begin at a keyframe, so the file can hold a few seconds from before your clip. Most players skip them, but some editing programs may show them.

**Exact** re-encodes each clip, so nothing from before your in point is in the file. Use it when you share a clip and the moments before it are private.

**Sound only** saves just the sound of each clip from a video, as an MP3.

For audio files, **Exact** is the usual choice: it starts and ends each clip exactly where you set it. **Lossless** can be off by up to 0.1 seconds. WAV, AIFF and FLAC files are always both lossless and exact.

## Joining clips

Click **Join clips…**, add your clips and click **Join**.

- **Pieces of one video** (from Split evenly, Export all or Shrink) are recognized from the small `.json` file saved next to them. They're put back in order and trimmed to their exact in and out points, so the joins are frame-exact.
- **Separate clips** are joined end to end. Different picture sizes get black bars. Join videos and audio files separately.
- **Check every join** compares each join with the original video: it reports any skipped or repeated frame and any sound that jumps or drifts. Without the original, it checks inside the joined file.

Joining re-encodes once. A plain lossless join would repeat or skip frames and let the sound drift at each join.

## Good to know

- Opens .mp4, .mov, .m4v and .mkv video, and .mp3, .m4a, .wav, .aac, .aiff, .flac, .caf, .ogg and .opus audio.
- Saved clip lists (`.json`) keep your cuts too, and include the folder path of your video.

The TAG name and logo belong to TAG.
