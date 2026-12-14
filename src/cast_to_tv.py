#!/usr/bin/env python3
"""Cast to TV — pick a monitor, audio output, and Chromecast target, then
stream screen+audio (or audio-only) to it.

Backend: gpu-screen-recorder (NVENC/VAAPI capture) + ffmpeg (fragmented MP4,
or MP3 for audio-only) -> a tiny HTTP server -> catt cast --stream-type live.

The Advanced tab exposes the encoder/stream knobs; defaults are the measured
lowest-stable-latency configuration (~2s on a stock Chromecast receiver).

All receiver (catt) commands run asynchronously, so the window never freezes
while the Chromecast is slow to answer.
"""
import os, shutil, sys
from PyQt6 import QtCore, QtWidgets

from stream_session import (
    CODEC_BITRATE, DEFAULT_CODEC, WEB_START_TIMEOUT, resolve_codec, player_playing, cast_command, default_sink_monitor, find_catt, launch_stream, list_audio, list_monitors,
    local_ip_for, parse_scan, stop_stream,
)

CATT = find_catt()
# Server scripts live next to this file (works from /usr/share, ~/.local, or src).
_APPDIR = os.path.dirname(os.path.abspath(__file__))
SCREEN_SERVER = os.path.join(_APPDIR, "screen_server.py")
AUDIO_SERVER = os.path.join(_APPDIR, "audio_server.py")
CATT_TIMEOUT_MS = 12000

# Advanced settings: (QSettings key, default). Defaults = the proven lowest-latency config.
ADV_DEFAULTS = {
    "adv/codec": DEFAULT_CODEC, # auto | hevc | h264
    # kbps, used in CBR mode; the default codec with the default (web) player
    "adv/bitrate": CODEC_BITRATE[resolve_codec(DEFAULT_CODEC, True)],
    "adv/bm": "cbr",            # cbr | qp | vbr
    "adv/quality": "very_high", # preset for qp/vbr modes
    "adv/keyint": 1.0,          # keyframe interval, seconds
    "adv/fm": "cfr",            # cfr | vfr | content
    "adv/frag_ms": 500,         # MP4 fragment duration, ms
    "adv/tune": "performance",  # performance | quality
    "adv/ab": 192,              # audio bitrate kbps (audio-only mode)
    "adv/stream_type": "live",  # live | buffered
    "adv/player": "web",        # web (low-latency page, ~1 s) | media (stock receiver, ~2-3 s)
}
CODECS = [("auto", "Auto: HEVC with the web player, H.264 with the stock player"),
          ("hevc", "HEVC (H.265): sharper at the same bitrate"),
          ("h264", "H.264: plays on every Chromecast")]
PLAYERS = [("media", "Stock media player (stable, ~2-3 s, can pause)"),
           ("web", "Web player (lower latency, ~1 s)")]


