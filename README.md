# Clip Cutter

A free Mac app for cutting clips out of very large videos. It opens 10 GB+ files without loading them into memory, and your original is never changed.

![Clip Cutter](screenshot.png)

## What it does

- **Mark clips** with the keyboard: `I` for in, `O` for out, then a name and Return
- **Export them all at once**, lossless and fast, or re-encoded for exact files
- **Split evenly** by length or by file size
- **Shrink** a long video into small copies for uploading, cut at pauses in the talking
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

## Keyboard shortcuts

| Key | Action |
|---|---|
| Space | Play or pause |
| ← → | Move 1 second |
| Shift + ← → | Move 10 seconds |
| , . | Move one frame |
| I / O | Set in / out |
| Return | Add the clip, or save changes to the selected one |
| Delete | Delete the selected clip |
| Esc | Deselect the clip |
| Cmd + J | Join clips |

## Lossless or exact?

**Lossless** copies the video without touching the quality. A lossless cut has to begin at a keyframe, so the file can hold a few seconds from before your clip. Most players skip them, but some editing programs may show them.

**Exact** re-encodes each clip, so nothing from before your in point is in the file. Use it when you share a clip and the moments before it are private.

## Joining clips

Click **Join clips…**, add your clips and click **Join**.

- **Pieces of one video** (from Split evenly, Export all or Shrink) are recognized from the small `.json` file saved next to them. They're put back in order and trimmed to their exact in and out points, so the joins are frame-exact.
- **Separate clips** are joined end to end. Different picture sizes get black bars.
- **Check every join** compares each join with the original video: it reports any skipped or repeated frame and any sound that jumps or drifts. Without the original, it checks inside the joined file.

Joining re-encodes once. A plain lossless join would repeat or skip frames and let the sound drift at each join.

## Good to know

- Opens .mp4, .mov, .m4v and .mkv files.
- Saved clip lists (`.json`) include the folder path of your video.

The TAG name and logo belong to TAG.
