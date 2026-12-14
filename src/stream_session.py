"""Shared backend for Cast to TV.

- Device discovery helpers (catt scan parsing, routes, monitors, audio).
- The stream server that supervises one capture pipeline per receiver request.
- The CLI entry points behind cast-screen, cast-audio and cast-pause:
      python3 stream_session.py screen|audio|pause
"""
import argparse
import hmac
import http.server
import os
import re
import secrets
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from ipaddress import IPv4Address
from pathlib import Path

# mode -> (URL file name, Content-Type)
STREAM_FILES = {"screen": ("screen.mp4", "video/mp4"), "audio": ("audio.mp3", "audio/mpeg")}
# The per-session token travels in the environment so it is not visible in `ps`.
TOKEN_ENV = "CAST_STREAM_TOKEN"
# One receiver briefly overlaps its probe and playback requests.
MAX_CAPTURES = 2


# ---------------------------------------------------------------- helpers

def find_catt():
    """catt: prefer PATH, fall back to a pipx install."""
    return shutil.which("catt") or os.path.expanduser("~/.local/bin/catt")


def run_quiet(cmd, timeout=15):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def is_ipv4(value):
    try:
        IPv4Address(value.strip())
        return True
    except ValueError:
        return False


def parse_scan(text):
    """Parse `catt scan` output ("IP - Name - Model") into (name, ip, model)."""
    devices = []
    for line in text.splitlines():
        parts = line.strip().split(" - ", 2)
        if len(parts) < 2 or not is_ipv4(parts[0]):
            continue
        ip, name, *model = parts
        devices.append((name.strip(), str(IPv4Address(ip.strip())), model[0].strip() if model else ""))
    return devices


def select_device(devices, wanted=None):
    """Pick a device by exact IP or exact (case-insensitive) name; else the first."""
    if not wanted:
        return devices[0] if devices else None
    wanted = wanted.strip()
    for device in devices:
        if device[1] == wanted or device[0].casefold() == wanted.casefold():
            return device
    return None


def resolve_device(catt, wanted=None):
    """Return (name, ip) for CAST_DEVICE (a name or an IP), scanning if needed."""
    if wanted and is_ipv4(wanted):
        return wanted.strip(), str(IPv4Address(wanted.strip()))
    devices = parse_scan(run_quiet([catt, "scan"], timeout=40))
    device = select_device(devices, wanted)
    if device:
        return device[0], device[1]
    if wanted:
        found = ", ".join(f'"{d[0]}" ({d[1]})' for d in devices) or "none"
        raise RuntimeError(f'Cast device "{wanted}" not found. Devices found: {found}.')
    raise RuntimeError("No cast device found (set CAST_DEVICE, or check the network/firewall).")


def local_ip_for(device_ip):
    """Source IP the host uses to reach the target — correct even with a VPN."""
    match = re.search(r"\bsrc (\S+)", run_quiet(["ip", "-4", "route", "get", device_ip]))
    return match.group(1) if match else None


def default_sink_monitor():
    """PulseAudio/PipeWire source that carries the default output's audio."""
    sink = run_quiet(["pactl", "get-default-sink"]).strip()
    return f"{sink}.monitor" if sink else "@DEFAULT_MONITOR@"


def list_monitors():
    """[(name, "WxH")] from gpu-screen-recorder."""
    monitors = []
    for line in run_quiet(["gpu-screen-recorder", "--list-monitors"]).splitlines():
        if "|" in line:
            name, res = line.split("|", 1)
            monitors.append((name.strip(), res.strip()))
    return monitors


def largest_monitor(monitors):
    """Largest-area monitor (avoids picking a tiny secondary display)."""
    def area(item):
        match = re.match(r"(\d+)x(\d+)", item[1])
        return int(match[1]) * int(match[2]) if match else 0
    return max(monitors, key=area)[0] if monitors else None


def list_audio():
    """[(gpu-screen-recorder audio id, description)]."""
    devices = []
    for line in run_quiet(["gpu-screen-recorder", "--list-audio-devices"]).splitlines():
        if "|" in line:
            gid, desc = line.split("|", 1)
            devices.append((gid.strip(), desc.strip()))
    return devices or [("default_output", "Default output")]


