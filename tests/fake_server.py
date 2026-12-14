#!/usr/bin/env python3
"""A stream server like audio_server.py, but capturing a fake byte source.
FAKE_SERVER_MODE: "ok" (default), "fail" (capture dies at once),
"stubborn" (ignores SIGTERM and leaves a child running). --web serves a page."""
import argparse, os, signal, subprocess, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from stream_session import add_stream_options, serve_stream

ap = argparse.ArgumentParser()
ap.add_argument("source")
ap.add_argument("port", type=int)
ap.add_argument("--web", action="store_true")
add_stream_options(ap)
args, _ = ap.parse_known_args()
mode = os.environ.get("FAKE_SERVER_MODE", "ok")
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen(["sleep", "60"])
    print(child.pid, file=sys.stderr, flush=True)
    sys.stdout.write("1\n"); sys.stdout.flush()
    signal.pause()
if mode == "fail":
    capture = [sys.executable, "-c", "import sys; sys.stderr.write('no such monitor: XYZ\\n'); sys.exit(3)"]
else:
    capture = [sys.executable, "-c",
               "import sys, time\nwhile True:\n    sys.stdout.buffer.write(b'x' * 4096); sys.stdout.flush(); time.sleep(0.01)"]
serve_stream(args, "audio", [capture], b"<html>player</html>" if args.web else None)
