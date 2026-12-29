# homesic-cam

A wall frame that shows a live, scenic view of one city. Plug it in and it
boots, connects, and plays. Each frame is set to one city: `stlouis` or
`chicago`. All streams are free and need no account.

## Hardware

- Raspberry Pi Zero W, with a microSD card (8 GB or more)
- Portable HDMI screen, and a mini-HDMI to HDMI adapter or cable
- A 5 V power supply for the Pi (2.5 A recommended), and power for the screen
- 2.4 GHz Wi-Fi; the Zero W has no 5 GHz

## Set up a frame

1. In Raspberry Pi Imager, choose **Raspberry Pi OS Lite (32-bit)**, Bookworm or
   newer. In its settings, enter your Wi-Fi details, a username, and enable SSH.
2. Boot the Pi, copy this folder to it, and connect:

       scp -r homesic-cam <user>@<pi-address>:
       ssh <user>@<pi-address>

3. Install for one city, then reboot:

       cd homesic-cam
       sudo ./install.sh stlouis
       sudo reboot

To rotate through all of the city's cams instead of staying on the first, add
the seconds to spend on each: `sudo ./install.sh stlouis 60`.

To change city, run `install.sh` again with the other name and reboot.

## Overnight test

    sudo ./overnight-test.sh

Records frame rate, temperature, power and errors in `~/overnight.csv` every 10
minutes until the next noon, then removes itself.

## Troubleshooting

    journalctl -u homesic-cam -f                  # what the frame is doing
    sudo systemctl start homesic-cam-update       # update yt-dlp now
    YT_DLP=/opt/homesic-cam/venv/bin/yt-dlp \
        python3 /opt/homesic-cam/homesic_cam.py --city all --check

VLC's own messages are silenced. To see them, stop the frame and run VLC by hand:

    sudo systemctl stop homesic-cam
    sudo -u homesic env CITY=stlouis PLAYER="cvlc --no-audio --play-and-exit" \
        YT_DLP=/opt/homesic-cam/venv/bin/yt-dlp \
        python3 /opt/homesic-cam/homesic_cam.py

If the YouTube cams stop working but the Gateway Arch is fine, update yt-dlp first.

## Streams

| City | First choice | Fallback |
|---|---|---|
| St. Louis | [Gateway Arch](https://www.archpark.org/visit/webcams), west windows (downtown) | [FOX 2](https://www.youtube.com/channel/UClMs26ViHFMy7MS897Alcxw) Ballpark Village and Busch Stadium, then [Virtual Railfan](https://www.youtube.com/channel/UCOIkT9bq-1N2BvrsBjhNlag) riverfront and MacArthur Bridge |
| Chicago | [Lakefront Live](https://www.youtube.com/channel/UCKrTulUx22nWscKWpQarAOQ) (Lake Shore Drive) | [ChicagoLoopLive](https://www.youtube.com/channel/UCj0wW84FJvt3i_gAI8RdRkg) (Wrigley Building), then [EarthCam Skydeck](https://www.youtube.com/channel/UC6qrG3W8SMK0jior2olka3g) |

The cameras belong to their operators. This plays them outside the operators'
own players, which YouTube's terms do not allow without permission. Get
permission before selling frames or showing them publicly.