def parse_info(text):
    """`catt info` prints "key: value" lines."""
    info = {}
    for line in text.splitlines():
        key, sep, value = line.partition(": ")
        if sep:
            info[key.strip()] = value.strip()
    return info


# ---------------------------------------------------------------- processes

def session_dir():
    """Private per-user directory listing the streams this machine is serving
    (the URLs contain the session token, so it is mode 0700)."""
    path = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()) / f"cast-to-tv-{os.getuid()}"
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def register_session(process, url):
    fd = os.open(session_dir() / f"{process.pid}.url", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as file:
        file.write(url)


def unregister_session(process):
    (session_dir() / f"{process.pid}.url").unlink(missing_ok=True)


def active_session_urls():
    """URLs of streams a live Cast to TV server on this machine is serving.
    Entries of servers that are gone (crashed, PID reused) are removed."""
    urls = set()
    for entry in session_dir().glob("*.url"):
        try:
            cmdline = Path(f"/proc/{int(entry.stem)}/cmdline").read_bytes()
        except (ValueError, OSError):
            cmdline = b""
        if b"_server.py" in cmdline:
            try:
                urls.add(entry.read_text().strip())
            except OSError:
                pass  # the session ended while we were looking
        else:
            entry.unlink(missing_ok=True)
    return urls


def stop_processes(processes, timeout=1, group=False):
    """Terminate, wait, then SIGKILL. group=True kills a session leader's whole
    process group, so its capture children cannot be left behind."""
    for process in processes:
        if process.poll() is None:
            process.terminate()
    deadline = time.monotonic() + timeout
    for process in processes:
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            if group:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    process.kill()
            else:
                process.kill()
            process.wait()


class Capture:
    """One capture pipeline serving one HTTP request."""

    def __init__(self):
        self.lock = threading.Lock()
        self.processes = []
        self.logs = []
        self.stopped = False
        self.evicted = False

    def start(self, commands):
        with self.lock:
            if self.stopped:
                return None
            for command in commands:
                previous = self.processes[-1].stdout if self.processes else None
                log = tempfile.TemporaryFile()
                self.logs.append(log)
                process = subprocess.Popen(
                    command, stdin=previous or subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=log,
                )
                self.processes.append(process)
                if previous is not None:
                    previous.close()
            return self.processes[-1].stdout

    def stop(self):
        with self.lock:
            self.stopped = True
            processes = list(self.processes)
        stop_processes(processes)

    def error_text(self):
        """Last stderr line of the first process that failed (or any process)."""
        for process in self.processes:
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        lines = []
        for process, log in zip(self.processes, self.logs):
            log.seek(0, os.SEEK_END)
            log.seek(max(0, log.tell() - 4096))
            tail = [l.strip() for l in log.read().decode(errors="replace").splitlines() if l.strip()]
            name = os.path.basename(process.args[0])
            # Prefer the last line that says "error" over trailing detail
            # (gpu-screen-recorder lists the valid monitors after its error).
            errors = [l for l in tail if "error" in l.lower()]
            if tail:
                lines.append((process.returncode not in (0, None), f"{name}: {(errors or tail)[-1]}"))
            elif process.returncode not in (0, None):
                lines.append((True, f"{name} exited with code {process.returncode}"))
        lines.sort(key=lambda item: not item[0])
        return lines[0][1] if lines else "capture produced no data"

    def close(self):
        for process in self.processes:
            if process.stdout:
                process.stdout.close()
        for log in self.logs:
            log.close()


class StreamServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, bind, port, receiver, token, mode, commands, page=None, fallback=None):
        # catt's local media probe also needs access to the tokenized URL.
        self.allowed_clients = {receiver, bind}
        filename, self.content_type = STREAM_FILES[mode]
        self.stream_path = f"/{token}/{filename}".encode("ascii")
        # Web-player mode: the player page itself, served at /<token>/.
        self.page = page
        self.page_path = f"/{token}/".encode("ascii")
        self.commands = commands
        # H.264 commands used instead of the main (HEVC) ones when the web
        # player asks for <stream>?fallback=h264 because the TV can't decode
        # HEVC, or when the HEVC capture fails to start on this PC.
        self.fallback = fallback
        self.use_fallback = False  # set once H.264 was needed; sticks for later requests
        self.lock = threading.Lock()
        self.emit_lock = threading.Lock()
        self.captures = {}  # handler -> Capture, oldest first
        self.closing = False
        super().__init__((bind, port), StreamHandler)

    def verify_request(self, request, client_address):
        return client_address[0] in self.allowed_clients

    def emit(self, line):
        """Report an event line to the launcher (first line is the port)."""
        with self.emit_lock:
            try:
                print(line.replace("\n", " "), flush=True)
            except (OSError, ValueError):
                pass  # the launcher is gone; the parent watchdog shuts us down

    def start_capture(self, handler, commands=None):
        """Return (capture, output) or (None, None) when shutting down."""
        evicted = []
        capture = Capture()
        with self.lock:
            if self.closing:
                return None, None
            # A paused receiver can keep a stale connection open; the newest
            # request (resume / re-cast) wins over the oldest one.
            while len(self.captures) >= MAX_CAPTURES:
                oldest = next(iter(self.captures))
                old = self.captures.pop(oldest)
                old.evicted = True
                evicted.append(old)
            self.captures[handler] = capture
        for old in evicted:
            old.stop()
        try:
            output = capture.start(commands or self.commands)
        except OSError:
            self.finish_capture(handler, capture)
            raise
        return (capture, output) if output is not None else (None, None)

    def finish_capture(self, handler, capture):
        with self.lock:
            if self.captures.get(handler) is capture:
                del self.captures[handler]
        capture.stop()
        capture.close()

    def stop_captures(self):
        with self.lock:
            self.closing = True
            captures = list(self.captures.values())
            self.captures.clear()
        for capture in captures:
            capture.stop()


