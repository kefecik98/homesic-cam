# homesic-cam

Digital wall frame: a Raspberry Pi Zero W and a portable HDMI screen showing a
live scenic cam of one city. On power-up it must boot and start playing with no
interaction. Cities: `stlouis`, `chicago`.

## Rules

- One city per frame, fixed at install time. No city picker or UI.
- Streams must be free: no paid services, trials, accounts or API keys.
- Must recover unattended from Wi-Fi loss, dead streams and power cuts.

## Layout

- `homesic_cam.py`: resolves a source to an HLS URL, runs VLC, watches for
  stalls, falls back to the next source. Standard library only.
- `cities.toml`: the streams for each city, in order of preference.
- `install.sh <city> [seconds]`: sets up the Pi. Writes `CITY` and `ROTATE` (0 =
  stay on the first working cam) to `/etc/homesic-cam.env`
  and installs to `/opt/homesic-cam`.
- `systemd/`: the player service, and a weekly yt-dlp update timer.

## Commands

    python3 -m unittest discover tests            # offline tests
    python3 homesic_cam.py --city all --check     # are the real streams live?
    PLAYER=mpv python3 homesic_cam.py --city stlouis   # watch on a desktop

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
- The Pi has no clock battery, so HTTPS can fail at boot until the time syncs.
  The retry loop covers this.

## Status (2026-12-28)

First run on a real Zero W worked: `install.sh`, start at boot, and smooth 720p
playback. VLC logged "Using DRM Video Accel for hardware decoding" and averaged
about a quarter of the CPU.

Chicago's YouTube feeds at 1080p60 showed 60 frames a second with none lost and
38-51% CPU, in 30-second tests. No 1080p30 version of them exists.

Not yet tested on the Pi: recovery from a Wi-Fi drop, and running for days.
Known gap: the stall check watches the stream, not the screen, so a hung VLC is
only restarted at the end of the session.
