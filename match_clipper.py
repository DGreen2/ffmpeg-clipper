#!/usr/bin/env python3
"""
match_clipper.py - receive clip commands from Bitfocus Companion and cut match
videos out of an OBS recording that is still being written, using
`ffmpeg -c copy` (no re-encode, so a clip takes about a second).

Based on Matt's companion_clipper.py, adapted for the FRC YouTube Uploader:
  * clips are MP4 (h264 + first audio track), named exactly "<name>.mp4"
    (e.g. "Qualification 12.mp4") so the uploader can match them by name
  * clips are written to a temporary ".part" file and renamed when complete,
    so the uploader never sees a half-written video
  * optional extra segments are joined to the match: a preview lead-in
    (preview_start/preview_end) and a post-scores tail (start2/end2), which
    skips the score-review delay between match end and "post scores"
  * default port is 8766 (the uploader dashboard already uses 8765)

Default folders (override with --recordings / --output):
    raw OBS recordings   %USERPROFILE%\\OBS
    finished clips       %USERPROFILE%\\OBS\\FRC Match Recordings

Companion (Generic HTTP module, GET action):

    One segment:
      http://<this-pc>:8766/clip?start=14:35:20&end=14:38:10&name=Qualification 12
    Two segments joined (match, then post-scores graphic):
      http://<this-pc>:8766/clip?start=14:35:20&end=14:38:10&start2=14:41:55&end2=14:42:10&name=Qualification 12
    Three segments joined (match preview, match, post scores):
      http://<this-pc>:8766/clip?preview_start=14:33:00&preview_end=14:33:05&start=14:35:20&end=14:38:10&start2=14:41:55&end2=14:42:10&name=Qualification 12

Finished recordings (missed matches, ceremonies, ...):

    Over HTTP - add file=<name of a recording in the recordings folder>.
    Times default to offsets within that video (mode=recording):
      http://<this-pc>:8766/clip?file=2026-10-29 23-14-30.mkv&start=01:12:30&end=01:15:15&name=Awards Ceremony
    Or from a command prompt, with no server running (cuts one clip, then exits):
      python match_clipper.py --file "2026-10-29 23-14-30.mkv" --start 01:12:30 --end 01:15:15 --name "Awards Ceremony"
    All the optional segments work too (start2/end2, preview_start/preview_end;
    --start2 --end2 --preview-start --preview-end on the command line).
    mode=clock also works on a finished file when its name is the OBS default
    ("YYYY-MM-DD HH-MM-SS"), even after the file was copied or moved.

Timecode formats for start/end:
    HH:MM:SS            01:02:03
    HH:MM:SS.mmm        01:02:03.500
    HH:MM:SS:FF         01:02:03:12   (SMPTE frames, uses --fps)
    plain seconds       3723.5

Timecode modes (?mode=... or --mode):
    recording  offsets from the start of the recording
    clock      24-hour time of day, e.g. Companion's $(internal:time_hms)
               (the PC running this script must share a clock with Companion)

OBS notes:
  * Record to MKV (Settings > Output > Recording Format). A plain MP4 can't be
    read until OBS finalizes it.
  * Stream copy can only cut on keyframes, so clips may start up to one
    keyframe interval early. Set the OBS keyframe interval to 1s.
  * Keep the raw recording OUT of the uploader's watched folder.
"""

import argparse
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

RECORDING_EXTS = {".mkv", ".mp4", ".mov", ".flv", ".ts"}

# Seconds to wait past the end point before cutting, so OBS has flushed
# the frames we need to disk.
FLUSH_MARGIN = 3.0

DEFAULT_RECORDINGS = r"%USERPROFILE%\OBS"
DEFAULT_OUTPUT = r"%USERPROFILE%\OBS\FRC Match Recordings"

args = None  # populated in main()