class CastApp(QtWidgets.QWidget):
    # idle -> busy -> casting <-> paused ; any -> busy -> idle on stop
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Cast to TV")
        self.setMinimumWidth(470)
        self.settings = QtCore.QSettings("cast-to-tv", "cast-to-tv")
        self.server = None
        self.notifier = None
        self.events = b""
        self.last_error = ""
        self.current_url = None
        self.receiver = None
        self.receiver_name = None
        self.state = "idle"
        self.web = False  # current cast uses the low-latency web player
        self.web_started = False  # the TV's web player has reported frames
        self.cast_what = ""
        self.notice = ""  # e.g. "streaming H.264 instead" from the server
        self.web_timer = QtCore.QTimer(self, singleShot=True, interval=WEB_START_TIMEOUT * 1000)
        self.web_timer.timeout.connect(self._web_start_timeout)
        self.closing = False
        self.scanning = False
        self.pending = set()  # running catt QProcesses
        self.scan = QtCore.QProcess(self)
        self.scan.finished.connect(self._scan_done)
        self.scan.errorOccurred.connect(self._scan_error)
        self.scan_timer = QtCore.QTimer(self, singleShot=True, interval=40000)
        self.scan_timer.timeout.connect(self.scan.kill)
        self._build_ui()
        self._check_deps()
        self._load_lists()
        self._load_advanced()
        self.rescan()

    # ---------- UI ----------

    def _build_ui(self):
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.addTab(self._build_cast_tab(), "Cast")
        self.tabs.addTab(self._build_advanced_tab(), "Advanced")

        self.start_btn = QtWidgets.QPushButton("Start")
        self.start_btn.clicked.connect(self.start)
        self.pause_btn = QtWidgets.QPushButton("Pause")
        self.pause_btn.clicked.connect(self.pause_toggle)
        self.stop_btn = QtWidgets.QPushButton("Stop")
        self.stop_btn.clicked.connect(lambda: self.stop())
        brow = QtWidgets.QHBoxLayout()
        brow.addWidget(self.start_btn)
        brow.addWidget(self.pause_btn)
        brow.addWidget(self.stop_btn)

        # Persistent: scan/cast status messages must not hide missing tools.
        self.warning = QtWidgets.QLabel()
        self.warning.setWordWrap(True)
        self.warning.setStyleSheet("color: #c0392b; font-weight: bold;")
        self.warning.hide()
        self.status = QtWidgets.QLabel("Idle.")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("color: palette(mid);")

        root = QtWidgets.QVBoxLayout(self)
        root.addWidget(self.tabs)
        root.addLayout(brow)
        root.addWidget(self.warning)
        root.addWidget(self.status)
        self._update_controls()

    def _build_cast_tab(self):
        w = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(w)

        self.target = QtWidgets.QComboBox()
        self.rescan_btn = QtWidgets.QPushButton("Rescan")
        self.rescan_btn.clicked.connect(self.rescan)
        trow = QtWidgets.QHBoxLayout()
        trow.addWidget(self.target, 1)
        trow.addWidget(self.rescan_btn)
        form.addRow("Target:", self._wrap(trow))

        self.mode_screen = QtWidgets.QRadioButton("Screen + Audio")
        self.mode_audio = QtWidgets.QRadioButton("Audio only")
        self.mode_screen.setChecked(True)
        self.mode_screen.toggled.connect(self._mode_changed)
        mrow = QtWidgets.QHBoxLayout()
        mrow.addWidget(self.mode_screen)
        mrow.addWidget(self.mode_audio)
        mrow.addStretch(1)
        form.addRow("Mode:", self._wrap(mrow))

        self.monitor = QtWidgets.QComboBox()
        form.addRow("Monitor:", self.monitor)
        self.audio = QtWidgets.QComboBox()
        form.addRow("Audio:", self.audio)
        self.fps = QtWidgets.QComboBox()
        self.fps.addItems(["24", "30", "60"])
        self.fps.setCurrentText("30")
        form.addRow("FPS:", self.fps)
        return w

    def _build_advanced_tab(self):
        w = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(w)

        note = QtWidgets.QLabel(
            "Defaults are the lowest-stable-latency config: about 1 s with the "
            "web player, ~2-3 s with the stock Chromecast player. Steady streams "
            "(CBR + CFR) buffer least; overly aggressive values can INCREASE latency.")
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid);")
        form.addRow(note)

        self.adv_bm = QtWidgets.QComboBox()
        self.adv_bm.addItems(["cbr", "qp", "vbr"])
        self.adv_bm.currentTextChanged.connect(self._bm_changed)
        form.addRow("Bitrate mode:", self.adv_bm)

        self.adv_codec = QtWidgets.QComboBox()
        for key, label in CODECS:
            self.adv_codec.addItem(label, key)
        self.adv_codec.setToolTip(
            "HEVC needs less bitrate for the same picture but is harder for the TV "
            "to decode, and older Chromecasts can't play it. The web player switches "
            "to H.264 by itself if the TV can't; the stock player can't, so Auto uses "
            "H.264 there. Changing codec or player moves the bitrate to that codec's "
            "default unless you set your own.")
        self.adv_codec.currentIndexChanged.connect(self._codec_changed)
        form.addRow("Video codec:", self.adv_codec)

        self.adv_bitrate = QtWidgets.QSpinBox()
        self.adv_bitrate.setRange(1000, 50000)
        self.adv_bitrate.setSingleStep(500)
        self.adv_bitrate.setSuffix(" kbps")
        form.addRow("Video bitrate (CBR):", self.adv_bitrate)

        self.adv_quality = QtWidgets.QComboBox()
        self.adv_quality.addItems(["medium", "high", "very_high", "ultra"])
        form.addRow("Quality preset (QP/VBR):", self.adv_quality)

        self.adv_keyint = QtWidgets.QDoubleSpinBox()
        self.adv_keyint.setRange(0.25, 10.0)
        self.adv_keyint.setSingleStep(0.25)
        self.adv_keyint.setSuffix(" s")
        form.addRow("Keyframe interval:", self.adv_keyint)

        self.adv_fm = QtWidgets.QComboBox()
        self.adv_fm.addItems(["cfr", "vfr", "content"])
        form.addRow("Frame rate mode:", self.adv_fm)

        self.adv_frag = QtWidgets.QSpinBox()
        self.adv_frag.setRange(100, 5000)
        self.adv_frag.setSingleStep(50)
        self.adv_frag.setSuffix(" ms")
        form.addRow("MP4 fragment duration:", self.adv_frag)

        self.adv_tune = QtWidgets.QComboBox()
        self.adv_tune.addItems(["performance", "quality"])
        form.addRow("Encoder tune:", self.adv_tune)

        self.adv_ab = QtWidgets.QSpinBox()
        self.adv_ab.setRange(96, 320)
        self.adv_ab.setSingleStep(32)
        self.adv_ab.setSuffix(" kbps")
        form.addRow("Audio bitrate (audio-only):", self.adv_ab)

        self.adv_stream = QtWidgets.QComboBox()
        self.adv_stream.addItems(["live", "buffered"])
        form.addRow("Cast stream type:", self.adv_stream)

        self.adv_player = QtWidgets.QComboBox()
        for key, label in PLAYERS:
            self.adv_player.addItem(label, key)
        self.adv_player.setToolTip(
            "Web player: opens a small page on the TV (via DashCast) that keeps "
            "playback near the live edge. Screen mode only; no Pause.")
        form.addRow("TV player:", self.adv_player)
        self.adv_player.currentIndexChanged.connect(self._player_changed)
        self.adv_player.currentIndexChanged.connect(self._codec_changed)

        reset = QtWidgets.QPushButton("Reset to defaults")
        reset.clicked.connect(self._reset_advanced)
        form.addRow(reset)
        return w

    def _wrap(self, layout):
        w = QtWidgets.QWidget()
        w.setLayout(layout)
        return w

    def _mode_changed(self):
        screen = self.mode_screen.isChecked()
        self.monitor.setEnabled(screen)
        self.fps.setEnabled(screen)
        self._player_changed()

    def _player_changed(self, *_):
        """Grey out settings the chosen player ignores."""
        if not hasattr(self, "adv_stream"):
            return  # still building the UI
        screen = self.mode_screen.isChecked()
        web = screen and self.adv_player.currentData() == "web"
        self.adv_player.setEnabled(screen)        # the web player is screen-only
        self.adv_codec.setEnabled(screen)         # audio-only casts have no video
        self.adv_frag.setEnabled(not web)         # web: one fragment per frame
        self.adv_stream.setEnabled(not web)       # web: no stock receiver

    def _effective_codec(self):
        """The codec a screen cast will use with the current choices."""
        return resolve_codec(self.adv_codec.currentData(), self.adv_player.currentData() == "web")

    def _codec_changed(self, *_):
        """Keep the bitrate at the codec's default unless it was customised."""
        if not hasattr(self, "adv_player"):
            return  # still building the UI
        if self.adv_bitrate.value() in CODEC_BITRATE.values():
            self.adv_bitrate.setValue(CODEC_BITRATE[self._effective_codec()])

    def _bm_changed(self, bm=None):
        bm = bm or self.adv_bm.currentText()
        self.adv_bitrate.setEnabled(bm == "cbr")
        self.adv_quality.setEnabled(bm != "cbr")


    def _check_deps(self):
        missing = [t for t in ("gpu-screen-recorder", "ffmpeg", "pactl", "ip")
                   if not shutil.which(t)]
        if not (CATT and os.path.exists(CATT)):
            missing.append("catt")
        if missing:
            self.warning.setText("Missing: " + ", ".join(missing) +
                                 " — see the README to install dependencies.")
            self.warning.show()

    def _update_controls(self):
        idle = self.state == "idle"
        live = self.state in ("casting", "paused")
        self.start_btn.setEnabled(idle and not self.scanning)
        # The web player has no media controls to pause.
        self.pause_btn.setEnabled(live and not self.web)
        self.pause_btn.setText("Resume" if self.state == "paused" else "Pause")
        self.stop_btn.setEnabled(live)
        for w in (self.target, self.mode_screen, self.mode_audio, self.audio):
            w.setEnabled(idle)
        self.rescan_btn.setEnabled(idle and not self.scanning)
        self.monitor.setEnabled(idle and self.mode_screen.isChecked())
        self.fps.setEnabled(idle and self.mode_screen.isChecked())
        self.tabs.widget(1).setEnabled(idle)

    def _set_state(self, state):
        self.state = state
        self._update_controls()

    # ---------- settings ----------

    def _load_lists(self):
        for name, res in list_monitors():
            self.monitor.addItem(f"{name} ({res})", name)
        for gid, desc in list_audio():
            self.audio.addItem(desc, gid)
        lm = self.settings.value("monitor")
        if lm is not None and (i := self.monitor.findData(lm)) >= 0:
            self.monitor.setCurrentIndex(i)
        la = self.settings.value("audio")
        if la is not None and (i := self.audio.findData(la)) >= 0:
            self.audio.setCurrentIndex(i)
        if lf := self.settings.value("fps"):
            self.fps.setCurrentText(str(lf))
        if self.settings.value("mode") == "audio":
            self.mode_audio.setChecked(True)
        self._mode_changed()

    def _adv(self, key):
        return self.settings.value(key, ADV_DEFAULTS[key])

    def _load_advanced(self):
        # Set codec and player without the bitrate-follows-codec reaction, so
        # the saved bitrate is kept as it is.
        for combo, key in ((self.adv_codec, "adv/codec"), (self.adv_player, "adv/player")):
            combo.blockSignals(True)
            combo.setCurrentIndex(max(combo.findData(str(self._adv(key))), 0))
            combo.blockSignals(False)
        bitrate = int(self._adv("adv/bitrate"))
        if not self.settings.contains("adv/codec") and bitrate == CODEC_BITRATE["h264"]:
            # Saved by a version that only had H.264: use the default of the
            # codec now in use (too much for a TV decoding HEVC otherwise).
            bitrate = CODEC_BITRATE[self._effective_codec()]
        self.adv_bitrate.setValue(bitrate)
        self.adv_bm.setCurrentText(str(self._adv("adv/bm")))
        self.adv_quality.setCurrentText(str(self._adv("adv/quality")))
        self.adv_keyint.setValue(float(self._adv("adv/keyint")))
        self.adv_fm.setCurrentText(str(self._adv("adv/fm")))
        self.adv_frag.setValue(int(self._adv("adv/frag_ms")))
        self.adv_tune.setCurrentText(str(self._adv("adv/tune")))
        self.adv_ab.setValue(int(self._adv("adv/ab")))
        self.adv_stream.setCurrentText(str(self._adv("adv/stream_type")))
        self._player_changed()
        self._bm_changed()

    def _reset_advanced(self):
        for k in ADV_DEFAULTS:
            self.settings.remove(k)
        self._load_advanced()
        self.status.setText("Advanced settings reset to defaults.")


    def _save(self):
        self.settings.setValue("target_ip", self.receiver)
        self.settings.setValue("target_name", self.receiver_name)
        self.settings.remove("target")  # old (name, ip) format
        self.settings.setValue("monitor", self.monitor.currentData())
        self.settings.setValue("audio", self.audio.currentData())
        self.settings.setValue("fps", self.fps.currentText())
        self.settings.setValue("mode", "screen" if self.mode_screen.isChecked() else "audio")
        self.settings.setValue("adv/codec", self.adv_codec.currentData())
        self.settings.setValue("adv/bitrate", self.adv_bitrate.value())
        self.settings.setValue("adv/bm", self.adv_bm.currentText())
        self.settings.setValue("adv/quality", self.adv_quality.currentText())
        self.settings.setValue("adv/keyint", self.adv_keyint.value())
        self.settings.setValue("adv/fm", self.adv_fm.currentText())
        self.settings.setValue("adv/frag_ms", self.adv_frag.value())
        self.settings.setValue("adv/tune", self.adv_tune.currentText())
        self.settings.setValue("adv/ab", self.adv_ab.value())
        self.settings.setValue("adv/stream_type", self.adv_stream.currentText())
        self.settings.setValue("adv/player", self.adv_player.currentData())

    def _saved_target(self):
        """(ip, name) of the last target; reads the old [name, ip] format too."""
        ip, name = self.settings.value("target_ip"), self.settings.value("target_name")
        old = self.settings.value("target")
        if not ip and isinstance(old, (list, tuple)) and len(old) == 2:
            name, ip = old
        return ip, name

    # ---------- device scan ----------

    def rescan(self):
        if self.state != "idle" or self.scanning:
            return
        self.scanning = True
        self.status.setText("Scanning for cast devices…")
        self.target.clear()
        self._update_controls()
        self.scan_timer.start()
        self.scan.start(CATT, ["scan"])

    def _finish_scan(self):
        self.scan_timer.stop()
        self.scanning = False
        self._update_controls()

    def _scan_error(self, error):
        if self.closing or error != QtCore.QProcess.ProcessError.FailedToStart:
            return
        self._finish_scan()
        self.status.setText(f"Could not start device scan: {self.scan.errorString()}")

    def _scan_done(self, exit_code, exit_status):
        if self.closing:
            return
        self._finish_scan()
        if exit_code or exit_status != QtCore.QProcess.ExitStatus.NormalExit:
            self.status.setText("Device scan failed. Try Rescan.")
            return
        devs = parse_scan(bytes(self.scan.readAllStandardOutput()).decode(errors="replace"))
        for name, ip, model in devs:
            i = self.target.count()
            self.target.addItem(f"{name}  — {model}" if model else name, ip)
            self.target.setItemData(i, name, QtCore.Qt.ItemDataRole.UserRole + 1)
        if not devs:
            self.status.setText("No cast devices found. Try Rescan.")
            return
        ip, name = self._saved_target()
        # Match by IP first; fall back to the name if DHCP gave it a new IP.
        i = self.target.findData(ip) if ip else -1
        if i < 0 and name:
            i = self.target.findData(name, QtCore.Qt.ItemDataRole.UserRole + 1)
        if i >= 0:
            self.target.setCurrentIndex(i)
        self.status.setText(f"Found {len(devs)} device(s). Ready.")

    # ---------- receiver commands (async) ----------

    def _catt(self, receiver, args, done, retry=True):
        """Run `catt -d receiver args...` without blocking; done(ok, message)."""
        proc = QtCore.QProcess(self)
        timer = QtCore.QTimer(self, singleShot=True, interval=CATT_TIMEOUT_MS)
        action = args[0]
        finished = False
        timed_out = False

        def finish(ok, message):
            nonlocal finished
            if finished:
                return
            finished = True
            timer.stop()
            timer.deleteLater()
            proc.deleteLater()
            if not ok and retry and "No device found" in message:
                # The receiver sometimes misses the first connection attempt.
                self._catt(receiver, args, done, retry=False)
            else:
                done(ok, message)
            self.pending.discard(proc)
            if self.closing and not self.pending:
                QtWidgets.QApplication.quit()

        def on_finished(code, status):
            out = bytes(proc.readAllStandardOutput()).decode(errors="replace").strip()
            err = bytes(proc.readAllStandardError()).decode(errors="replace").strip()
            if timed_out:
                finish(False, f"Receiver {action} timed out")
            elif code == 0 and status == QtCore.QProcess.ExitStatus.NormalExit:
                finish(True, out)
            else:
                finish(False, f"Receiver {action} failed: {err or out or f'exit code {code}'}")

        def on_error(error):
            if error == QtCore.QProcess.ProcessError.FailedToStart:
                finish(False, f"Could not run catt: {proc.errorString()}")

        def on_timeout():
            # Kill first; finished then fires and reports the timeout, so the
            # QProcess is never deleted while still running.
            nonlocal timed_out
            timed_out = True
            proc.kill()

        proc.finished.connect(on_finished)
        proc.errorOccurred.connect(on_error)
        timer.timeout.connect(on_timeout)
        self.pending.add(proc)
        timer.start()
        proc.start(CATT, ["-d", receiver, *args])

    # ---------- stream server ----------

    def _watch_server(self):
        self.events = b""
        self.last_error = ""
        self.notifier = QtCore.QSocketNotifier(
            self.server.stdout.fileno(), QtCore.QSocketNotifier.Type.Read, self)
        self.notifier.activated.connect(self._server_output)

    def _server_output(self):
        try:
            data = os.read(self.server.stdout.fileno(), 4096)
        except OSError:
            data = b""
        if not data:
            self._server_gone()
            return
        self.events += data
        *lines, self.events = self.events.split(b"\n")
        for line in lines:
            event = line.decode(errors="replace").strip()
            if event.startswith("error "):
                self.last_error = event[6:]
                self.status.setText(self.last_error)
            elif event.startswith("notice "):
                self.notice = event[7:]
                if self.state == "casting":
                    self.status.setText(self.notice)
            elif self.web and not self.web_started and player_playing(event):
                self.web_started = True
                self.web_timer.stop()
                if self.state == "casting":
                    self.status.setText(self.last_error or " ".join(filter(None, (
                        f"Casting {self.cast_what} to {self.receiver_name}.", self.notice))))

    def _web_start_timeout(self):
        if self.web and not self.web_started and self.state == "casting":
            self.stop(f"{self.receiver_name} did not start the web player within "
                      f"{WEB_START_TIMEOUT} s (DashCast may have failed). "
                      "Try Advanced → Video codec → H.264, or TV player → Stock media player.")

    def _server_gone(self):
        """The stream server exited on its own (crash or capture failure)."""
        receiver = self.receiver
        self._reset_cast()
        self.status.setText(" ".join(filter(None, ("The stream stopped unexpectedly.", self.last_error))))
        if receiver:
            self._catt(receiver, ["stop"], lambda ok, msg: None)

    def _close_stream(self):
        if self.notifier is not None:
            self.notifier.setEnabled(False)
            self.notifier.deleteLater()
            self.notifier = None
        if self.server is not None:
            stop_stream(self.server)
            self.server = None

    # ---------- casting ----------

    def start(self):
        if self.state != "idle":
            return
        ip = self.target.currentData()
        if not ip:
            self.status.setText("Pick a target device first.")
            return
        name = self.target.itemData(self.target.currentIndex(), QtCore.Qt.ItemDataRole.UserRole + 1) or ip
        host_ip = local_ip_for(ip)
        if not host_ip:
            self.status.setText(f"No IPv4 route to {name}.")
            return
        # Let the server choose and reserve an available port in a single bind.
        port = "0"

        if self.mode_screen.isChecked():
            monitor = self.monitor.currentData()
            if not monitor:
                self.status.setText("No monitor available for screen capture.")
                return
            script, mode = SCREEN_SERVER, "screen"
            args = [
                monitor, port, self.audio.currentData(), self.fps.currentText(),
                "--codec", self._effective_codec(),
                "--bitrate", str(self.adv_bitrate.value()),
                "--bm", self.adv_bm.currentText(),
                "--quality", self.adv_quality.currentText(),
                "--keyint", str(self.adv_keyint.value()),
                "--fm", self.adv_fm.currentText(),
                "--frag-ms", str(self.adv_frag.value()),
                "--tune", self.adv_tune.currentText(),
            ]
            web = self.adv_player.currentData() == "web"
            if web:
                args.append("--web")
            what = f"{monitor} + audio"
        else:
            gid = self.audio.currentData()
            src = {"default_output": default_sink_monitor(),
                   "default_input": "@DEFAULT_SOURCE@"}.get(gid, gid)
            script, mode = AUDIO_SERVER, "audio"
            args = [src, port, "--ab", str(self.adv_ab.value())]
            web = False  # the web player is screen-only
            what = "audio"

        try:
            self.server, url = launch_stream(script, args, host_ip, ip, mode, web=web)
        except (OSError, RuntimeError) as exc:
            self.server = None
            self.status.setText(f"Could not start casting: {exc}")
            return
        self._watch_server()
        self.current_url, self.receiver, self.receiver_name = url, ip, name
        self.web = web
        self.web_started = False
        self.notice = ""
        if web:
            what += " (low-latency web player)"
        self.cast_what = what
        self._save()
        self._set_state("busy")
        self.status.setText(f"Connecting to {name}…")

        def started(ok, message):
            if self.server is None or self.closing:
                return  # the stream already ended / the window is closing
            if not ok:
                # A capture error from the server is the root cause; show it first.
                cause = " ".join(filter(None, (self.last_error, message)))
                self._reset_cast()
                self.status.setText(f"Could not start casting: {cause}")
                return
            self._set_state("casting")
            if web and not self.web_started:
                # DashCast accepted the page; wait for it to report frames.
                self.web_timer.start()
                self.status.setText(self.last_error or f"Opening the web player on {name}…")
                return
            self.status.setText(self.last_error or " ".join(filter(None, (
                f"Casting {what} to {name}. (give it a few seconds)", self.notice))))

        self._catt(ip, cast_command(url, self.adv_stream.currentText(), web), started)

    def pause_toggle(self):
        if self.state == "casting":
            self._set_state("busy")

            def paused(ok, message):
                if self.state != "busy" or self.server is None:
                    return
                self._set_state("paused" if ok else "casting")
                self.status.setText("Paused on the TV. Resume rejoins the live desktop."
                                    if ok else message)

            self._catt(self.receiver, ["pause"], paused)
        elif self.state == "paused":
            self._set_state("busy")
            self.status.setText("Resuming…")
            self._catt(self.receiver, ["stop"], self._resume_recast)

    def _resume_recast(self, ok, message):
        # Recast to rejoin the live edge instead of resuming the frozen buffer.
        if self.state != "busy" or self.server is None:
            return
        if not ok:
            self._set_state("paused")
            self.status.setText(message)
            return

        def recast():
            if self.state != "busy" or self.server is None:
                return
            self._catt(self.receiver, ["cast", "--stream-type",
                                       self.adv_stream.currentText(), self.current_url], resumed)

        def resumed(ok, message):
            if self.state != "busy" or self.server is None:
                return
            if not ok:
                self._reset_cast()
                self.status.setText(f"Could not resume casting: {message}")
                return
            self._set_state("casting")
            self.status.setText("Resuming at the live desktop… (a few seconds)")

        QtCore.QTimer.singleShot(800, recast)

    def _reset_cast(self):
        self.web = False
        self.web_started = False
        self.web_timer.stop()
        self._close_stream()
        self.current_url = None
        self.receiver = None
        self._set_state("idle")

    def stop(self, reason=None):
        receiver = self.receiver
        self._reset_cast()
        if not receiver:
            self.status.setText(reason or "Stopped.")
            return
        # Stay busy until the TV confirms, so a quick re-Start isn't stopped by it.
        self._set_state("busy")
        self.status.setText("Stopping…")

        def stopped(ok, message):
            self._set_state("idle")
            self.status.setText(reason or ("Stopped." if ok else f"Local stream stopped. {message}"))

        self._catt(receiver, ["stop"], stopped)

    def closeEvent(self, e):
        if self.closing:
            e.accept()
            return
        self.closing = True
        self.scan_timer.stop()
        if self.scan.state() != QtCore.QProcess.ProcessState.NotRunning:
            self.scan.kill()
            self.scan.waitForFinished()
        if self.receiver:
            self.stop()  # stops the local stream now, tells the TV in the background
        self._close_stream()
        if self.pending:
            # Finish talking to the TV out of sight; _catt quits when done.
            self.hide()
            e.ignore()
            return
        e.accept()
        QtWidgets.QApplication.quit()


def main():
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("Cast to TV")
    # closeEvent quits explicitly (possibly after telling the TV to stop).
    app.setQuitOnLastWindowClosed(False)
    w = CastApp()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
