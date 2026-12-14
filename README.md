# Cast to TV

Cast a monitor (screen + audio) or just system audio from a Linux desktop to a
Chromecast / Google TV / Chromecast-built-in TV. Qt GUI plus CLI commands.

Built for Wayland + NVIDIA (uses `gpu-screen-recorder` for capture), works on
X11 too. The app's default web player is about 1 s behind the desktop (the
stock Chromecast player, ~2–3 s, is still available), so it's for **watching**,
not real-time/interactive use or gaming.

## How it works

`gpu-screen-recorder` captures the screen (hardware-encoded HEVC, or H.264) plus audio →
`ffmpeg` remuxes to live fragmented MP4 (or MP3 for audio-only) → a tiny HTTP
server serves it → [`catt`](https://github.com/skorokithakis/catt) tells the
Chromecast to play it as a **live** stream.

## Dependencies

- `python` (3.10+), `python-pyqt6`
- `ffmpeg`, `gpu-screen-recorder`, `catt`
- `libpulse` (`pactl`), `iproute2` (`ip`)

On Arch/CachyOS: `python-pyqt6`, `ffmpeg` are in the repos;
`gpu-screen-recorder` and `catt` are in the AUR
(`paru -S gpu-screen-recorder catt`), or install `catt` with `pipx install catt`.

## Install

### Arch / CachyOS (recommended)

```bash
paru -S gpu-screen-recorder catt      # AUR deps
makepkg -si                           # builds & installs this package
```

### Any distro (per-user, ~/.local)

```bash
./install.sh
```

## Usage

- Launch **Cast to TV** from your app menu, or run `cast-to-tv`.
- Pick a **target device**, **mode** (Screen+Audio / Audio only), **monitor**,
  and **audio output**, then **Start**. It remembers your last choices.
- The **Advanced tab** exposes the encoder/stream knobs: video codec (Auto,
  HEVC or H.264; changing codec or player moves the bitrate to that codec's
  default unless you set your own), bitrate & bitrate
  mode (CBR/QP/VBR), quality preset, keyframe interval, frame-rate mode,
  MP4 fragment duration, encoder tune, audio bitrate, and cast stream type
  (live/buffered), plus the TV player. Defaults are the lowest-stable-latency
  config (~1 s with the web player, ~2–3 s with the stock player); settings the
  chosen player ignores are greyed out;
  "Reset to defaults" restores them. Note: steadier streams buffer less —
  overly aggressive values can *increase* latency.

- **Pause** freezes the TV instantly; **Resume** re-casts the stream so it
  rejoins the live desktop (a few seconds to rebuffer) instead of playing
  the stale frozen buffer.
- If capture fails (e.g. a monitor was unplugged), the error is shown in the
  window instead of the TV silently getting an empty stream.

### CLI

```bash
cast-screen                 # largest monitor + audio to the first cast device
CAST_DEVICE="My TV" CAST_MONITOR=DP-2 CAST_FPS=30 CAST_BITRATE=13000 cast-screen
cast-audio                  # system audio to the first cast device
cast-pause                  # pause / resume (bind it to a hotkey)
```

Environment variables:

| Variable | Used by | Meaning (default) |
|---|---|---|
| `CAST_DEVICE` | all | device name (exact, case-insensitive) or IP (first device found) |
| `CAST_MONITOR` | cast-screen | monitor name, see `gpu-screen-recorder --list-monitors` (largest) |
| `CAST_FPS` | cast-screen | frame rate (30) |
| `CAST_CODEC` | cast-screen | `auto` (default: HEVC with the web player, H.264 with the stock player), `hevc` or `h264` |
| `CAST_BITRATE` | cast-screen | video bitrate in kbps (13000 for HEVC, 16000 for H.264: the most a Google TV decoded without dropping frames) |
| `CAST_AUDIO` | cast-screen, cast-audio | audio device: a gpu-screen-recorder id for cast-screen (`default_output`), a PulseAudio/PipeWire source for cast-audio (default output's monitor) |
| `CAST_PORT` | cast-screen, cast-audio | stream port (0 = any free port) |
| `CAST_PLAYER` | cast-screen | `media` (stock player, CLI default) or `web` (low-latency, see below) |
| `CAST_DEBUG` | cast-screen | `1` prints the web player's playback stats every 2 s |
| `CAST_RANGE` | cast-screen | colour range `limited` (default, 16–235) or `full` (0–255) |

`cast-pause` only re-casts streams started by this app; anything else on the
TV (YouTube, Plex…) is just paused or resumed.

## Low-latency web player (app default)

The app uses Advanced → **TV player → Web player** by default (CLI:
`CAST_PLAYER=web cast-screen`). It skips the Chromecast's stock media player
and its ~2 s buffer: a small page opens on the TV through DashCast
(`catt cast_site`), plays the stream with Media Source Extensions, and keeps
playback ~0.5–1 s behind live, speeding up to 1.1× past 1 s or jumping ahead
past 2.5 s. The stream is cut into one fragment per frame for it.

- Screen + Audio only; no Pause (the page has no media controls) — use Stop,
  or switch the TV player to the stock player.
- Measured on a Google TV: ~0.9 s screen-to-TV, 30 fps, no stalls. Tighter
  targets (0.15 s) made that TV stall and skip constantly. Override for testing
  with page URL parameters `?target=&catchup=&jump=` (seconds).
- The picture stays clean; the bottom-left corner only shows problems
  (reconnecting, or muted if audio autoplay is blocked). Add `?debug=1` to the
  page URL to show the live buffer size, or run with `CAST_DEBUG=1` to print the
  TV's playback stats on the PC.
- If the TV's browser can't decode HEVC (it says so up front, or fails on the
  first frames), the page asks the PC for H.264 and switches automatically
  within a few seconds; the app and `cast-screen` say so.
- Codec **Auto** (the default) uses HEVC only with the web player. The stock
  player can't detect a missing HEVC decoder (many older Chromecasts have
  none), so Auto uses H.264 there; choose HEVC yourself if your TV plays it.
- If this PC can't encode HEVC, either player gets H.264 automatically.
- "Casting" is only reported once the TV's page shows decoded frames; if it
  hasn't within 30 s, the cast is stopped with an error.
- DashCast is a third-party receiver app; if it fails, use the stock player.

## Firewall

The Chromecast connects back to your PC for both screen and audio casts. Each
cast uses a private stream URL. The server accepts connections from the
selected receiver and from the host itself for catt's media probe. If you run a
firewall, allow the receiver to connect:

```bash
sudo ufw allow from <chromecast-ip>   # the TV
sudo ufw allow 5353/udp               # mDNS discovery
```

## Notes / limits

- ~2s latency is the Chromecast default receiver's buffer floor; the web
  player gets below it.
- Screen capture on Wayland uses `gpu-screen-recorder` (portal/KMS); plain
  ffmpeg `x11grab` misses Wayland windows.
- HDR monitors are auto tone-mapped to SDR by `gpu-screen-recorder`.
- The stream server stops on its own if the app or CLI that started it dies.
- The scripts in `bin/` run the code next to them, so `./bin/cast-to-tv`
  from a checkout runs that checkout.

## Tests

```bash
python3 -m unittest discover -s tests
```
