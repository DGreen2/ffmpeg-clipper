#!/usr/bin/env python3
"""
companion_clipper.py - receive clip commands from Bitfocus Companion and cut
segments out of an OBS recording that is still being written, using
`ffmpeg -c copy` (no re-encode, so it's near-instant).

Companion setup (Generic HTTP module, "GET" or "POST" action):

    GET  http://<this-host>:8765/clip?start=00:01:10&end=00:01:40&name=goal
    POST http://<this-host>:8765/clip
         body: {"start": "00:01:10", "end": "00:01:40", "name": "goal"}

Timecode formats accepted for start/end:
    HH:MM:SS            01:02:03
    HH:MM:SS.mmm        01:02:03.500
    HH:MM:SS:FF         01:02:03:12   (SMPTE frames, uses --fps)
    plain seconds       3723.5

Two timecode modes (?mode=... or --mode):
    recording  start/end are offsets from the start of the recording (default)
    clock      start/end are wall-clock time of day, e.g. Companion's
               $(internal:time_hms) variable captured on "mark in"/"mark out"

OBS notes:
  * Record to MKV (Settings > Output > Recording Format). A plain MP4 can't be
    read until OBS finalizes it; MKV (or Fragmented MP4 in OBS 30+) can.
  * Stream copy can only cut on keyframes, so clips may start up to one GOP
    early. Set a short keyframe interval in OBS (e.g. 1s) for tighter cuts.
"""

import argparse
import json
import os
import re
import subprocess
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

args = None  # populated in main()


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
    """Newest video file in the OBS recording folder."""
    files = [p for p in rec_dir.iterdir()
             if p.is_file() and p.suffix.lower() in RECORDING_EXTS]
    if not files:
        raise FileNotFoundError(f"no recordings in {rec_dir}")
    return max(files, key=lambda p: p.stat().st_mtime)


def recording_started_at(path: Path) -> datetime:
    """Wall-clock time the recording began.

    Uses the file's birth time (macOS/Windows); falls back to ctime on Linux.
    OBS creates the file right as recording starts, so this is accurate to
    within a fraction of a second.
    """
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

def make_clip(start_tc: str, end_tc: str, name: str, mode: str) -> dict:
    src = current_recording(args.recordings)
    started = recording_started_at(src)

    if mode == "clock":
        start = clock_to_offset(start_tc, started, args.fps)
        end = clock_to_offset(end_tc, started, args.fps)
    else:
        start = parse_timecode(start_tc, args.fps)
        end = parse_timecode(end_tc, args.fps)

    if end <= start:
        raise ValueError("end must be after start")

    # If the end point hasn't been recorded yet, wait for it.
    ready_at = started + timedelta(seconds=end + FLUSH_MARGIN)
    wait = (ready_at - datetime.now()).total_seconds()
    if wait > 0:
        print(f"[clip] waiting {wait:.1f}s for OBS to record past {fmt_seconds(end)}")
        time.sleep(wait)

    safe_name = re.sub(r"[^\w\-]+", "_", name or "clip").strip("_") or "clip"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = args.output / f"{safe_name}_{stamp}{src.suffix}"

    cmd = [
        args.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-ss", fmt_seconds(start),        # input seek: fast, snaps to keyframe
        "-i", str(src),
        "-t", fmt_seconds(end - start),
        "-map", "0",                      # keep every track (multi-track audio)
        "-c", "copy",
        "-avoid_negative_ts", "make_zero",
        str(out),
    ]
    print("[clip] " + " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"ffmpeg exited {proc.returncode}")

    print(f"[clip] wrote {out}")
    return {"source": str(src), "output": str(out),
            "start": fmt_seconds(start), "end": fmt_seconds(end)}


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
        start, end = params.get("start"), params.get("end")
        if not start or not end:
            return self._reply(400, {"error": "start and end are required"})
        name = params.get("name", "clip")
        mode = params.get("mode", args.mode)
        if mode not in ("recording", "clock"):
            return self._reply(400, {"error": "mode must be recording or clock"})

        # Validate now so Companion gets an immediate error for typos.
        try:
            parse_timecode(start, args.fps)
            parse_timecode(end, args.fps)
        except ValueError as e:
            return self._reply(400, {"error": str(e)})

        # Cut in the background: Companion's HTTP action times out quickly,
        # and we may have to wait for OBS to reach the end point.
        def job():
            try:
                make_clip(start, end, name, mode)
            except Exception as e:
                print(f"[clip] FAILED: {e}")

        threading.Thread(target=job, daemon=True).start()
        self._reply(202, {"status": "queued", "start": start, "end": end,
                          "name": name, "mode": mode})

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
        print(f"[http] {self.address_string()} {fmt % a}")


def main():
    global args
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--recordings", type=Path, default=Path.home() / "Movies",
                   help="OBS recording folder (default: ~/Movies)")
    p.add_argument("--output", type=Path, default=None,
                   help="where clips go (default: <recordings>/clips)")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--fps", type=float, default=30.0,
                   help="frame rate for HH:MM:SS:FF timecodes")
    p.add_argument("--mode", choices=["recording", "clock"], default="recording",
                   help="default timecode meaning if the request doesn't say")
    p.add_argument("--ffmpeg", default="ffmpeg")
    args = p.parse_args()

    args.output = args.output or args.recordings / "clips"
    args.output.mkdir(parents=True, exist_ok=True)

    print(f"Watching {args.recordings}, clips -> {args.output}")
    print(f"Listening on http://{args.host}:{args.port}/clip")
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
