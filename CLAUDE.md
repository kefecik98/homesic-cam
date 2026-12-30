# homesic-cam

Digital wall frame: a Raspberry Pi Zero W and a portable HDMI screen showing a
live scenic cam of a city. On power-up it must boot and start playing with no
interaction. Cities: `stlouis`, `chicago`.

## Rules

- One city at a time. City, camera and Wi-Fi are changed from a phone, on the page
  served by `homesic_setup.py`. No other UI.
- Store only the latest Wi-Fi network. The setup hotspot is always password-protected.
- The setup page has no HTTPS, so no password may cross the home network: there it only
  changes the camera or starts the hotspot. Wi-Fi is changed on the hotspot.
- Streams must be free: no paid services, trials, accounts or API keys.
- Must recover unattended from Wi-Fi loss, dead streams and power cuts.

## Layout

- `app/`: what runs on the frame. Python standard library only.
  - `homesic_cam.py`: resolves a source to an HLS URL, runs VLC, watches for stalls,
    falls back to the next source. Writes what is playing and what is down to
    `/run/homesic-cam/status.json`, which the setup page shows.
  - `homesic_setup.py`: runs as root. Serves the setup page on port 80, and starts a
    hotspot (`homesic-<hostname>`, 10.42.0.1) after 90 s offline or when asked to on the
    page. After 5 minutes without a visit it goes back to the saved Wi-Fi. Its password
    is in `/etc/homesic-cam/password`.
  - `cities.toml`: the streams for each city, in order of preference.
- `install/`: what sets up the Pi.
  - `install.sh <city> [seconds]`: installs to `/opt/homesic-cam`, or updates it and
    keeps its settings if run without a city. Settings are in
    `/etc/homesic-cam/settings.env`: `CITY`, `CAMERA` (a source's name, preferred over
    the others) and `ROTATE` (0 = stay on the first working cam).
  - `scrub_imager.py`: blanks the credentials Raspberry Pi Imager leaves behind.
  - `systemd/`: the player, the setup service, and a weekly yt-dlp update.
  - `settings/`: for the rest of the Pi: the player's firewall, SSH keys only, Wi-Fi power
    saving off, and daily package updates (not the kernel or firmware) at night, at low
    priority.
- `tests/`: the offline tests, and `overnight-test.sh`, which runs on a frame.

## Commands

    python3 -m unittest discover tests            # offline tests
    python3 app/homesic_cam.py --city all --check     # are the real streams live?
    PLAYER=mpv python3 app/homesic_cam.py --city stlouis   # watch on a desktop

`--check` and every YouTube source need `yt-dlp` on PATH, or its path in `$YT_DLP`.

## Constraints that shape the code

- The Zero W is ARMv6, single core, 512 MB. No browser, no desktop, no Docker,
  and many prebuilt ARM binaries (Deno, for one) won't run.
- It must decode in hardware: H.264 only. No VP9, AV1 or HEVC, and no ffmpeg
  filters or re-encoding. Rated for 1080p30; 1080p60 measured fine (see Status).
- VLC draws straight to the screen (DRM), without X or Wayland. The Raspberry Pi
  OS build of VLC includes the `drm_vout` plugin.
- YouTube 24/7 streams restart about every 12 hours with a new video id, so
  store the channel's `/live` URL, never a `watch?v=` link. For a channel with
  many streams (EarthCam, FOX 2), use `/streams` plus `title`.
- YouTube playlist URLs expire after about 6 hours, hence `MAX_SESSION`.
- yt-dlp comes from pip because the apt version is too old for YouTube. It
  currently finds live HLS formats without a JavaScript runtime. If that
  changes, try the `quickjs` apt package (in Trixie, not Bookworm).
- The Zero W has one radio. A hotspot alongside Wi-Fi would have to share its
  channel and bandwidth with the stream, so they take turns.
- Raspberry Pi OS Trixie stores Wi-Fi through netplan (`/etc/netplan/90-NM-*`), and
  Imager leaves copies of the password in `/boot/firmware/network-config`,
  `/var/lib/cloud` and `/var/log/cloud-init.log`. Change networks with nmcli only;
  `install.sh` blanks the copies and turns cloud-init off so that it can't bring the
  old one back.
- Both services are sandboxed in their unit files. A new file, device or privilege
  they need must be allowed there, or it fails only on the Pi. `homesic_setup.py`
  can write only to `/etc/homesic-cam`.
- Updates can starve the player, and it may then keep freezing after they end. So they run
  at night (yt-dlp Mondays at 3, apt at 4 and 5), and each restarts the player when done.
- Raspbian has no security-only package source, and Debian's default
  unattended-upgrades rules match nothing on it, hence `install/settings/52homesic-cam`.
- yt-dlp and its folder belong to the `homesic-update` user. Never run anything from
  `/opt/homesic-cam/venv` as root: a bad release could use that to take over the Pi.
- The repository, github.com/kefecik98/homesic-cam, is private. Each Pi downloads it with
  its own read-only deploy key, `~/.ssh/homesic_repo`, and is updated with `git pull` and
  `install.sh`. Nothing in it may be specific to one frame: the hotspot is named after the
  hostname, and settings and passwords stay in `/etc/homesic-cam`.
- Never log or raise an nmcli command: it can contain a Wi-Fi password.
- The Pi has no clock battery, so HTTPS can fail at boot until the time syncs.
  The retry loop covers this.

## Status (2026-12-29)

First run on a real Zero W worked: `install.sh`, start at boot, and smooth 720p
playback. VLC logged "Using DRM Video Accel for hardware decoding" and averaged
about a quarter of the CPU.

Chicago's YouTube feeds at 1080p60 showed 60 frames a second with none lost and
38-51% CPU, in 30-second tests. No 1080p30 version of them exists.

Overnight on both frames (10+ hours, checked before the test's end): no crashes,
reboots or throttling. Chicago's first cam ended at 05:49; the fallback took over in
about 35 s and the frame went back to the first cam an hour later.

Both frames were installed from GitHub, and the user reports that both work. An earlier
version was checked in more detail on the Chicago frame: the setup page, changing city
and camera, and both sandboxes worked, with the picture at 60 fps.

On 2026-12-29 the Chicago frame's picture froze for 2 s every 10 s. Its player had quit and
restarted during the daily apt check, and that session was freezing an hour after the check
ended, until the camera was changed. The stream itself had no gaps. Starvation by the check
is the likely cause, not proven; the night schedule, the restart after updates and Wi-Fi
power saving off are the response, and are not yet confirmed on a Pi.

Not yet confirmed on a Pi: the hotspot and changing Wi-Fi, the messages about a camera
that is down, automatic updates, recovery from a Wi-Fi drop, and running for days. The
player's firewall was only tested on its own on the St. Louis Pi, not with the player.
Known gap: the stall check watches the stream, not the screen, so a hung VLC is
only restarted at the end of the session.

## Next

- Add more cities, and look for more scenic, publicly available cameras for all of them.
  Each must be free to watch without an account and offer H.264, ideally 1080p30: skyline,
  river, lake or landmark views rather than traffic. A city needs at least two, so that
  there is a fallback. They go in `app/cities.toml`, which the installer and the setup
  page read; check them with `--city all --check`, then watch one on a frame.