class StreamHandler(http.server.BaseHTTPRequestHandler):
    # Also bounds how long a write to a stalled (paused) receiver may block.
    timeout = 10

    def authorize(self):
        path = self.path.split("?", 1)[0].encode("utf-8", "replace")
        if hmac.compare_digest(path, self.server.stream_path):
            return True
        self.send_error(404)
        return False

    def serve_page(self, body=True):
        """Answer a request for the web-player page; False if it isn't one."""
        # The page may carry tuning parameters (?debug=1, ?target=0.5 ...).
        path = self.path.split("?", 1)[0].encode("utf-8", "replace")
        if self.server.page is None or not hmac.compare_digest(path, self.server.page_path):
            return False
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(self.server.page)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(self.server.page)
        return True

    def send_stream_headers(self):
        self.send_response(200)
        self.send_header("Content-Type", self.server.content_type)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_HEAD(self):
        if self.serve_page(body=False):
            return
        if self.authorize():
            self.send_stream_headers()

    def player_stats(self):
        """Web player playback report (/<token>/stats?...): emit it, answer 204."""
        prefix = self.server.page_path + b"stats?"
        path = self.path.encode("utf-8", "replace")
        if self.server.page is None or not hmac.compare_digest(
                path[:len(prefix)], prefix):
            return False
        query = urllib.parse.unquote(path[len(prefix):len(prefix) + 400].decode("ascii", "replace"))
        self.server.emit("player " + "".join(c for c in query if c.isprintable()))
        self.send_response(204)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        return True

    def do_GET(self):
        if self.serve_page() or self.player_stats():
            return
        if not self.authorize():
            return
        server = self.server
        fallback = server.fallback
        query = urllib.parse.parse_qs(self.path.partition("?")[2])
        if fallback and query.get("fallback") == ["h264"] and not server.use_fallback:
            server.use_fallback = True
            server.emit("notice The TV can't play HEVC; streaming H.264 instead.")
        commands = fallback if fallback and server.use_fallback else server.commands
        while True:
            try:
                capture, output = server.start_capture(self, commands)
            except OSError as exc:
                server.emit(f"error Could not start capture: {exc}")
                self.send_error(502, "Could not start capture")
                return
            if capture is None:
                self.send_error(503, "Server shutting down")
                return
            # Wait for real data before answering, so a capture that dies at
            # startup becomes an HTTP error and a visible message, not a
            # silent empty 200 stream.
            try:
                chunk = output.read1(16384)
            except (ConnectionError, TimeoutError):
                chunk = b""
            if chunk or capture.evicted or server.closing:
                break
            if fallback and commands is not fallback:
                # This PC couldn't encode HEVC (e.g. no hardware support):
                # retry with H.264, and keep using it for later requests.
                reason = capture.error_text()
                server.finish_capture(self, capture)
                server.use_fallback = True
                server.emit(f"notice Couldn't encode HEVC on this PC ({reason}); "
                            "streaming H.264 instead.")
                commands = fallback
                continue
            server.emit(f"error Capture failed: {capture.error_text()}")
            break
        try:
            if not chunk:
                self.send_error(502, "Capture failed")
                return
            self.send_stream_headers()
            while chunk:
                self.wfile.write(chunk)
                chunk = output.read1(16384)
            if not (capture.evicted or self.server.closing):
                self.server.emit(f"error Capture stopped: {capture.error_text()}")
        except (ConnectionError, TimeoutError):
            pass
        finally:
            self.server.finish_capture(self, capture)

    def log_message(self, *_args):
        pass


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def add_stream_options(parser):
    parser.add_argument("--bind", required=True, help="local IPv4 address")
    parser.add_argument("--receiver", required=True, help="receiver IPv4 address")


