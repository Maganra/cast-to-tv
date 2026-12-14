#!/usr/bin/env python3
# Threaded HTTP server: streams a monitor + audio as live fragmented MP4
# (H.264/AAC) for a Chromecast. Per GET it runs, low-latency tuned:
#   gpu-screen-recorder (NVENC -> matroska) | ffmpeg (remux -> fMP4)
# Fragmented MP4 + a fresh pipeline per connection is what the Chromecast's
# probe-then-play pattern needs. HEAD is answered without spawning capture.
#
# Defaults are the measured lowest-stable-latency config (~2s on a stock
# Chromecast receiver): CBR + constant frame rate + 1s keyframes + 0.5s
# fragments. Bursty QP/VFR streams make the receiver hold extra buffer
# (2-5s wandering latency); more aggressive fragmentation also makes it
# WORSE, not better.
import argparse
from pathlib import Path
from stream_session import (CODEC_BITRATE, CODEC_CHOICES, DEFAULT_CODEC, add_stream_options,
                            resolve_codec, serve_stream)

ap = argparse.ArgumentParser(description="Screen+audio -> live fMP4 HTTP stream")
ap.add_argument("monitor")
ap.add_argument("port", type=int)
ap.add_argument("audio", nargs="?", default="default_output")
ap.add_argument("fps", nargs="?", default="30")
ap.add_argument("bitrate", nargs="?", default=None,
                help="video bitrate in kbps (CBR mode)")
ap.add_argument("--bitrate", dest="bitrate_flag", default=None)
ap.add_argument("--bm", default="cbr", choices=["cbr", "qp", "vbr"],
                help="bitrate mode (default cbr; steadiest stream = lowest latency)")
ap.add_argument("--quality", default="very_high",
                choices=["medium", "high", "very_high", "ultra"],
                help="quality preset used when --bm is qp/vbr")
ap.add_argument("--keyint", default="1", help="keyframe interval seconds")
ap.add_argument("--fm", default="cfr", choices=["cfr", "vfr", "content"],
                help="frame rate mode (default cfr)")
ap.add_argument("--frag-ms", type=float, default=500, help="MP4 fragment duration ms")
ap.add_argument("--tune", default="performance", choices=["performance", "quality"])
ap.add_argument("--cr", default="limited", choices=["limited", "full"],
                help="colour range (limited = 16-235, full = 0-255)")
ap.add_argument("--codec", default=DEFAULT_CODEC, choices=CODEC_CHOICES,
                help="video codec (hevc: better quality per bit, if the TV can play it)")
ap.add_argument("--web", action="store_true",
                help="also serve the low-latency web player page")
add_stream_options(ap)
args = ap.parse_args()
args.codec = resolve_codec(args.codec, args.web)

bitrate = args.bitrate_flag or args.bitrate or str(CODEC_BITRATE[args.codec])
fragment_us = str(int(args.frag_ms * 1000))
if args.web:
    # One fragment per frame, cut by time so each holds audio AND video:
    # one-track-per-fragment (frag_every_frame) makes Chromium's player
    # advance its buffer only once per second when audio is present.
    fragment_us = str(int(1_000_000 / float(args.fps)))


def commands(codec, bitrate):
    """Capture + remux pipeline for one codec."""
    quality = bitrate if args.bm == "cbr" else args.quality
    capture = [
        "gpu-screen-recorder", "-w", args.monitor, "-f", args.fps, "-a", args.audio,
        "-k", codec, "-ac", "aac", "-keyint", args.keyint, "-bm", args.bm,
        "-q", quality, "-fm", args.fm, "-tune", args.tune, "-cr", args.cr, "-c", "matroska",
        # gpu-screen-recorder writes matroska in ~0.23 s clusters by default; the
        # web player needs a steady per-frame flow, so close a cluster per frame.
        *(["-ffmpeg-opts", "cluster_time_limit=0"] if args.web else []),
        "-o", "/dev/stdout",
    ]
    remux = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer",
        "-flags", "low_delay", "-i", "pipe:", "-c", "copy",
        # Browsers and Cast receivers expect HEVC in MP4 tagged hvc1.
        *(["-tag:v", "hvc1"] if codec == "hevc" else []), "-f", "mp4",
        "-movflags", ("frag_custom" if args.web else "frag_keyframe")
        + "+empty_moov+default_base_moof",
        "-frag_duration", fragment_us, "-flush_packets", "1", "pipe:",
    ]
    return [capture, remux]


fallback = None
if args.codec != "h264":
    # H.264 for TVs (web player) or PCs that can't handle HEVC. Keep a custom
    # bitrate; move the HEVC default to the H.264 default.
    h264_bitrate = (str(CODEC_BITRATE["h264"]) if bitrate == str(CODEC_BITRATE[args.codec])
                    else bitrate)
    fallback = commands("h264", h264_bitrate)
page = Path(__file__).with_name("web_player.html").read_bytes() if args.web else None
serve_stream(args, "screen", commands(args.codec, bitrate), page, fallback)
