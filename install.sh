#!/usr/bin/env bash
# Turn a Raspberry Pi OS Lite install into a frame for one city.
# Usage: sudo ./install.sh <city> [seconds]
# With seconds, the frame rotates through the city's cams, that long on each.
# Safe to run again, e.g. to change city.
set -euo pipefail
cd "$(dirname "$0")"

city="${1:-}"
rotate="${2:-0}"
if [[ ! "$city" =~ ^[a-z0-9]+$ || ! "$rotate" =~ ^[0-9]+$ ]] || ! grep -qx "\[$city\]" cities.toml; then
    echo "usage: sudo $0 <city> [seconds], where <city> is one of:" \
        "$(sed -n 's/^\[\([a-z0-9]*\)\]$/\1/p' cities.toml | paste -sd' ')" >&2
    exit 1
fi
if [[ $EUID -ne 0 ]]; then
    echo "run this with sudo" >&2
    exit 1
fi
cmdline=/boot/firmware/cmdline.txt
if [[ ! -f $cmdline ]]; then
    echo "$cmdline not found: this needs Raspberry Pi OS Bookworm or newer" >&2
    exit 1
fi

apt-get update
apt-get install -y --no-install-recommends \
    vlc-bin vlc-plugin-base python3-venv ca-certificates

id homesic &>/dev/null || useradd --system --create-home --shell /usr/sbin/nologin homesic

install -d /opt/homesic-cam
install -m 644 homesic_cam.py cities.toml /opt/homesic-cam/
[[ -x /opt/homesic-cam/venv/bin/pip ]] || python3 -m venv /opt/homesic-cam/venv
/opt/homesic-cam/venv/bin/pip install --no-cache-dir --upgrade yt-dlp

printf 'CITY=%s\nROTATE=%s\n' "$city" "$rotate" > /etc/homesic-cam.env

# Quiet boot, no blinking cursor, and never blank the screen.
[[ -f $cmdline.homesic-backup ]] || cp "$cmdline" "$cmdline.homesic-backup"
for option in quiet loglevel=3 logo.nologo vt.global_cursor_default=0 consoleblank=0; do
    grep -qwF -- "$option" "$cmdline" || sed -i "1s/\$/ $option/" "$cmdline"
done

install -m 644 systemd/homesic-cam* /etc/systemd/system/
systemctl daemon-reload
# No login prompt on the frame's screen. SSH still works.
systemctl disable getty@tty1.service
systemctl enable homesic-cam.service homesic-cam-update.timer

# Without this, cutting the power soon after can leave the new files empty.
sync

echo "Done. Reboot to start the $city frame: sudo reboot"