def serve_stream(args, mode, commands, page=None, fallback=None):
    """Entry point of screen_server.py / audio_server.py."""
    token = os.environ.pop(TOKEN_ENV, "")
    if not token:
        sys.exit(f"{TOKEN_ENV} is not set (start this through cast-to-tv)")
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    parent = os.getppid()
    stopped = threading.Event()
    with StreamServer(args.bind, args.port, args.receiver, token, mode, commands, page, fallback) as server:
        def watch_parent():
            # If the GUI/CLI that launched us dies without stopping us (crash,
            # SIGKILL, logout), stop streaming the screen instead of running on.
            while not stopped.wait(1):
                if os.getppid() != parent:
                    server.shutdown()
                    return
        threading.Thread(target=watch_parent, daemon=True).start()
        try:
            # The launcher reads this only after this exact server binds and listens.
            server.emit(str(server.server_port))
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stopped.set()
            server.stop_captures()


def launch_stream(script, arguments, host, receiver, mode, web=False):
    """Start a stream server; return (process, url). process.stdout stays open
    (unbuffered) and carries "error ..." event lines; EOF means it exited.
    web=True returns the URL of the web-player page instead of the stream."""
    token = secrets.token_urlsafe(24)
    command = [sys.executable, str(script), *arguments, "--bind", host, "--receiver", receiver]
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, bufsize=0, start_new_session=True,
        env={**os.environ, TOKEN_ENV: token},
    )
    try:
        readable, _, _ = select.select([process.stdout], [], [], 5)
        if not readable:
            raise RuntimeError("Stream server did not become ready")
        port = process.stdout.readline().strip()
        if not port.isdigit() or process.poll() is not None:
            raise RuntimeError("Stream server could not start (check the address and port)")
        url = f"http://{host}:{int(port)}/{token}/" + ("" if web else STREAM_FILES[mode][0])
        register_session(process, url)
        return process, url
    except BaseException:
        stop_stream(process)
        raise


def stop_stream(process):
    unregister_session(process)
    stop_processes([process], timeout=3, group=True)
    if process.stdout:
        process.stdout.close()


