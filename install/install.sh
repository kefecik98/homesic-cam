#!/usr/bin/env bash
# Turn a Raspberry Pi OS Lite install into a frame, starting with one city.
# Usage: sudo install/install.sh <city> [seconds]
# With seconds, the frame rotates through the city's cams, that long on each.
# To update a frame and keep its settings: sudo install/install.sh
set -euo pipefail
cd "$(dirname "$0")/.."

settings=/etc/homesic-cam/settings.env
old_settings=/etc/homesic-cam.env  # where the first version kept them
city="${1:-}"
rotate="${2:-0}"
if [[ $# -eq 0 && ( -s $settings || -s $old_settings ) ]]; then
    keep=yes
elif [[ ! "$city" =~ ^[a-z0-9]+$ || ! "$rotate" =~ ^[0-9]+$ ]] || ! grep -qx "\[$city\]" app/cities.toml; then
    echo "usage: sudo $0 <city> [seconds], where <city> is one of:" \
        "$(sed -n 's/^\[\([a-z0-9]*\)\]$/\1/p' app/cities.toml | paste -sd' ')" >&2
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
    vlc-bin vlc-plugin-base python3-venv ca-certificates \
    network-manager dnsmasq-base nftables console-setup unattended-upgrades

id homesic &>/dev/null || useradd --system --create-home --shell /usr/sbin/nologin homesic
id homesic-update &>/dev/null || useradd --system --no-create-home --shell /usr/sbin/nologin homesic-update

install -d /opt/homesic-cam
install -m 644 app/homesic_cam.py app/homesic_setup.py app/cities.toml \
    install/settings/player.nft /opt/homesic-cam/

# yt-dlp has its own user, and nothing in its folder may ever run as root: a package
# can add code that runs whenever Python starts there.
venv=/opt/homesic-cam/venv
updater=(env -C / runuser -u homesic-update --)
install -d $venv
chown -Rh homesic-update: $venv  # the first version made it as root
[[ -x $venv/bin/pip ]] || "${updater[@]}" python3 -m venv $venv
"${updater[@]}" $venv/bin/pip install --no-cache-dir --only-binary :all: --upgrade yt-dlp

nft -c -f /opt/homesic-cam/player.nft ||
    echo "WARNING: the player's firewall was rejected, so it can reach the home network." >&2

install -d /etc/homesic-cam
[[ ! -f $old_settings ]] || mv "$old_settings" "$settings"
[[ -n "${keep:-}" ]] || printf 'CITY=%s\nROTATE=%s\n' "$city" "$rotate" > $settings

# On the hotspot, every name leads to the setup page, so phones open it by themselves.
echo "address=/#/10.42.0.1" > /etc/NetworkManager/dnsmasq-shared.d/homesic-cam.conf

# Raspberry Pi Imager leaves the Wi-Fi password, a hash of the login password and any
# Raspberry Pi Connect key where every program can read them. They have all been
# applied by now, so blank them, and stop cloud-init from ever applying them again.
if [[ -d /etc/cloud ]]; then
    touch /etc/cloud/cloud-init.disabled
    if grep -qsE 'access-points|^type=wifi' /etc/netplan/*.yaml \
            /etc/NetworkManager/system-connections/*; then
        python3 install/scrub_imager.py
    else
        echo "No saved Wi-Fi found, so Imager's copy was left alone." >&2
    fi
fi

# Keep the Wi-Fi awake
install -m 644 install/settings/wifi.conf /etc/NetworkManager/conf.d/homesic-cam.conf

# Automatic updates, at night
install -m 644 install/settings/52homesic-cam /etc/apt/apt.conf.d/
for unit in apt-daily apt-daily-upgrade; do
    install -D -m 644 install/settings/background.conf \
        /etc/systemd/system/$unit.service.d/homesic-cam.conf
    install -D -m 644 install/settings/$unit.timer.conf \
        /etc/systemd/system/$unit.timer.d/homesic-cam.conf
done

# SSH by key only, unless that would lock you out.
keys="$(getent passwd "${SUDO_USER:-root}" | cut -d: -f6)/.ssh/authorized_keys"
if ssh-keygen -lf "$keys" &>/dev/null; then
    install -m 644 install/settings/10-homesic-cam.conf /etc/ssh/sshd_config.d/
    if sshd -t; then
        systemctl reload ssh
        ssh_note="SSH now accepts only these keys, not passwords:
$(ssh-keygen -lf "$keys")"
    else
        rm /etc/ssh/sshd_config.d/10-homesic-cam.conf
        ssh_note="WARNING: the SSH settings were rejected, so SSH still accepts passwords."
    fi
else
    ssh_note="WARNING: SSH still accepts passwords, because $keys has no key.
Add one with ssh-copy-id, then run this again."
fi

# Quiet boot, no blinking cursor, and never blank the screen.
[[ -f $cmdline.homesic-backup ]] || cp "$cmdline" "$cmdline.homesic-backup"
for option in quiet loglevel=3 logo.nologo vt.global_cursor_default=0 consoleblank=0; do
    grep -qwF -- "$option" "$cmdline" || sed -i "1s/\$/ $option/" "$cmdline"
done

install -m 644 install/systemd/homesic-cam* /etc/systemd/system/
systemctl daemon-reload
# No login prompt on the frame's screen. SSH still works.
systemctl disable getty@tty1.service
systemctl enable homesic-cam.service homesic-cam-setup.service homesic-cam-update.timer

echo
echo "$ssh_note"
echo
echo "For the frame's label:"
python3 /opt/homesic-cam/homesic_setup.py --label

# Without this, cutting the power soon after can leave the new files empty.
sync

echo "Done. Reboot to start the frame: sudo reboot"
