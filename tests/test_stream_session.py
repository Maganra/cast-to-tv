"""Tests for the stream server, discovery helpers and CLI — no Chromecast,
screen or audio device needed.  Run: python3 -m unittest discover -s tests"""
import http.client
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))

# Keep test sessions out of the real registry that cast-pause reads.
_RUNTIME = tempfile.TemporaryDirectory()
os.environ["XDG_RUNTIME_DIR"] = _RUNTIME.name


def tearDownModule():
    _RUNTIME.cleanup()

import stream_session as ss  # noqa: E402

FAKE_SERVER = TESTS / "fake_server.py"
FAKE_CATT = TESTS / "fake_catt.py"
STREAM = [sys.executable, "-c",
          "import sys, time\nwhile True:\n    sys.stdout.buffer.write(b'x' * 4096); sys.stdout.flush(); time.sleep(0.01)"]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers kill(0); treat it as gone.
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except FileNotFoundError:
        return False


def wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


class DiscoveryTests(unittest.TestCase):
    SCAN = ("Scanning Chromecasts...\n"
            "192.168.1.20 - Living Room - Example Smart TV\n"
            "192.168.1.90 - Kids-Room TV - Google Inc. Chromecast\n"
            "192.168.1.91 - TV\n"
            "garbage - line\n")

    def test_parse_scan_keeps_hyphenated_names(self):
        self.assertEqual(ss.parse_scan(self.SCAN), [
            ("Living Room", "192.168.1.20", "Example Smart TV"),
            ("Kids-Room TV", "192.168.1.90", "Google Inc. Chromecast"),
            ("TV", "192.168.1.91", ""),
        ])

    def test_select_device_is_exact(self):
        devices = ss.parse_scan(self.SCAN)
        self.assertEqual(ss.select_device(devices, "TV")[1], "192.168.1.91")  # not "Kids-Room TV"
        self.assertEqual(ss.select_device(devices, "living room")[1], "192.168.1.20")
        self.assertEqual(ss.select_device(devices, "192.168.1.90")[0], "Kids-Room TV")
        self.assertIsNone(ss.select_device(devices, "Living"))
        self.assertEqual(ss.select_device(devices)[0], "Living Room")

    def test_resolve_device_by_ip_skips_scan(self):
        self.assertEqual(ss.resolve_device("/nonexistent/catt", "10.0.0.5"), ("10.0.0.5", "10.0.0.5"))

    def test_largest_monitor(self):
        monitors = [("HDMI-A-1", "1920x480"), ("DP-4", "2560x1440"), ("DP-5", "1920x1080")]
        self.assertEqual(ss.largest_monitor(monitors), "DP-4")
        self.assertIsNone(ss.largest_monitor([]))

    def test_session_registry(self):
        process, url = ss.launch_stream(FAKE_SERVER, ["src", "0"], "127.0.0.1", "127.0.0.1", "audio")
        try:
            self.assertIn(url, ss.active_session_urls())
            mode = (ss.session_dir() / f"{process.pid}.url").stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)
        finally:
            ss.stop_stream(process)
        self.assertNotIn(url, ss.active_session_urls())
        # A leftover entry of a dead server is ignored and cleaned up.
        stale = ss.session_dir() / "999999999.url"
        stale.write_text("http://10.0.0.2:4000/tok/screen.mp4")
        self.assertNotIn("http://10.0.0.2:4000/tok/screen.mp4", ss.active_session_urls())
        self.assertFalse(stale.exists())