def log(tag: str, msg: str, blank_after: bool = False) -> None:
    """Console line: 'HH:MM:SS [tag] message'. blank_after adds an empty line to separate groups."""
    # One print call so lines from concurrent clips don't interleave.
    print(f"{datetime.now():%H:%M:%S} [{tag}] {msg}" + ("\n" if blank_after else ""), flush=True)


def expand(p: str) -> Path:
    return Path(os.path.expandvars(p)).expanduser()


# --- timecode parsing -------------------------------------------------------

TC_RE = re.compile(r"^(\d+):(\d{1,2}):(\d{1,2})(?:([.:])(\d+))?$")


def parse_timecode(tc: str, fps: float) -> float:
    """Return a timecode as seconds."""
    tc = tc.strip()
    if re.fullmatch(r"\d+(\.\d+)?", tc):
        return float(tc)
    m = TC_RE.match(tc)
    if not m:
        raise ValueError(f"bad timecode: {tc!r}")
    h, mi, s, sep, frac = m.groups()
    secs = int(h) * 3600 + int(mi) * 60 + int(s)
    if frac:
        secs += int(frac) / fps if sep == ":" else float("0." + frac)
    return secs


def fmt_seconds(secs: float) -> str:
    """Seconds -> HH:MM:SS.mmm for ffmpeg."""
    ms = round(secs * 1000)
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


# --- locating the live recording ---------------------------------------------

def current_recording(rec_dir: Path) -> Path:
    """Newest video file directly in the OBS recording folder."""
    files = [p for p in rec_dir.iterdir()
             if p.is_file() and p.suffix.lower() in RECORDING_EXTS]
    if not files:
        raise FileNotFoundError(f"no recordings in {rec_dir}")
    return max(files, key=lambda p: p.stat().st_mtime)


def find_recording(name: str) -> Path:
    """A named recording inside the recordings folder (never an arbitrary path)."""
    if Path(name).name != name:
        raise ValueError("file must be just a file name inside the recordings folder, not a path")
    path = args.recordings / name
    if not path.is_file() or path.suffix.lower() not in RECORDING_EXTS:
        raise FileNotFoundError(f"no recording named {name!r} in {args.recordings}")
    return path


# OBS default file name: "2026-10-29 23-14-30.mkv" (start of recording)
OBS_NAME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[ _](\d{2})-(\d{2})-(\d{2})")


def recording_started_at(path: Path) -> datetime:
    """Wall-clock time the recording began.

    Read from the OBS file name when it has one (still right after the file is
    copied or moved); otherwise the file creation time.
    """
    m = OBS_NAME_RE.match(path.stem)
    if m:
        try:
            return datetime(*map(int, m.groups()))
        except ValueError:
            pass
    st = path.stat()
    ts = getattr(st, "st_birthtime", None) or st.st_ctime
    return datetime.fromtimestamp(ts)


def clock_to_offset(tc: str, started: datetime, fps: float) -> float:
    """Convert a time-of-day timecode into an offset into the recording."""
    secs = parse_timecode(tc, fps)
    tod = datetime.combine(started.date(), datetime.min.time()) + timedelta(seconds=secs)
    # Recording crossed midnight and the mark is after it.
    if tod < started - timedelta(hours=12):
        tod += timedelta(days=1)
    offset = (tod - started).total_seconds()
    if offset < 0:
        raise ValueError(f"{tc} is before the recording started ({started:%H:%M:%S})")
    return offset


# --- clipping -----------------------------------------------------------------

