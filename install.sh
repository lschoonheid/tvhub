#!/usr/bin/env bash
# tvhub installer. Idempotent: safe to run again after edits.
# Usage: sudo ./install.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX=/opt/tvhub
ETC=/etc/tvhub

[[ $EUID -eq 0 ]] || { echo "run as root: sudo $0"; exit 1; }

echo "==> packages"
apt-get update -qq
apt-get install -y -qq alsa-utils >/dev/null

echo "==> uv"
# sudo drops ~/.local/bin from PATH, so also look where the uv installer puts it.
UV="${UV:-}"
if [[ -z $UV ]]; then
  for c in "$(command -v uv || true)" /usr/local/bin/uv /root/.local/bin/uv /home/*/.local/bin/uv; do
    if [[ -n $c && -x $c ]]; then UV=$c; break; fi
  done
fi
if [[ -z $UV ]]; then
  echo "    uv not found. Install it once, then run this script again:"
  echo "      curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin sh"
  exit 1
fi
echo "    using $UV ($("$UV" --version))"

echo "==> files to $PREFIX"
install -d "$PREFIX"
rm -rf "$PREFIX/src"
cp -r "$HERE/src" "$PREFIX/src"
install -m 0644 "$HERE/pyproject.toml" "$HERE/uv.lock" "$HERE/README.md" "$PREFIX/"
# leftovers from the pre-uv layout
rm -rf "$PREFIX/venv" "$PREFIX/camilladsp" "$PREFIX/tvhub.py" "$PREFIX/requirements.txt"

echo "==> python environment (uv sync)"
# Python and the venv stay inside $PREFIX so the service's DynamicUser can read them
# (uv would otherwise put a downloaded Python in /root, which the service can't access).
# If the system Python is older than 3.12 (Bookworm has 3.11), uv downloads one.
UV_PYTHON_INSTALL_DIR="$PREFIX/.python" \
UV_PROJECT_ENVIRONMENT="$PREFIX/.venv" \
UV_CACHE_DIR=/var/cache/tvhub-uv \
UV_LINK_MODE=copy \
  "$UV" sync --project "$PREFIX" --locked --no-dev -q

echo "==> config"
install -d "$ETC"
if [[ ! -f $ETC/config.yml ]]; then
  install -m 0644 "$HERE/config.example.yml" "$ETC/config.yml"
  echo "    created $ETC/config.yml (check tv.host and the devices section!)"
else
  echo "    keeping existing $ETC/config.yml"
fi

echo "==> ALSA loopback"
install -m 0644 "$HERE/system/modules-load-snd-aloop.conf" /etc/modules-load.d/snd-aloop.conf
install -m 0644 "$HERE/system/modprobe-snd-aloop.conf" /etc/modprobe.d/snd-aloop.conf
modprobe snd-aloop index=7 id=Loopback pcm_substreams=1 || true

if ! grep -qs "pcm.music_out" /etc/asound.conf; then
  echo "    adding pcm.music_out to /etc/asound.conf"
  { echo; cat "$HERE/alsa/asound.conf.snippet"; } >> /etc/asound.conf
else
  echo "    pcm.music_out already in /etc/asound.conf"
fi

echo "==> systemd units"
install -m 0644 "$HERE/systemd/camilladsp.service" /etc/systemd/system/camilladsp.service
install -m 0644 "$HERE/systemd/tvhub.service" /etc/systemd/system/tvhub.service
systemctl daemon-reload
systemctl enable camilladsp.service tvhub.service >/dev/null

echo
echo "==> checks"
if "$PREFIX/.venv/bin/tvhub" -c "$ETC/config.yml" --render tv >/dev/null; then
  echo "    tvhub: ok ($PREFIX/.venv/bin/tvhub)"
else
  echo "    tvhub: FAILED to start, see the error above"
fi
if [[ -x /usr/local/bin/camilladsp ]]; then
  echo "    camilladsp: $(/usr/local/bin/camilladsp --version 2>/dev/null || echo installed)"
else
  echo "    MISSING /usr/local/bin/camilladsp"
  echo "    Install CamillaDSP v4 (tested: v4.1.3):"
  echo "      curl -fLO https://github.com/HEnquist/camilladsp/releases/download/v4.1.3/camilladsp-linux-aarch64.tar.gz"
  echo "      sudo tar -xzf camilladsp-linux-aarch64.tar.gz -C /usr/local/bin"
fi
for card in Audio Velvet; do
  if [[ -e /proc/asound/$card ]]; then
    echo "    ALSA card $card: present"
  else
    echo "    ALSA card $card: MISSING (Audio = HiFime S2 Digi, Velvet = E70). Plugged in? See aplay -l / arecord -l"
  fi
done
if ! grep -qs "rate 44100" /etc/asound.conf; then
  echo "    WARNING: pcm.music_out in /etc/asound.conf is not at 44100 Hz; update it from alsa/asound.conf.snippet"
fi

cat <<EOF

Next steps (see README.md):
  1. Check $ETC/config.yml: tv.host and the devices section (aplay -l, arecord -l).
  2. Point snapclient at the loopback: in /etc/default/snapclient add
       --soundcard music_out   to SNAPCLIENT_OPTS, then: sudo systemctl restart snapclient
  3. sudo systemctl restart camilladsp tvhub
  4. journalctl -u tvhub -f   and accept the pairing prompt on the TV.
EOF