class ServerTests(unittest.TestCase):
    def start_server(self, commands, mode="audio"):
        server = ss.StreamServer("127.0.0.1", 0, "127.0.0.1", "tok", mode, commands)
        self.events = []
        server.emit = self.events.append
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def cleanup():
            server.shutdown()
            server.stop_captures()
            server.server_close()
        self.addCleanup(cleanup)
        return server

    def request(self, server, method="GET", path="/tok/audio.mp3"):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        conn.request(method, path)
        return conn, conn.getresponse()

    def test_wrong_token_is_404(self):
        server = self.start_server([STREAM])
        _, response = self.request(server, path="/nope/audio.mp3")
        self.assertEqual(response.status, 404)

    def test_head_does_not_start_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp, "started")
            server = self.start_server([[sys.executable, "-c", f"open({str(marker)!r}, 'w')"]])
            _, response = self.request(server, "HEAD")
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "audio/mpeg")
            time.sleep(0.3)
            self.assertFalse(marker.exists())

    def test_only_receiver_and_host_allowed(self):
        server = ss.StreamServer("127.0.0.1", 0, "192.168.1.20", "tok", "audio", [STREAM])
        self.addCleanup(server.server_close)
        self.assertTrue(server.verify_request(None, ("192.168.1.20", 1234)))
        self.assertTrue(server.verify_request(None, ("127.0.0.1", 1234)))
        self.assertFalse(server.verify_request(None, ("192.168.1.50", 1234)))

    def test_stream_is_served(self):
        server = self.start_server([STREAM])
        _, response = self.request(server)
        self.assertEqual(response.status, 200)
        self.assertEqual(len(response.read(20000)), 20000)

    def test_capture_failure_is_reported_not_empty_200(self):
        fail = [sys.executable, "-c", "import sys; sys.stderr.write('gsr error: no such monitor: XYZ\\n  DP-4 (1920x1080)\\n'); sys.exit(3)"]
        server = self.start_server([fail])
        _, response = self.request(server)
        self.assertEqual(response.status, 502)
        self.assertEqual(len(self.events), 1)
        self.assertIn("no such monitor: XYZ", self.events[0])
        self.assertTrue(self.events[0].startswith("error Capture failed"))

    def test_web_player_page(self):
        server = ss.StreamServer("127.0.0.1", 0, "127.0.0.1", "tok", "screen", [STREAM], page=b"<html>player</html>")
        self.events = []
        server.emit = self.events.append
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.stop_captures(), server.server_close()))
        conn, response = self.request(server, path="/tok/")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "text/html; charset=utf-8")
        self.assertEqual(response.read(), b"<html>player</html>")
        self.assertEqual(server.captures, {})  # the page itself starts no capture
        _, response = self.request(server, path="/wrong/")
        self.assertEqual(response.status, 404)
        _, response = self.request(server, path="/tok/screen.mp4")
        self.assertEqual(response.status, 200)
        self.assertEqual(len(response.read(5000)), 5000)

    def test_web_page_with_query_and_stats(self):
        server = ss.StreamServer("127.0.0.1", 0, "127.0.0.1", "tok", "screen", [STREAM], page=b"<html>player</html>")
        self.events = []
        server.emit = self.events.append
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.stop_captures(), server.server_close()))
        for path in ("/tok/?debug=1", "/tok/?target=0.5&jump=2"):
            _, response = self.request(server, path=path)
            self.assertEqual(response.status, 200, path)
            self.assertEqual(response.read(), b"<html>player</html>")
        _, response = self.request(server, path="/tok/stats?lag_ms=500&frames=30")
        self.assertEqual(response.status, 204)
        self.assertEqual(self.events, ["player lag_ms=500&frames=30"])
        _, response = self.request(server, path="/wrong/stats?lag_ms=1")
        self.assertEqual(response.status, 404)
        self.assertEqual(len(self.events), 1)

    def test_h264_fallback_for_tvs_without_hevc(self):
        h264 = [sys.executable, "-c",
                "import sys, time\nwhile True:\n    sys.stdout.buffer.write(b'y' * 4096); sys.stdout.flush(); time.sleep(0.01)"]
        server = ss.StreamServer("127.0.0.1", 0, "127.0.0.1", "tok", "screen", [STREAM],
                                 page=b"<html>player</html>", fallback=[h264])
        self.events = []
        server.emit = self.events.append
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.stop_captures(), server.server_close()))
        _, response = self.request(server, path="/tok/screen.mp4")
        self.assertEqual(response.read(10), b"x" * 10)  # the main (HEVC) stream
        response.close()
        self.assertEqual(self.events, [])
        _, response = self.request(server, path="/tok/screen.mp4?fallback=h264")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.read(10), b"y" * 10)  # the H.264 stream
        self.assertEqual(len(self.events), 1)
        self.assertTrue(self.events[0].startswith("notice "))
        _, response = self.request(server, path="/wrong/screen.mp4?fallback=h264")
        self.assertEqual(response.status, 404)

    def test_h264_when_hevc_capture_fails(self):
        no_hevc = [sys.executable, "-c", "import sys; sys.stderr.write('error: hevc encoding not supported\\n'); sys.exit(1)"]
        server = ss.StreamServer("127.0.0.1", 0, "127.0.0.1", "tok", "screen", [no_hevc], fallback=[STREAM])
        self.events = []
        server.emit = self.events.append
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.stop_captures(), server.server_close()))
        _, response = self.request(server, path="/tok/screen.mp4")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.read(10), b"x" * 10)  # served by the H.264 pipeline
        response.close()
        self.assertEqual(len(self.events), 1, self.events)
        self.assertTrue(self.events[0].startswith("notice Couldn't encode HEVC"), self.events)
        self.assertIn("hevc encoding not supported", self.events[0])
        # Later requests (re-cast, resume) go straight to H.264, no new notice.
        _, response = self.request(server, path="/tok/screen.mp4")
        self.assertEqual(response.read(10), b"x" * 10)
        self.assertEqual(len(self.events), 1)

    def test_fallback_request_without_fallback_gets_main_stream(self):
        server = self.start_server([STREAM])
        _, response = self.request(server, path="/tok/audio.mp3?fallback=h264")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.read(10), b"x" * 10)
        self.assertEqual(self.events, [])

    def test_video_settings(self):
        # Auto: HEVC only with the web player, which can fall back to H.264.
        self.assertEqual(ss.video_settings({}, web=True), ("hevc", "13000"))
        self.assertEqual(ss.video_settings({}), ("h264", "16000"))
        self.assertEqual(ss.video_settings({"CAST_CODEC": "HEVC"}), ("hevc", "13000"))
        self.assertEqual(ss.video_settings({"CAST_CODEC": "h264"}, web=True), ("h264", "16000"))
        self.assertEqual(ss.video_settings({"CAST_CODEC": "hevc", "CAST_BITRATE": "9000"}), ("hevc", "9000"))
        with self.assertRaises(RuntimeError):
            ss.video_settings({"CAST_CODEC": "av1"})

    def test_player_playing(self):
        self.assertTrue(ss.player_playing("player lag_ms=900&ready=4&paused=false&frames=30"))
        # Browsers without frame counts: playback time must have advanced.
        self.assertTrue(ss.player_playing("player ready=4&paused=false&frames=undefined&time=1.20"))
        self.assertFalse(ss.player_playing("player ready=4&paused=false&frames=undefined&time=0.00"))
        # Enough data buffered is not playing (paused, or no frames yet).
        self.assertFalse(ss.player_playing("player ready=4&paused=true&frames=0"))
        self.assertFalse(ss.player_playing("player ready=4&paused=true&frames=30"))
        self.assertFalse(ss.player_playing("player ready=4&paused=false&frames=0"))
        self.assertFalse(ss.player_playing("player lag_ms=-1&ready=0&frames=0"))
        self.assertFalse(ss.player_playing("error paused=false&frames=30"))

    def test_no_page_without_web_mode(self):
        server = self.start_server([STREAM])
        _, response = self.request(server, path="/tok/")
        self.assertEqual(response.status, 404)

    def test_cast_command(self):
        self.assertEqual(ss.cast_command("http://h/t/", web=True), ["cast_site", "http://h/t/"])
        self.assertEqual(ss.cast_command("http://h/t/a.mp3", "live"),
                         ["cast", "--stream-type", "live", "http://h/t/a.mp3"])

    def test_newest_request_evicts_stale_one(self):
        server = self.start_server([STREAM])
        conns = [self.request(server) for _ in range(3)]
        for _, response in conns:
            self.assertEqual(response.status, 200)
        # The first (stale, "paused") connection was cut off; the newest streams.
        first = conns[0][1]
        data = b""
        while chunk := first.read(65536):
            data += chunk
        self.assertLess(len(data), 10_000_000)
        self.assertEqual(len(conns[2][1].read(20000)), 20000)
        self.assertEqual(self.events, [])  # eviction is not an error
        self.assertLessEqual(len(server.captures), ss.MAX_CAPTURES)

    def test_shutdown_stops_captures(self):
        server = self.start_server([STREAM])
        _, response = self.request(server)
        response.read(100)
        pids = [p.pid for c in server.captures.values() for p in c.processes]
        self.assertTrue(pids)
        server.stop_captures()
        self.assertTrue(wait_until(lambda: not any(alive(pid) for pid in pids)))