def safe_filename(name: str) -> str:
    """Keep spaces (the uploader matches 'Qualification 12'); drop characters Windows forbids."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name or "clip"


def run_ffmpeg(cmd: list) -> None:
    log("clip", " ".join(f'"{c}"' if " " in c else c for c in cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"ffmpeg exited {proc.returncode}")


def cut(src: Path, start: float, end: float, dest: Path) -> None:
    run_ffmpeg([
        args.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-ss", fmt_seconds(start),        # input seek: fast, snaps to keyframe
        "-i", str(src),
        "-t", fmt_seconds(end - start),
        "-map", "0:v:0", "-map", "0:a:0?",  # one video + first audio track (optional)
        "-c", "copy",
        "-avoid_negative_ts", "make_zero",
        "-movflags", "+faststart",
        "-f", "mp4",
        str(dest),
    ])


def join(parts: list, dest: Path, workdir: Path) -> None:
    listfile = workdir / "list.txt"
    listfile.write_text(
        "".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
    run_ffmpeg([
        args.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "concat", "-safe", "0", "-i", str(listfile),
        "-c", "copy",
        "-movflags", "+faststart",
        "-f", "mp4",
        str(dest),
    ])


def pairs_from_params(params: dict) -> list:
    """[(start, end), ...] in final video order: preview (optional), match, post scores (optional)."""
    start, end = params.get("start"), params.get("end")
    if not start or not end:
        raise ValueError("start and end are required")
    pairs = [(start, end)]
    start2, end2 = params.get("start2"), params.get("end2")
    if start2 or end2:
        if not (start2 and end2):
            raise ValueError("start2 and end2 must be given together")
        pairs.append((start2, end2))
    pre_start, pre_end = params.get("preview_start"), params.get("preview_end")
    if pre_start or pre_end:
        if not (pre_start and pre_end):
            raise ValueError("preview_start and preview_end must be given together")
        pairs.insert(0, (pre_start, pre_end))
    for s, e in pairs:  # catch typos before queueing
        parse_timecode(s, args.fps)
        parse_timecode(e, args.fps)
    return pairs


def make_clip(pairs: list, name: str, mode: str, file: str = None) -> dict:
    """pairs: [(start_tc, end_tc), ...] - one to three segments, in order.

    file: a finished recording to cut from; default is the newest (live) one.
    """
    src = find_recording(file) if file else current_recording(args.recordings)
    started = recording_started_at(src)

    segs = []
    for s_tc, e_tc in pairs:
        if mode == "clock":
            s, e = clock_to_offset(s_tc, started, args.fps), clock_to_offset(e_tc, started, args.fps)
        else:
            s, e = parse_timecode(s_tc, args.fps), parse_timecode(e_tc, args.fps)
        if e <= s:
            raise ValueError("end must be after start")
        if segs and s < segs[-1][0]:
            raise ValueError("segments are out of order (they must be preview, match, post scores)")
        if segs and s <= segs[-1][1]:
            # Segments touch or overlap (scores posted right after the match):
            # one continuous clip, no join needed.
            segs[-1] = (segs[-1][0], max(e, segs[-1][1]))
        else:
            segs.append((s, e))

    # If the last end point hasn't been recorded yet, wait for it
    # (live recording only; an explicitly named file is already finished).
    ready_at = started + timedelta(seconds=segs[-1][1] + FLUSH_MARGIN)
    wait = 0 if file else (ready_at - datetime.now()).total_seconds()
    if wait > 0:
        log("clip", f"{name}: waiting {wait:.1f}s for OBS to record past {fmt_seconds(segs[-1][1])}")
        time.sleep(wait)

    out = args.output / f"{safe_filename(name)}.mp4"
    part = out.with_name(out.name + ".part")  # not a video extension, so the uploader ignores it

    try:
        if len(segs) == 1:
            cut(src, *segs[0], part)
        else:
            with tempfile.TemporaryDirectory(prefix="match_clipper_") as tmp:
                tmp = Path(tmp)
                parts = []
                for i, (s, e) in enumerate(segs):
                    p = tmp / f"part{i}.mp4"
                    cut(src, s, e, p)
                    parts.append(p)
                join(parts, part, tmp)
        os.replace(part, out)  # appears to the uploader fully written
    finally:
        if part.exists():
            part.unlink()

    log("clip", f"wrote {out}", blank_after=True)
    return {"source": str(src), "output": str(out),
            "segments": [(fmt_seconds(s), fmt_seconds(e)) for s, e in segs]}


# --- HTTP server for Companion -------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def _reply(self, code: int, body: dict):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, params: dict):
        if urlparse(self.path).path != "/clip":
            return self._reply(404, {"error": "use /clip"})
        file = params.get("file")
        # A named (finished) file defaults to offsets within the video; the live one to --mode.
        mode = params.get("mode") or ("recording" if file else args.mode)
        if mode not in ("recording", "clock"):
            return self._reply(400, {"error": "mode must be recording or clock"})
        name = params.get("name", "clip")

        # Validate now so Companion gets an immediate error for typos.
        try:
            pairs = pairs_from_params(params)
            if file:
                find_recording(file)
        except (ValueError, FileNotFoundError) as e:
            return self._reply(400, {"error": str(e)})

        # Cut in the background: Companion's HTTP action times out quickly,
        # and we may have to wait for OBS to reach the end point.
        def job():
            try:
                make_clip(pairs, name, mode, file)
            except Exception as e:
                log("clip", f"FAILED ({name}): {e}", blank_after=True)

        threading.Thread(target=job, daemon=True).start()
        self._reply(202, {"status": "queued", "segments": pairs,
                          "name": name, "mode": mode, "file": file})

    def do_GET(self):
        qs = parse_qs(urlparse(self.path).query)
        self._handle({k: v[0] for k, v in qs.items()})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        try:
            params = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            # Companion can also send form-encoded bodies.
            params = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
        self._handle(params)

    def log_message(self, fmt, *a):
        log("http", f"{self.address_string()} {fmt % a}")


def main():
    global args
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--recordings", type=expand, default=expand(DEFAULT_RECORDINGS),
                   help=f"raw OBS recording folder (default: {DEFAULT_RECORDINGS})")
    p.add_argument("--output", type=expand, default=expand(DEFAULT_OUTPUT),
                   help=f"where clips go - the uploader's watched folder (default: {DEFAULT_OUTPUT})")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8766)
    p.add_argument("--fps", type=float, default=30.0,
                   help="frame rate for HH:MM:SS:FF timecodes")
    p.add_argument("--mode", choices=["recording", "clock"], default=None,
                   help="timecode meaning: server default is clock; with --file/file= it is recording")
    p.add_argument("--ffmpeg", default="ffmpeg")

    one = p.add_argument_group("one-shot mode (cut one clip from a finished recording, then exit)")
    one.add_argument("--file", help="recording file name inside --recordings")
    one.add_argument("--start", help="start timecode (giving --start selects one-shot mode)")
    one.add_argument("--end")
    one.add_argument("--start2", help="optional post-scores segment")
    one.add_argument("--end2")
    one.add_argument("--preview-start", dest="preview_start", help="optional preview segment")
    one.add_argument("--preview-end", dest="preview_end")
    one.add_argument("--name", default="clip", help="clip name -> '<name>.mp4'")
    args = p.parse_args()

    if args.output.resolve() == args.recordings.resolve():
        p.error("--output must not be the raw recordings folder")
    args.output.mkdir(parents=True, exist_ok=True)

    if args.start or args.file:
        # One-shot: a finished file, offsets by default, no server.
        if not args.file:
            p.error("--file is required in one-shot mode")
        mode = args.mode or "recording"
        try:
            pairs = pairs_from_params(vars(args))
            make_clip(pairs, args.name, mode, args.file)
        except (ValueError, FileNotFoundError, RuntimeError) as e:
            log("clip", f"FAILED ({args.name}): {e}")
            raise SystemExit(1)
        return

    args.mode = args.mode or "clock"

    log("start", f"Watching   {args.recordings}")
    log("start", f"Clips ->   {args.output}")
    log("start", f"Mode: {args.mode}   Listening on http://{args.host}:{args.port}/clip", blank_after=True)
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
