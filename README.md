# homesic-cam

A wall frame that shows a live, scenic view of one city. Plug it in and it
boots, connects, and plays. The city (`stlouis` or `chicago`), camera and Wi-Fi
can be changed from a phone. All streams are free and need no account.

## Hardware

- Raspberry Pi Zero W, with a microSD card (8 GB or more)
- Portable HDMI screen, and a mini-HDMI to HDMI adapter or cable
- A 5 V power supply for the Pi (2.5 A recommended), and power for the screen
- 2.4 GHz Wi-Fi; the Zero W has no 5 GHz

## Set up a frame

1. In Raspberry Pi Imager, choose **Raspberry Pi OS Lite (32-bit)**, Bookworm or
   newer. In its settings, enter your Wi-Fi details, a username and a hostname, and
   enable SSH with your public key. The frame's hotspot and web address are named after
   the hostname, so give each frame its own, up to 24 characters.
2. Boot the Pi, connect to it, and make a key for downloading this private repository:

       ssh <user>@<pi-address>
       sudo apt-get update && sudo apt-get install -y git
       ssh-keygen -t ed25519 -N "" -f ~/.ssh/homesic_repo -C "$(hostname)"
       cat ~/.ssh/homesic_repo.pub

   On GitHub, add the line it prints under the repository's Settings → Deploy keys, and
   leave "Allow write access" off. Each Pi needs its own key. If a frame is lost, delete
   its key there.
3. Download the repository:

       git clone -c core.sshCommand="ssh -i ~/.ssh/homesic_repo -o IdentitiesOnly=yes" \
           git@github.com:kefecik98/homesic-cam.git ~/homesic-cam

4. Install for one city, then reboot:

       cd ~/homesic-cam
       sudo install/install.sh stlouis
       sudo reboot

To rotate through all of the city's cams instead of staying on the first, add
the seconds to spend on each: `sudo install/install.sh stlouis 60`.

The installer ends by printing the frame's hotspot name and password. Write them
on a label on the frame. To see them again:

    sudo python3 /opt/homesic-cam/homesic_setup.py --label

## Update a frame

    cd ~/homesic-cam && git pull && sudo install/install.sh && sudo reboot

Without a city, the installer keeps the frame's city, camera, Wi-Fi and hotspot password.

For a frame in someone else's home, run that in a remote shell from
<https://connect.raspberrypi.com>. Raspberry Pi Connect still works after the frame moves
to another Wi-Fi network, as long as it was signed in before. Tell the person you give
it to, because it lets you open a shell on a device in their home.

## Start over on a Pi

This deletes the software, its settings and the hotspot password, but not the Pi's
Wi-Fi or SSH keys. Then set the frame up again from step 3. The hotspot gets a new
password, so its label changes.

    sudo systemctl stop 'homesic-cam*'
    sudo rm -rf ~/homesic-cam /opt/homesic-cam /etc/homesic-cam /etc/homesic-cam.env \
        /etc/systemd/system/homesic-cam* /var/cache/homesic-cam

## Security

`install.sh` also:

- turns off SSH passwords, if your login has an SSH key. If it doesn't, it says so
  and leaves them on; add one with `ssh-copy-id` and run it again.
- blanks the Wi-Fi password, login hash and Raspberry Pi Connect key that Imager
  leaves on the boot partition and in cloud-init's data and log, then searches the card
  and lists where the Wi-Fi password is still stored. The Pi still needs its Wi-Fi
  password, so a copy only root can read stays on the card: if a frame is lost, change
  your Wi-Fi password.
- installs updates daily between 4 and 6 am, or soon after the frame is next turned on.
  The player restarts after each of the two steps, which takes the picture away for about
  30 seconds. The kernel and firmware are left out, because a power cut could stop the Pi
  from booting.
  Update those by hand: `sudo apt update && sudo apt full-upgrade`.

The player and the yt-dlp updater can reach the internet but not other devices on the
home network, and neither runs as root.

The setup page has no HTTPS, because public certificates aren't issued for private
addresses. So on your home network it handles no passwords, and Wi-Fi is only changed
through the frame's hotspot, which is encrypted. Anyone on your home network can
change the camera or start the hotspot.

## Change the city, camera or Wi-Fi from a phone

**City and camera:** from a phone on the same network as the frame, open
`http://<hostname>.local` or the Pi's IP address. Pick the city, then one of its
cameras, and tap **Save**. If the camera is down, the page and the frame's screen say
so, and the frame shows another from the same city. Tap **Save** again to retry yours.
The frame also tries it whenever it reconnects, about every 5 hours.

**Wi-Fi:** on that same page, tap **Turn on hotspot**. If the frame has no Wi-Fi, such as
in a new home, the hotspot starts by itself after about two minutes. Either way, the
frame's screen shows what to do:

1. Join the frame's own Wi-Fi network, `homesic-<hostname>`, with the password on
   the label.
2. The setup page usually opens by itself. If not, go to <http://10.42.0.1>.

Only one Wi-Fi network is stored. A new one replaces it once the frame has
connected. If it can't connect, the hotspot comes back so that you can try again.
After five minutes without a visit, the frame goes back to its saved Wi-Fi, so it
also recovers by itself after a router restart.

**Before giving a frame away**, make it forget your Wi-Fi. The hotspot then starts
in about two minutes, and again wherever it is next plugged in:

    sudo python3 /opt/homesic-cam/homesic_setup.py --forget-wifi

This also cuts off SSH and Raspberry Pi Connect until the frame is on a new network, so
do it last.

## Overnight test

    sudo tests/overnight-test.sh

Records frame rate, temperature, power and errors in `/var/log/homesic-overnight.csv`
every 10 minutes until the next noon, then removes itself.

## Troubleshooting

    journalctl -u homesic-cam -f                  # what the frame is doing
    journalctl -u homesic-cam-setup -f            # Wi-Fi, hotspot and setup page
    sudo systemctl start homesic-cam-update       # update yt-dlp now, and restart the player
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
