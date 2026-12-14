"""GUI flow tests with a fake catt and fake stream server (offscreen Qt)."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

# Keep test sessions out of the real registry that cast-pause reads.
_RUNTIME = tempfile.TemporaryDirectory()
os.environ["XDG_RUNTIME_DIR"] = _RUNTIME.name


def tearDownModule():
    _RUNTIME.cleanup()

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PyQt6 import QtCore, QtWidgets
except ImportError:  # pragma: no cover
    QtWidgets = None


@unittest.skipIf(QtWidgets is None, "PyQt6 not installed")
class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name, "catt.log")
        os.environ["FAKE_CATT_LOG"] = str(self.log)
        os.environ["FAKE_CATT_FETCH"] = "1"
        os.environ["FAKE_CATT_SCAN"] = ("127.0.0.1 - Kids-Room TV - Fake Cast\n"
                                        "127.0.0.2 - Living Room - Fake Cast")
        QtCore.QSettings.setPath(QtCore.QSettings.Format.NativeFormat,
                                 QtCore.QSettings.Scope.UserScope, self.tmp.name)
        import cast_to_tv
        self.mod = cast_to_tv
        patches = {
            "CATT": str(TESTS / "fake_catt.py"),
            "AUDIO_SERVER": str(TESTS / "fake_server.py"),
            "SCREEN_SERVER": str(TESTS / "fake_server.py"),
            "local_ip_for": lambda ip: "127.0.0.1",
            "list_monitors": lambda: [("DP-4", "1920x1080")],
            "list_audio": lambda: [("default_output", "Default output")],
        }
        for name, value in patches.items():
            patcher = mock.patch.object(cast_to_tv, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Only cast_to_tv's view of shutil.which, not the real module.
        fake_shutil = mock.Mock(which=lambda tool: None if tool == "ffmpeg" else "/usr/bin/" + tool)
        patcher = mock.patch.object(cast_to_tv, "shutil", fake_shutil)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        for key in ("FAKE_CATT_LOG", "FAKE_CATT_FETCH", "FAKE_CATT_SCAN", "FAKE_CATT_FAIL",
                    "FAKE_CATT_SLOW", "FAKE_SERVER_MODE"):
            os.environ.pop(key, None)

    def wait(self, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 50)
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    def window(self):
        w = self.mod.CastApp()
        self.addCleanup(self.dispose, w)
        self.assertTrue(self.wait(lambda: not w.scanning))
        return w

    def dispose(self, w):
        self.assertTrue(self.wait(lambda: not w.pending), "catt commands still running")
        w._close_stream()
        w.closing = True
        w.deleteLater()
        self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete.value)
        self.app.processEvents()

    def calls(self):
        return [json.loads(l)[2] for l in self.log.read_text().splitlines() if l.startswith('["-d"')]

    def test_missing_dependency_warning_survives_scan(self):
        w = self.window()
        self.assertFalse(w.warning.isHidden())
        self.assertIn("ffmpeg", w.warning.text())
        self.assertIn("Found 2 device(s)", w.status.text())

    def start_web(self, w):
        w.mode_screen.setChecked(True)
        w.target.setCurrentIndex(0)  # the fake TV
        self.assertEqual(w.adv_player.currentData(), "web")  # the default
        w.start()

    def test_web_player_reports_casting_only_once_tv_plays(self):
        w = self.window()
        self.start_web(w)
        self.assertTrue(self.wait(lambda: w.web_started), w.status.text())
        args = w.server.args
        self.assertEqual(args[args.index("--codec") + 1], "hevc")
        self.assertEqual(args[args.index("--bitrate") + 1], "13000")
        self.assertEqual(w.state, "casting")
        self.assertTrue(w.status.text().startswith("Casting"), w.status.text())
        self.assertFalse(w.pause_btn.isEnabled())
        w.stop()
        self.assertTrue(self.wait(lambda: w.state == "idle"))
        self.assertEqual(self.calls(), ["cast_site", "stop"])

    def test_web_player_that_never_plays_is_stopped(self):
        os.environ.pop("FAKE_CATT_FETCH")
        w = self.window()
        w.web_timer.setInterval(500)
        self.start_web(w)
        self.assertTrue(self.wait(lambda: w.state == "casting"))
        self.assertIn("Opening the web player", w.status.text())
        self.assertTrue(self.wait(lambda: w.state == "idle"), w.status.text())
        self.assertIn("did not start the web player", w.status.text())
        self.assertFalse(w.web)
        self.assertEqual(self.calls(), ["cast_site", "stop"])

    def test_codec_default_and_bitrate_follow(self):
        w = self.window()
        self.assertEqual(w.adv_codec.currentData(), "auto")
        self.assertEqual(w._effective_codec(), "hevc")  # with the default web player
        self.assertEqual(w.adv_bitrate.value(), 13000)
        w.adv_player.setCurrentIndex(w.adv_player.findData("media"))
        self.assertEqual(w._effective_codec(), "h264")  # stock player: no fallback
        self.assertEqual(w.adv_bitrate.value(), 16000)  # that codec's default
        w.adv_codec.setCurrentIndex(w.adv_codec.findData("hevc"))
        self.assertEqual(w.adv_bitrate.value(), 13000)
        w.adv_codec.setCurrentIndex(w.adv_codec.findData("h264"))
        self.assertEqual(w.adv_bitrate.value(), 16000)
        w.adv_bitrate.setValue(9000)                    # a custom value stays
        w.adv_codec.setCurrentIndex(w.adv_codec.findData("hevc"))
        self.assertEqual(w.adv_bitrate.value(), 9000)
        w.mode_audio.setChecked(True)
        self.assertFalse(w.adv_codec.isEnabled())

    def test_old_h264_bitrate_is_upgraded_for_hevc(self):
        settings = QtCore.QSettings("cast-to-tv", "cast-to-tv")
        settings.setValue("adv/bitrate", 16000)   # saved by the H.264-only version
        settings.sync()
        self.assertEqual(self.window().adv_bitrate.value(), 13000)
        settings.setValue("adv/codec", "h264")     # chosen explicitly: keep it
        settings.sync()
        w = self.window()
        self.assertEqual((w.adv_codec.currentData(), w.adv_bitrate.value()), ("h264", 16000))

    def test_options_the_player_ignores_are_greyed(self):
        w = self.window()
        w.mode_screen.setChecked(True)
        w.adv_player.setCurrentIndex(w.adv_player.findData("web"))
        self.assertFalse(w.adv_frag.isEnabled())
        self.assertFalse(w.adv_stream.isEnabled())
        w.adv_player.setCurrentIndex(w.adv_player.findData("media"))
        self.assertTrue(w.adv_frag.isEnabled())
        self.assertTrue(w.adv_stream.isEnabled())
        w.mode_audio.setChecked(True)
        self.assertFalse(w.adv_player.isEnabled())

    def test_full_cast_flow_and_target_restore(self):
        w = self.window()
        w.mode_audio.setChecked(True)
        w.target.setCurrentIndex(1)  # Living Room
        w.target.setCurrentIndex(0)  # Kids-Room TV (127.0.0.1, the fake TV)
        w.start()
        self.assertEqual(w.state, "busy")  # catt runs in the background
        self.assertTrue(self.wait(lambda: w.state == "casting"), w.status.text())
        self.assertIn("Kids-Room TV", w.status.text())
        played = Path(str(self.log) + ".played")
        self.assertTrue(self.wait(played.exists), "fake TV never received the stream")

        w.pause_toggle()
        self.assertTrue(self.wait(lambda: w.state == "paused"))
        w.pause_toggle()
        self.assertTrue(self.wait(lambda: w.state == "casting"))
        server = w.server
        w.stop()
        self.assertTrue(self.wait(lambda: w.state == "idle"))
        self.assertEqual(w.status.text(), "Stopped.")
        self.assertIsNotNone(server.poll())
        self.assertEqual(self.calls(), ["cast", "pause", "stop", "cast", "stop"])

        # A new window re-selects the last target (this never worked before).
        w2 = self.window()
        self.assertEqual(w2.target.currentData(), "127.0.0.1")

    def test_target_restored_by_name_after_ip_change(self):
        s = QtCore.QSettings("cast-to-tv", "cast-to-tv")
        s.setValue("target", ["Living Room", "10.9.9.9"])  # old format, old IP
        s.sync()
        w = self.window()
        self.assertEqual(w.target.currentData(), "127.0.0.2")

    def test_server_death_resets_ui(self):
        w = self.window()
        w.mode_audio.setChecked(True)
        w.start()
        self.assertTrue(self.wait(lambda: w.state == "casting"))
        w.server.kill()
        self.assertTrue(self.wait(lambda: w.state == "idle"))
        self.assertIn("stopped unexpectedly", w.status.text())

    def test_close_while_casting_tells_tv_then_quits(self):
        w = self.window()
        w.mode_audio.setChecked(True)
        w.start()
        self.assertTrue(self.wait(lambda: w.state == "casting"))
        server = w.server
        w.close()
        self.assertIsNotNone(server.poll())      # local stream stopped at once
        self.assertTrue(w.isHidden())
        self.assertTrue(self.wait(lambda: not w.pending))
        self.assertEqual(self.calls()[-1], "stop")  # the TV was told

    def test_catt_timeout_kills_then_reports(self):
        os.environ["FAKE_CATT_SLOW"] = "cast"
        w = self.window()
        w.mode_audio.setChecked(True)
        with mock.patch.object(self.mod, "CATT_TIMEOUT_MS", 300):
            w.start()
            self.assertTrue(self.wait(lambda: w.state == "idle"))
        self.assertIn("timed out", w.status.text())
        self.assertFalse(w.pending)

    def test_capture_error_is_not_hidden(self):
        os.environ["FAKE_SERVER_MODE"] = "fail"
        w = self.window()
        w.mode_audio.setChecked(True)
        w.start()
        self.assertTrue(self.wait(lambda: "no such monitor" in w.status.text()), w.status.text())
        self.wait(lambda: w.state == "casting")
        self.app.processEvents()
        self.assertIn("no such monitor", w.status.text())

    def test_which_patch_does_not_leak(self):
        import shutil
        self.assertIsNotNone(shutil.which("sh"))

    def test_cast_failure_reports_and_cleans_up(self):
        os.environ["FAKE_CATT_FAIL"] = "cast"
        os.environ["FAKE_CATT_EXIT"] = "1"
        self.addCleanup(os.environ.pop, "FAKE_CATT_EXIT", None)
        w = self.window()
        w.mode_audio.setChecked(True)
        w.start()
        self.assertTrue(self.wait(lambda: w.state == "idle"))
        self.assertIn("Could not start casting", w.status.text())
        self.assertIsNone(w.server)


if __name__ == "__main__":
    unittest.main()
