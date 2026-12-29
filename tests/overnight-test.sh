#!/usr/bin/env bash
# Log a frame's health every 10 minutes until the next noon, across reboots.
# Usage: sudo tests/overnight-test.sh      Results: /var/log/homesic-overnight.csv
# Removes itself when done. The "problems" and "plays" counts reset on reboot.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "run this with sudo" >&2
    exit 1
fi
if [[ ! -s /opt/homesic-cam/cities.toml ]]; then
    echo "run install/install.sh first" >&2
    exit 1
fi
# Not in a home folder: this runs as root, and could be led to write elsewhere by a link.
out=/var/log/homesic-overnight.csv
end=$(date -d "12:00" +%s)
if (( end <= $(date +%s) )); then end=$(date -d "tomorrow 12:00" +%s); fi
if [[ -s $out ]]; then mv "$out" "$out.$(date +%s)"; fi

{
    printf '#!/bin/bash\nout=%q\nend=%q\n' "$out" "$end"
    cat <<'SAMPLE'
if [ "$(date +%s)" -ge "$end" ]; then
  systemctl disable homesic-soak.timer
  rm -f /etc/systemd/system/homesic-soak.{timer,service} /opt/homesic-cam/soak.sh
  systemctl stop homesic-soak.timer; systemctl daemon-reload; exit
fi
[ -s "$out" ] || echo "time,uptime_s,vlc_pid,vlc_age_s,fps,temp_c,throttled,mem_avail_mb,load1,service_restarts,plays,problems,feed" > "$out"
# Frames decoded in 10 seconds, counted by the kernel.
I=/sys/kernel/tracing/instances/homesic; mkdir -p $I
echo 1 > $I/events/v4l2/v4l2_dqbuf/enable
n=$(timeout 10 cat $I/trace_pipe | grep -c 'type = VIDEO_CAPTURE')
echo 0 > $I/events/v4l2/v4l2_dqbuf/enable; rmdir $I
p=$(pgrep -o -x vlc); j=$(journalctl -u homesic-cam -b --no-pager -o cat)
echo "$(date '+%F %T'),$(cut -d. -f1 /proc/uptime),${p:-none},$([ -n "$p" ] && ps -o etimes= -p "$p" | tr -d ' '),$((n/10)),$(vcgencmd measure_temp | grep -oE '[0-9.]+'),$(vcgencmd get_throttled | cut -d= -f2),$(free -m | awk '/Mem/{print $7}'),$(cut -d' ' -f1 /proc/loadavg),$(systemctl show -p NRestarts --value homesic-cam),$(grep -c '^playing' <<<"$j"),$(grep -cE 'exited|stalled|failed|no source' <<<"$j"),$(grep '^playing' <<<"$j" | tail -1 | cut -d' ' -f2)" >> "$out"
sync "$out"
SAMPLE
} > /opt/homesic-cam/soak.sh

cat > /etc/systemd/system/homesic-soak.service <<'UNIT'
[Unit]
Description=homesic-cam overnight test sample

[Service]
Type=oneshot
ExecStart=/bin/bash /opt/homesic-cam/soak.sh
UNIT
cat > /etc/systemd/system/homesic-soak.timer <<'UNIT'
[Unit]
Description=homesic-cam overnight test

[Timer]
OnCalendar=*:0/10
AccuracySec=5s

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now homesic-soak.timer
sync
echo "Logging to $out until $(date -d "@$end" '+%a %H:%M')."