def receiver_command(catt, receiver, *args, timeout=12):
    """Run `catt -d receiver ...`; returns stdout. Retries once on a failed
    device connection (the receiver sometimes misses the first request)."""
    action = args[0]
    for attempt in range(2):
        try:
            result = subprocess.run(
                [catt, "-d", receiver, *args], capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Receiver {action} timed out") from exc
        except OSError as exc:
            raise RuntimeError(f"Could not run catt: {exc}") from exc
        if not result.returncode:
            return result.stdout
        detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
        if attempt or "No device found" not in detail:
            raise RuntimeError(f"Receiver {action} failed: {detail}")
    raise AssertionError("unreachable")


# ---------------------------------------------------------------- CLI

# The highest CBR bitrate (kbps) per codec that a Google TV's web player
# decoded without dropping frames; HEVC costs the TV more to decode.
CODEC_BITRATE = {"hevc": 13000, "h264": 16000}
# "auto": HEVC with the web player, which falls back to H.264 by itself if
# the TV can't decode it; H.264 with the stock player, which can't (many
# older Chromecasts have no HEVC decoder).
DEFAULT_CODEC = "auto"
CODEC_CHOICES = ("auto", *CODEC_BITRATE)


def resolve_codec(codec, web):
    """The codec actually used for a cast."""
    return ("hevc" if web else "h264") if codec == "auto" else codec

# How long the TV may take to load the web player and show the first frames.
WEB_START_TIMEOUT = 30


def player_playing(event):
    """True if a web player report ("player paused=false&frames=...") shows
    the TV is playing: not paused, and it has decoded frames (or, where the
    browser doesn't count frames, playback time has advanced). Merely having
    enough data to play (readyState) is not proof."""
    if not event.startswith("player "):
        return False
    report = urllib.parse.parse_qs(event[7:])
    value = lambda key: report.get(key, [""])[0]
    if value("paused") != "false":
        return False
    if value("frames").isdigit():
        return int(value("frames")) > 0
    try:
        return float(value("time")) > 0
    except ValueError:
        return False


def cast_command(url, stream_type="live", web=False):
    """catt arguments that start playback: the stock media receiver, or the
    low-latency web player opened through DashCast."""
    return ["cast_site", url] if web else ["cast", "--stream-type", stream_type, url]


def run_cast(catt, receiver, name, mode, arguments, stream_type="live", web=False, script=None):
    """Serve, cast, and report until Ctrl+C or the stream ends."""
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    host = local_ip_for(receiver)
    if not host:
        print(f"No IPv4 route to {name} ({receiver}).", file=sys.stderr)
        return 1
    script = script or Path(__file__).with_name(f"{mode}_server.py")
    process = None
    casting = False
    status = 0
    debug = os.environ.get("CAST_DEBUG") == "1"
    try:
        process, url = launch_stream(script, arguments, host, receiver, mode, web=web)
        receiver_command(catt, receiver, *cast_command(url, stream_type, web))
        casting = True

        def report(event):
            if event.startswith("error "):
                print(event[6:], file=sys.stderr, flush=True)
            elif event.startswith("notice "):
                print(event[7:], flush=True)
            elif event.startswith("player ") and debug:
                print(event, file=sys.stderr, flush=True)

        if web:
            # catt only says DashCast accepted the URL; wait until the page
            # on the TV reports decoded frames before claiming success.
            print(f"Opening the web player on {name}…", flush=True)
            deadline = time.monotonic() + WEB_START_TIMEOUT
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([process.stdout], [], [], left)[0]:
                    raise RuntimeError(
                        f"{name} did not start the web player within {WEB_START_TIMEOUT} s "
                        "(DashCast may have failed); try CAST_CODEC=h264 or CAST_PLAYER=media.")
                line = process.stdout.readline()
                if not line:
                    break  # the server exited: reported below
                event = line.decode(errors="replace").strip()
                report(event)
                if player_playing(event):
                    break
        if process.poll() is None:
            player = " with the low-latency web player" if web else ""
            print(f"Casting to {name}{player}. Ctrl+C to stop.", flush=True)
        while line := process.stdout.readline():
            report(line.decode(errors="replace").strip())
        process.wait()
        raise RuntimeError("Stream server exited unexpectedly")
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
        status = 1
    finally:
        # A second interrupt must not interrupt the cleanup of this session.
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        if process is not None:
            stop_stream(process)
        if casting:
            try:
                receiver_command(catt, receiver, "stop")
            except RuntimeError as exc:
                print(exc, file=sys.stderr)
                status = 1
    return status


def video_settings(env, web=False):
    """(codec, bitrate kbps) for cast-screen from CAST_CODEC / CAST_BITRATE."""
    codec = (env.get("CAST_CODEC") or DEFAULT_CODEC).lower()
    if codec not in CODEC_CHOICES:
        raise RuntimeError("CAST_CODEC must be auto, hevc or h264.")
    codec = resolve_codec(codec, web)
    return codec, env.get("CAST_BITRATE") or str(CODEC_BITRATE[codec])


def cli_cast(mode, env=os.environ):
    catt = find_catt()
    name, ip = resolve_device(catt, env.get("CAST_DEVICE"))
    port = env.get("CAST_PORT") or "0"
    player = (env.get("CAST_PLAYER") or "media").lower()
    if player not in ("media", "web"):
        raise RuntimeError("CAST_PLAYER must be media or web.")
    web = player == "web"
    if web and mode != "screen":
        raise RuntimeError("CAST_PLAYER=web is only available for cast-screen.")
    if mode == "screen":
        monitor = env.get("CAST_MONITOR") or largest_monitor(list_monitors())
        if not monitor:
            raise RuntimeError("No monitor available (set CAST_MONITOR).")
        codec, bitrate = video_settings(env, web)
        arguments = [monitor, port, env.get("CAST_AUDIO") or "default_output",
                     env.get("CAST_FPS") or "30", "--codec", codec, "--bitrate", bitrate]
        if env.get("CAST_RANGE"):
            arguments += ["--cr", env["CAST_RANGE"]]
        if web:
            arguments.append("--web")
    else:
        arguments = [env.get("CAST_AUDIO") or default_sink_monitor(), port]
    return run_cast(catt, ip, name, mode, arguments, web=web)


def cli_pause(env=os.environ):
    """Pause: freeze the TV now. Resume: re-cast our live stream so it rejoins
    the live desktop instead of playing a stale buffer. Only a stream a live
    Cast to TV server on this machine is serving counts as ours; anything else
    (YouTube, Plex, another PC's cast...) is simply resumed, never re-cast."""
    catt = find_catt()
    name, ip = resolve_device(catt, env.get("CAST_DEVICE"))
    info = parse_info(receiver_command(catt, ip, "info"))
    state = info.get("player_state", "")
    content = info.get("content_id", "")
    if state in ("PLAYING", "BUFFERING"):
        receiver_command(catt, ip, "pause")
        print(f"Paused on {name}.")
    elif state == "PAUSED" and content in active_session_urls():
        receiver_command(catt, ip, "stop")
        time.sleep(1)
        receiver_command(catt, ip, "cast", "--stream-type", "live", content)
        print(f"Resumed the live stream on {name}.")
    elif state == "PAUSED":
        receiver_command(catt, ip, "play")
        print(f"Resumed on {name}.")
    else:
        raise RuntimeError(f"Nothing casting on {name} (state: {state or 'idle'}).")
    return 0


CLI_HELP = {
    "screen": ("cast-screen", "Cast a monitor + system audio to a Chromecast. Ctrl+C stops.",
               "environment: CAST_DEVICE (name or IP; default first device), CAST_MONITOR "
               "(default largest), CAST_AUDIO (default default_output), CAST_FPS=30, "
               "CAST_CODEC=auto (hevc with the web player, else h264; or hevc/h264), "
               "CAST_BITRATE=13000 for hevc / 16000 for h264 (kbps), CAST_PORT=0 (any free port), CAST_PLAYER=media "
               "(or web: low-latency player), CAST_DEBUG=1 (print web player stats), CAST_RANGE=limited|full"),
    "audio": ("cast-audio", "Cast system audio to a Chromecast. Ctrl+C stops.",
              "environment: CAST_DEVICE (name or IP; default first device), CAST_AUDIO "
              "(PulseAudio source; default the default output's monitor), CAST_PORT=0"),
    "pause": ("cast-pause", "Pause, or resume at the live desktop, the cast on a Chromecast.",
              "environment: CAST_DEVICE (name or IP; default first device)"),
}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Cast to TV command line")
    commands = parser.add_subparsers(dest="command", required=True)
    for command, (prog, description, epilog) in CLI_HELP.items():
        # No options: anything else (a typo, --foo) is an error, never a cast.
        commands.add_parser(command, prog=prog, description=description, epilog=epilog)
    args = parser.parse_args(argv)
    try:
        return cli_pause() if args.command == "pause" else cli_cast(args.command)
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
