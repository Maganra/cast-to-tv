# Maintainer: Maganra
pkgname=cast-to-tv
pkgver=1.1.0
pkgrel=1
pkgdesc="Cast a monitor or system audio to a Chromecast (Qt GUI + CLI)"
arch=('any')
url="https://github.com/Maganra/cast-to-tv"
license=('MIT')
depends=('python' 'python-pyqt6' 'ffmpeg' 'gpu-screen-recorder'
         'libpulse' 'iproute2')
# catt is required at runtime, but is optional here so a `pipx install catt`
# (~/.local/bin/catt) also satisfies it. The app reports it if it's missing.
optdepends=('catt: Chromecast control (AUR, or `pipx install catt`)')
# gpu-screen-recorder is in the AUR — install it with an AUR helper first.
# Local PKGBUILD: it packages the files of this checkout (no source tarball).
source=()

package() {
  cd "$startdir"
  # App + stream servers
  install -Dm644 src/cast_to_tv.py   "$pkgdir/usr/share/cast-to-tv/cast_to_tv.py"
  install -Dm644 src/screen_server.py "$pkgdir/usr/share/cast-to-tv/screen_server.py"
  install -Dm644 src/audio_server.py  "$pkgdir/usr/share/cast-to-tv/audio_server.py"
  install -Dm644 src/stream_session.py "$pkgdir/usr/share/cast-to-tv/stream_session.py"
  install -Dm644 src/web_player.html "$pkgdir/usr/share/cast-to-tv/web_player.html"
  # Executables
  install -Dm755 bin/cast-to-tv "$pkgdir/usr/bin/cast-to-tv"
  install -Dm755 bin/cast-screen "$pkgdir/usr/bin/cast-screen"
  install -Dm755 bin/cast-audio  "$pkgdir/usr/bin/cast-audio"
  install -Dm755 bin/cast-pause  "$pkgdir/usr/bin/cast-pause"
  # Desktop entry
  install -Dm644 cast-to-tv.desktop "$pkgdir/usr/share/applications/cast-to-tv.desktop"
  install -Dm644 LICENSE "$pkgdir/usr/share/licenses/$pkgname/LICENSE"
}
