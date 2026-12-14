#!/usr/bin/env python3
"""Stand-in for catt in tests. Logs each call to $FAKE_CATT_LOG.
cast: like a Chromecast, probes the URL then plays it (in the background)."""
import os, subprocess, sys, json
args = sys.argv[1:]
if args[:1] == ["-d"]:
    args = args[2:]
with open(os.environ["FAKE_CATT_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
cmd = args[0]
if cmd == os.environ.get("FAKE_CATT_SLOW"):
    import time; time.sleep(30)
if cmd == "scan":
    print("Scanning Chromecasts...")
    print(os.environ.get("FAKE_CATT_SCAN", "127.0.0.1 - Living-Room TV - Fake Cast"))
elif cmd == "info":
    print(f"player_state: {os.environ.get('FAKE_CATT_STATE', 'IDLE')}")
    print(f"content_id: {os.environ.get('FAKE_CATT_CONTENT', 'None')}")
elif cmd == "cast" and os.environ.get("FAKE_CATT_FETCH"):
    url = args[-1]
    code = ("import sys, urllib.request\n"
            "for n in (2048, 65536):\n"
            "    r = urllib.request.urlopen(sys.argv[1], timeout=10); r.read(n); r.close()\n"
            "open(sys.argv[2], 'w').write('played')\n")
    subprocess.Popen([sys.executable, "-c", code, url, os.environ["FAKE_CATT_LOG"] + ".played"],
                     start_new_session=True, stderr=subprocess.DEVNULL)
elif cmd == "cast_site" and os.environ.get("FAKE_CATT_FETCH"):
    # Like the web player: load the page, then report decoded frames.
    code = ("import sys, time, urllib.request\n"
            "urllib.request.urlopen(sys.argv[1], timeout=10).read()\n"
            "time.sleep(0.5)\n"
            "urllib.request.urlopen(sys.argv[1] + 'stats?lag_ms=900&ready=4&paused=false&frames=30', timeout=10).read()\n")
    subprocess.Popen([sys.executable, "-c", code, args[-1]], start_new_session=True,
                     stderr=subprocess.DEVNULL)
sys.exit(int(os.environ.get("FAKE_CATT_EXIT", "0")) if cmd == os.environ.get("FAKE_CATT_FAIL") else 0)
