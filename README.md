# ffmpeg Match Clipper

Cuts match videos out of an OBS recording (even one still being written) when triggered by
[Bitfocus Companion](https://bitfocus.io/companion). It uses `ffmpeg -c copy` (no re-encode), so a clip takes about a
second. Based on Matt's `companion_clipper.py` (kept in `info from Matt/`), adapted for the FRC YouTube Uploader.

- Clips are MP4 (h264 + first audio track), named `<name>.mp4` (e.g. `Qualification 12.mp4`) so the uploader can match
  them by name.
- Clips are written to a temporary `.part` file and renamed when complete, so the uploader never sees a half-written
  video.
- Optional extra segments are joined to the match: a preview lead-in and a post-scores tail.
- Can also cut clips from finished recordings (missed matches, ceremonies).

## Requirements

- Windows, Python 3, and [ffmpeg](https://ffmpeg.org/) on your PATH (or pass `--ffmpeg <path>`).
- OBS recording to **MKV** (a plain MP4 can't be read until OBS finalizes it), with the keyframe interval set to 1s
  (stream copy can only cut on keyframes, so clips may start up to one keyframe early).

## Usage

Double-click `Start Clipper.bat` (runs `python match_clipper.py --mode clock`). It listens on port 8766.

Default folders (override with `--recordings` / `--output`):

| | Default |
|---|---|
| Raw OBS recordings | `%USERPROFILE%\OBS` |
| Finished clips | `%USERPROFILE%\OBS\FRC Match Recordings` |

Keep the raw recording **out of** the uploader's watched folder.

### From Companion (Generic HTTP module, GET)

```
http://<this-pc>:8766/clip?start=14:35:20&end=14:38:10&name=Qualification 12
```

Add `start2`/`end2` for a post-scores segment and `preview_start`/`preview_end` for a preview lead-in; all segments are
joined into one clip:

```
http://<this-pc>:8766/clip?preview_start=14:33:00&preview_end=14:33:05&start=14:35:20&end=14:38:10&start2=14:41:55&end2=14:42:10&name=Qualification 12
```

### From a finished recording

Over HTTP, add `file=<recording name>` (times are then offsets within that video):

```
http://<this-pc>:8766/clip?file=2026-10-29 23-14-30.mkv&start=01:12:30&end=01:15:15&name=Awards Ceremony
```

Or from a command prompt (cuts one clip and exits):

```
python match_clipper.py --file "2026-10-29 23-14-30.mkv" --start 01:12:30 --end 01:15:15 --name "Awards Ceremony"
```

### Timecodes

| Format | Example |
|---|---|
| `HH:MM:SS` | `01:02:03` |
| `HH:MM:SS.mmm` | `01:02:03.500` |
| `HH:MM:SS:FF` (SMPTE frames, uses `--fps`) | `01:02:03:12` |
| Plain seconds | `3723.5` |

Modes (`?mode=...` or `--mode`): `recording` = offsets from the start of the recording; `clock` = 24-hour time of day
(e.g. Companion's `$(internal:time_hms)`), which requires the PC running the script to share a clock with Companion.

Run `python match_clipper.py --help` for all options.