class LaunchTests(unittest.TestCase):
    def test_token_not_in_command_line(self):
        process, url = ss.launch_stream(FAKE_SERVER, ["src", "0"], "127.0.0.1", "127.0.0.1", "audio")
        self.addCleanup(ss.stop_stream, process)
        token = url.split("/")[3]
        cmdline = Path(f"/proc/{process.pid}/cmdline").read_bytes()
        self.assertNotIn(token.encode(), cmdline)
        host, rest = url[len("http://"):].split("/", 1)
        conn = http.client.HTTPConnection(host, timeout=5)
        conn.request("GET", "/" + rest)
        self.assertEqual(conn.getresponse().status, 200)
        conn.close()

    def test_capture_error_reaches_launcher(self):
        os.environ["FAKE_SERVER_MODE"] = "fail"
        try:
            process, url = ss.launch_stream(FAKE_SERVER, ["src", "0"], "127.0.0.1", "127.0.0.1", "audio")
        finally:
            del os.environ["FAKE_SERVER_MODE"]
        self.addCleanup(ss.stop_stream, process)
        host, rest = url[len("http://"):].split("/", 1)
        conn = http.client.HTTPConnection(host, timeout=5)
        conn.request("GET", "/" + rest)
        self.assertEqual(conn.getresponse().status, 502)
        line = process.stdout.readline().decode()
        self.assertIn("no such monitor: XYZ", line)

    def test_server_exits_when_launcher_dies(self):
        launcher = (
            "import sys; sys.path.insert(0, sys.argv[1]); import stream_session as ss, time\n"
            "p, url = ss.launch_stream(sys.argv[2], ['src', '0'], '127.0.0.1', '127.0.0.1', 'audio')\n"
            "print(p.pid, flush=True); time.sleep(60)\n")
        parent = subprocess.Popen([sys.executable, "-c", launcher, str(TESTS.parent / "src"), str(FAKE_SERVER)],
                                  stdout=subprocess.PIPE, text=True)
        server_pid = int(parent.stdout.readline())
        self.assertTrue(alive(server_pid))
        parent.kill()  # like a GUI crash: no chance to clean up
        parent.wait()
        parent.stdout.close()
        self.assertTrue(wait_until(lambda: not alive(server_pid), timeout=5),
                        "stream server kept running after its launcher died")

    def test_stop_stream_kills_whole_group(self):
        os.environ["FAKE_SERVER_MODE"] = "stubborn"
        try:
            process = subprocess.Popen([sys.executable, str(FAKE_SERVER), "src", "0", "--bind", "127.0.0.1",
                                        "--receiver", "127.0.0.1"], stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, bufsize=0, start_new_session=True)
        finally:
            del os.environ["FAKE_SERVER_MODE"]
        child = int(process.stderr.readline())
        process.stdout.readline()
        ss.stop_stream(process)
        process.stderr.close()
        self.assertTrue(wait_until(lambda: not alive(child)), "capture child survived SIGKILL fallback")


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name, "catt.log")
        self.env = {**os.environ, "FAKE_CATT_LOG": str(self.log)}
        self.catt = str(FAKE_CATT)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def pause(self, state, content):
        self.env.update(FAKE_CATT_STATE=state, FAKE_CATT_CONTENT=content)
        old_env, old_find = dict(os.environ), ss.find_catt
        os.environ.update(self.env)
        ss.find_catt = lambda: self.catt
        try:
            return ss.cli_pause({"CAST_DEVICE": "10.0.0.5"})
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            ss.find_catt = old_find

    def test_pause_when_playing(self):
        self.pause("PLAYING", "http://10.0.0.2:4000/tok/screen.mp4")
        self.assertEqual([c[2] for c in self.calls()], ["info", "pause"])

    def test_resume_recasts_our_stream(self):
        process, url = ss.launch_stream(FAKE_SERVER, ["src", "0"], "127.0.0.1", "127.0.0.1", "audio")
        self.addCleanup(ss.stop_stream, process)
        self.pause("PAUSED", url)
        calls = self.calls()
        self.assertEqual([c[2] for c in calls], ["info", "stop", "cast"])
        self.assertEqual(calls[-1][-1], url)

    def test_resume_leaves_other_media_alone(self):
        self.pause("PAUSED", "dQw4w9WgXcQ")
        self.assertEqual([c[2] for c in self.calls()], ["info", "play"])

    def test_resume_never_recasts_lookalike_stream(self):
        # Same URL shape as ours (e.g. another PC's cast), but not served here.
        self.pause("PAUSED", "http://192.168.1.50:4000/AbC123/screen.mp4")
        self.assertEqual([c[2] for c in self.calls()], ["info", "play"])

    def test_help_and_bad_arguments_never_cast(self):
        bindir = Path(self.tmp.name, "bin")
        bindir.mkdir()
        (bindir / "catt").symlink_to(FAKE_CATT)
        env = {**self.env, "PATH": f"{bindir}:{os.environ['PATH']}", "CAST_DEVICE": "127.0.0.1"}
        for script in ("cast-screen", "cast-audio", "cast-pause"):
            path = str(TESTS.parent / "bin" / script)
            result = subprocess.run([path, "--help"], env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"usage: {script}", result.stdout)
            self.assertIn("CAST_DEVICE", result.stdout)
            result = subprocess.run([path, "--bogus"], env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 2)
        self.assertFalse(self.log.exists(), "catt was called")

    def run_web_cast(self, timeout):
        code = ("import sys, stream_session as ss\n"
                f"ss.WEB_START_TIMEOUT = {timeout}\n"
                "sys.exit(ss.run_cast(sys.argv[1], '127.0.0.1', 'Fake TV', 'audio', ['src', '0', '--web'],"
                " web=True, script=sys.argv[2]))\n")
        env = {**self.env, "PYTHONPATH": str(TESTS.parent / "src")}
        return subprocess.Popen([sys.executable, "-c", code, self.catt, str(FAKE_SERVER)], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_web_cast_waits_for_playback(self):
        self.env["FAKE_CATT_FETCH"] = "1"
        with self.run_web_cast(10) as process:
            try:
                self.assertIn("Opening the web player", process.stdout.readline())
                self.assertIn("Casting to Fake TV", process.stdout.readline())
                process.send_signal(signal.SIGTERM)
                self.assertEqual(process.wait(timeout=20), 0)
            finally:
                if process.poll() is None:
                    process.kill()
        self.assertEqual([c[2] for c in self.calls()], ["cast_site", "stop"])

    def test_web_cast_fails_if_tv_never_plays(self):
        process = self.run_web_cast(1)
        out, err = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 1)
        self.assertNotIn("Casting to", out)
        self.assertIn("did not start the web player", err)
        self.assertEqual([c[2] for c in self.calls()], ["cast_site", "stop"])

    def test_nothing_casting(self):
        with self.assertRaises(RuntimeError):
            self.pause("IDLE", "None")

    def test_wrappers_find_checkout_code(self):
        # bin/* must run the code next to them, not an older installed copy.
        for script in ("cast-screen", "cast-audio", "cast-pause", "cast-to-tv"):
            text = (TESTS.parent / "bin" / script).read_text()
            self.assertIn('"$here/../src"', text)


if __name__ == "__main__":
    unittest.main()
