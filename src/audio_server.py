#!/usr/bin/env python3
# Threaded HTTP server: streams a PulseAudio/PipeWire monitor (system audio)
# as live MP3, spawning a fresh ffmpeg per connection. A fresh encoder per
# request is what survives the Chromecast's probe-then-play pattern.
import argparse
from stream_session import add_stream_options, serve_stream

ap = argparse.ArgumentParser(description="System audio -> live MP3 HTTP stream")
ap.add_argument("source", help="pulse monitor source")
ap.add_argument("port", type=int)
ap.add_argument("--ab", type=int, default=192, help="audio bitrate in kbps (default 192)")
add_stream_options(ap)
args = ap.parse_args()

capture = [
    "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "pulse",
    "-i", args.source, "-c:a", "libmp3lame", "-b:a", f"{args.ab}k", "-f", "mp3", "-",
]
serve_stream(args, "audio", [capture])
