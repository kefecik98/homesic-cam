#!/usr/bin/env python3
"""Set up a frame from a phone: its city, camera and Wi-Fi.

Serves one page on port 80. On the home network, which cannot be trusted with
passwords because the page has no HTTPS, it only changes the camera. Wi-Fi is
changed through the frame's own hotspot, which is encrypted. That starts when the
frame has no Wi-Fi or when asked for on the page. The Zero W has one radio, so the
hotspot and Wi-Fi take turns. Runs as root, with NetworkManager. Standard library
only.
"""

import argparse
import html
import json
import logging
import os
import queue
import re
import secrets
import shlex
import signal
import socket
import stat
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from homesic_cam import load_cities

log = logging.getLogger("homesic-setup")

# The only folder that systemd lets this service write to.
SETTINGS = Path("/etc/homesic-cam/settings.env")
PASSWORD_FILE = Path("/etc/homesic-cam/password")
PLAYER = "homesic-cam.service"
STATUS = Path("/run/homesic-cam/status.json")  # written by the player
SCREEN = "/dev/tty1"
FONT = "/usr/share/consolefonts/Uni3-TerminusBold32x16.psf.gz"
ROUTES = Path("/proc/net/route")

WIFI = "wlan0"
HOTSPOT = "homesic-hotspot"
HOTSPOT_IP = "10.42.0.1"  # install.sh points every name at this too

CHECK_EVERY = 10  # seconds between checks that the frame is online
GRACE = 90  # seconds offline before the hotspot starts
# A router can take longer than the Pi to come back after a power cut, so the
# hotspot stops this long after the last visit to the page, to retry the Wi-Fi.
HOTSPOT_TIME = 300
HOTSPOT_LIMIT = 1800  # even if a phone keeps loading the page
PICK_TIME = 300  # seconds to watch whether a camera that was just picked is down
COVERED = 20  # seconds until a new picture surely covers the text on the screen
REPLY_TIME = 3  # seconds for the phone to get its answer before the Wi-Fi changes
ROTATE_DEFAULT = 60
MAX_CONNECTIONS = 8  # at a time; more are turned away, to spare the Zero W
ALL = "*"  # stands for a city's cameras in turn


class NetworkError(Exception):
    pass


# --- Files -------------------------------------------------------------------

def write_file(path, text, mode):
    """Replace a file such that a power cut leaves the old one or the new one."""
    temp = path.with_name(path.name + ".new")
    temp.unlink(missing_ok=True)
    with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w") as f:
        os.fchmod(f.fileno(), mode)
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)
    folder = os.open(path.parent, os.O_RDONLY)
    os.fsync(folder)
    os.close(folder)


def read_settings():
    try:
        words = shlex.split(SETTINGS.read_text())
    except FileNotFoundError:
        words = []
    return dict(word.split("=", 1) for word in words if "=" in word)


def write_settings(city, camera, rotate):
    values = {"CITY": city, "CAMERA": camera, "ROTATE": str(rotate)}
    text = "".join(f"{key}={shlex.quote(value)}\n" for key, value in values.items())
    write_file(SETTINGS, text, 0o644)


def read_status():
    """What the player says it is doing, or {}. The player handles whatever the
    internet sends, so don't trust this file to be sane."""
    try:
        file = os.open(STATUS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(file).st_mode):
                return {}
            status = json.loads(os.read(file, 4096))
        finally:
            os.close(file)
    except (OSError, ValueError, RecursionError):
        return {}
    return status if isinstance(status, dict) else {}


def frame_password():
    """The hotspot's password, made up on first use and then kept."""
    if not PASSWORD_FILE.exists():
        letters = "abcdefghjkmnpqrstuvwxyz23456789"  # none that look alike
        groups = ("".join(secrets.choice(letters) for _ in range(4)) for _ in range(3))
        write_file(PASSWORD_FILE, "-".join(groups) + "\n", 0o600)
    return PASSWORD_FILE.read_text().strip()


# --- Network -----------------------------------------------------------------

def nmcli(*args, timeout=90):
    # Errors must not carry the command: it can hold a Wi-Fi password.
    try:
        result = subprocess.run(["nmcli", *args], capture_output=True, text=True,
                                timeout=timeout)
    except subprocess.TimeoutExpired:
        raise NetworkError("NetworkManager took too long") from None
    if result.returncode:
        raise NetworkError(result.stderr.strip() or f"nmcli exit code {result.returncode}")
    return result.stdout


def fields(line):
    """Split a line of nmcli -t output, where \\: is a colon inside a value."""
    return [re.sub(r"\\(.)", r"\1", part)
            for part in re.findall(r"(?:^|:)((?:\\.|[^:\\])*)", line)]


def online():
    """Is there a default route? Much cheaper than running nmcli."""
    rows = [row.split() for row in ROUTES.read_text().splitlines()[1:]]
    return any(row[1] == row[7] == "00000000" for row in rows)


def saved_wifi():
    """Saved networks as {uuid: name}."""
    found = {}
    for line in nmcli("-t", "-f", "UUID,TYPE,NAME", "connection", "show").splitlines():
        uuid, kind, name = fields(line)
        if kind == "802-11-wireless" and name != HOTSPOT:
            found[uuid] = nmcli("-e", "no", "-g", "802-11-wireless.ssid",
                                "connection", "show", uuid).rstrip("\n")
    return found


def scan():
    """Networks in range as {name: needs a password}, strongest first."""
    for _ in range(3):  # finds nothing while the radio is changing over
        try:
            out = nmcli("-t", "-f", "SIGNAL,SECURITY,SSID", "device", "wifi", "list",
                        "ifname", WIFI, "--rescan", "yes")
        except NetworkError as error:
            log.warning("Wi-Fi scan failed: %s", error)
            out = ""
        if out:
            break
        time.sleep(3)
    rows = sorted((fields(line) for line in out.splitlines()), key=lambda r: -int(r[0]))
    found = {}
    for _, security, ssid in rows:
        if ssid and ssid != hotspot_name():
            found.setdefault(ssid, security not in ("", "--"))
    return found


def hotspot_name():
    return f"homesic-{socket.gethostname()}"


def start_hotspot():
    stop_hotspot()
    security = "802-11-wireless-security."
    # "save no" keeps this out of the saved networks.
    nmcli("connection", "add", "save", "no", "type", "wifi", "ifname", WIFI,
          "con-name", HOTSPOT, "autoconnect", "no", "ssid", hotspot_name(),
          "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
          "802-11-wireless.channel", "6",
          security + "key-mgmt", "wpa-psk", security + "proto", "rsn",
          security + "pairwise", "ccmp", security + "group", "ccmp",
          security + "pmf", "disable",  # the Zero W's radio can't do it as a hotspot
          security + "psk", frame_password(),
          "ipv4.method", "shared", "ipv4.addresses", f"{HOTSPOT_IP}/24",
          "ipv6.method", "disabled")
    nmcli("--wait", "30", "connection", "up", HOTSPOT)


def stop_hotspot():
    try:
        nmcli("connection", "delete", HOTSPOT)
    except NetworkError:
        pass  # it wasn't running


def connect(uuid):
    scan()  # NetworkManager may refuse a network it hasn't just seen
    nmcli("--wait", "60", "connection", "up", uuid)
    for _ in range(10):
        if online():
            return
        time.sleep(1)
    raise NetworkError("connected, but the network has no way out")


def reconnect():
    """Try the saved Wi-Fi. True if it worked."""
    for uuid, ssid in saved_wifi().items():
        try:
            connect(uuid)
            return True
        except NetworkError as error:
            log.warning("could not connect to %s: %s", ssid, error)
    return False


def join(ssid, password, hidden):
    """Connect to a new network and forget all others, or if it fails, forget the
    new one instead. Returns an error message for the user, or ""."""
    log.info("connecting to %s", ssid)
    old = saved_wifi()
    options = ["802-11-wireless.hidden", "yes"] if hidden else []
    if password:
        options += ["802-11-wireless-security.key-mgmt", "wpa-psk",
                    "802-11-wireless-security.psk", password]
    try:
        nmcli("connection", "add", "type", "wifi", "ifname", WIFI, "con-name",
              "homesic-wifi", "ssid", ssid, *options)
        new = saved_wifi().keys() - old.keys()
        connect(*new)
    except NetworkError as error:
        log.warning("could not connect to %s: %s", ssid, error)
        for uuid in saved_wifi().keys() - old.keys():
            nmcli("connection", "delete", uuid)
        return (f"Couldn't connect to “{ssid}”. Check the password, and that it is "
                "a 2.4 GHz network.")
    log.info("connected to %s", ssid)
    for uuid in old:
        nmcli("connection", "delete", uuid)
    os.sync()
    return ""


def forget_wifi():
    """Forget every saved network, such as before giving the frame away."""
    # Over SSH, this cuts its own connection. Finish anyway.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    for uuid in saved_wifi():
        nmcli("connection", "delete", uuid)
    os.sync()
    # Clear the freed space too, if the card can.
    subprocess.run(["fstrim", "/"], check=False, capture_output=True)


# --- The frame ---------------------------------------------------------------

def player(action):
    # --no-block: the player waits for the network, and this must not.
    subprocess.run(["systemctl", "--no-block", action, PLAYER], check=False)


def show(text):
    """Put large text on the screen. The player covers it while it is running."""
    clean = "".join(c for c in text if c.isprintable() or c == "\n")
    try:
        subprocess.run(["setfont", "-C", SCREEN, FONT], check=False, capture_output=True)
        Path(SCREEN).write_text(f"\033[2J\033[H{clean}", encoding="utf-8")
    except OSError as error:
        log.warning("could not write to the screen: %s", error)


def instructions(saved, message):
    retry = "".join(f"\n\n\n   If nothing changes, the frame tries {ssid} again in a "
                    "few minutes." for ssid in saved)
    return f"""

   {message}

   To set up this frame with your phone:


   1.  Join this Wi-Fi network

         Name       {hotspot_name()}
         Password   {frame_password()}


   2.  Open this address in your browser

         http://{HOTSPOT_IP}{retry}
"""


class Frame:
    """What the page and the network loop share."""

    def __init__(self, cities):
        self.cities = cities
        self.pick = 0  # counts what the screen is for, so that old notices stop
        self.picked = False  # a camera was picked on the hotspot
        self.screen = threading.Lock()
        self.hotspot = False
        self.networks = {}
        self.message = ""
        self.last_visit = 0
        self.home_name = ""
        self.hotspot_wanted = threading.Event()
        # From the hotspot: join()'s arguments, or None to retry the saved Wi-Fi.
        self.requests = queue.Queue()

    def next_request(self, timeout):
        """Wait for a request. Raises queue.Empty if none comes."""
        wanted = self.requests.get(timeout=timeout)
        time.sleep(REPLY_TIME)
        while not self.requests.empty():  # Save was tapped more than once
            wanted = self.requests.get()
        return wanted

    def saved_name(self):
        try:
            return " or ".join(saved_wifi().values())
        except NetworkError:  # it is changing right now
            return ""

    def home_wifi(self):
        """saved_name(), remembered: nmcli takes seconds while video is playing."""
        self.home_name = self.home_name or self.saved_name()
        return self.home_name

    def announce(self, old_player=None):
        """A camera was just picked. If it is down, say so on the screen."""
        with self.screen:
            self.pick += 1
        threading.Thread(target=self.watch_pick, args=(self.pick, old_player),
                         daemon=True).start()

    def say(self, pick, text):
        """Write to the screen, unless it is for something else by now."""
        with self.screen:
            if pick == self.pick:
                show(text)

    def watch_pick(self, pick, old_player):
        city, camera, _ = chosen(self.cities)
        end = time.monotonic() + PICK_TIME
        said = False
        while camera != ALL and pick == self.pick and (said or time.monotonic() < end):
            time.sleep(1)
            if read_status().get("pid") == old_player:
                continue  # it is still restarting
            playing, down = player_report(self.cities)
            if playing:
                if said:
                    time.sleep(COVERED)
                    self.say(pick, "")
                return
            if camera in down and not said:
                said = True
                self.say(pick, f"\n\n   {camera}\n   is down right now.\n\n\n"
                               f"   Trying another {self.cities[city]['name']} camera...\n")

    def hotspot_session(self):
        """Run the hotspot until someone saves the page or it is time to retry the
        saved Wi-Fi. Returns True once online, or False to run it again."""
        player("stop")
        saved = list(saved_wifi().values())
        self.networks = scan() or self.networks
        start_hotspot()
        log.info("hotspot %s is on", hotspot_name())
        started = self.last_visit = time.monotonic()
        while not self.requests.empty():
            self.requests.get()
        self.hotspot = True
        show(instructions(saved, self.message or (
            "Wi-Fi setup" if self.hotspot_wanted.is_set() else "This frame has no Wi-Fi.")))
        wanted = None
        while True:
            try:
                wanted = self.next_request(timeout=5)
                break
            except queue.Empty:
                end = min(self.last_visit + HOTSPOT_TIME, started + HOTSPOT_LIMIT)
                if saved and time.monotonic() > end:
                    break
        self.hotspot = False
        name = wanted[0] if wanted else " or ".join(saved)
        show(f"\n\n   Connecting to {name}...\n")
        stop_hotspot()
        if wanted:
            self.message = join(*wanted)
            return not self.message
        return reconnect()

    def get_online(self):
        with self.screen:
            self.pick += 1
        while True:
            try:
                if self.hotspot_session():
                    break
            except Exception as error:
                log.warning("hotspot failed: %s", error)
                self.hotspot = False
                stop_hotspot()
                if reconnect():
                    break
                time.sleep(30)
        self.hotspot_wanted.clear()
        self.home_name = ""
        show("")
        player("start")
        if self.picked:
            self.picked = False
            self.announce()

    def watch(self):
        # Clean up in case this was killed while the hotspot was on.
        stop_hotspot()
        player("start")
        offline_since = None
        while True:
            if self.hotspot_wanted.wait(CHECK_EVERY):
                time.sleep(REPLY_TIME)
                self.get_online()
            if online():
                offline_since = None
                continue
            offline_since = offline_since or time.monotonic()
            if time.monotonic() - offline_since >= GRACE:
                log.warning("no Wi-Fi")
                self.get_online()
                offline_since = None


# --- The page ----------------------------------------------------------------

STYLE = """
:root { color-scheme: light dark; --bg: #f6f4f0; --card: #fff; --ink: #22252a;
  --soft: #666b73; --line: #d5d1c9; --accent: #1f5f8b; --bad: #a3261d; }
@media (prefers-color-scheme: dark) { :root { --bg: #15171a; --card: #1f2226;
  --ink: #eceae6; --soft: #a0a5ad; --line: #3a3e45; --accent: #2f79ad; --bad: #ff9c92; } }
* { box-sizing: border-box; }
body { margin: 0; padding: 28px 18px 40px; background: var(--bg); color: var(--ink);
  font: 17px/1.45 system-ui, sans-serif; }
main { max-width: 460px; margin: auto; }
h1 { font-size: 26px; margin: 0 0 20px; }
section { background: var(--card); border: 1px solid var(--line); border-radius: 14px;
  padding: 18px; margin-bottom: 16px; }
h2 { font-size: 18px; margin: 0 0 12px; }
label { display: block; margin: 14px 0 6px; font-weight: 600; }
label.check { font-weight: 400; margin: 10px 0 0; }
select, input:not([type=checkbox]) { width: 100%; min-height: 48px; padding: 10px 12px;
  font: inherit; color: inherit; background: var(--bg); border: 1px solid var(--line);
  border-radius: 10px; }
input[type=checkbox] { width: 20px; height: 20px; vertical-align: -4px; margin: 0 6px 0 0; }
p { margin: 10px 0 0; } .soft { color: var(--soft); font-size: 15px; }
.note { border-color: var(--accent); } .bad { border-color: var(--bad); color: var(--bad); }
.note p, .bad p { margin: 0; }
section button { margin-top: 16px; }
ol { margin: 0; padding-left: 22px; } li { margin: 8px 0; }
button { width: 100%; min-height: 52px; font: inherit; font-weight: 600; color: #fff;
  background: var(--accent); border: 0; border-radius: 12px; }
"""

CAMERA_SCRIPT = """
const city = document.getElementById('city');
const showCameras = () => {
  for (const list of document.querySelectorAll('[data-city]'))
    list.hidden = list.querySelector('select').disabled = list.dataset.city !== city.value;
};
city.onchange = showCameras; showCameras();
"""

SCRIPT = """
const wifi = document.getElementById('wifi'), show = document.getElementById('show');
const update = () => {
  document.getElementById('other').hidden = wifi.value !== 'other';
  document.getElementById('secret').hidden = wifi.value === 'keep';
};
wifi.onchange = update; update();
show.onchange = () =>
  document.getElementById('password').type = show.checked ? 'text' : 'password';
"""


STATUS_SCRIPT = """
const box = document.getElementById('status');
setInterval(async () => {
  if (document.hidden) return;
  try {
    const status = await (await fetch('/status')).json();
    box.className = status.wrong ? 'bad' : 'note';
    if (box.firstElementChild.textContent !== status.text)
      box.firstElementChild.textContent = status.text;
  } catch {}  // the frame is restarting or changing networks
}, 5000);
"""


def document(body):
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>homesic-cam</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>{STYLE}</style></head><body><main>{body}</main></body></html>"""


def option(value, label, selected):
    return (f'<option value="{html.escape(value)}"{" selected" if selected else ""}>'
            f"{html.escape(label)}</option>")


def chosen(cities):
    """The saved choice: a city, a camera or ALL, and the seconds per camera for ALL."""
    settings = read_settings()
    city = settings.get("CITY")
    if city not in cities:
        city = next(iter(cities))
    names = [s["name"] for s in cities[city]["sources"]]
    rotate = int(settings.get("ROTATE") or 0)
    camera = settings.get("CAMERA")
    if rotate > 0:
        camera = ALL
    elif camera not in names:
        camera = names[0]
    return city, camera, rotate or ROTATE_DEFAULT


def player_report(cities):
    """What the player says is playing, or None, and which cameras are down."""
    city, camera, _ = chosen(cities)
    names = [s["name"] for s in cities[city]["sources"]]
    status = read_status()
    if status.get("view") != f"{city}|{camera}":  # still starting after a change
        return None, []
    playing = status.get("playing") if status.get("playing") in names else None
    reported = status.get("down")
    return playing, [n for n in names if isinstance(reported, list) and n in reported]


def camera_card(cities, button=""):
    chosen_city, chosen_camera, seconds = chosen(cities)
    names = lists = ""
    for key, city in cities.items():
        here = key == chosen_city
        names += option(key, city["name"], here)
        cameras = "" if here else option("", "Choose a camera…", True)
        cameras += "".join(option(s["name"], s["name"], here and s["name"] == chosen_camera)
                           for s in city["sources"])
        cameras += option(ALL, f"All cameras, {seconds} seconds each",
                          here and chosen_camera == ALL)
        # One list per city. Browsers don't send a disabled one, so only the list of the
        # city that is picked counts.
        key = html.escape(key)
        lists += f"""<div data-city="{key}"{"" if here else " hidden"}>
<label for="camera-{key}">Camera</label>
<select name="camera" id="camera-{key}" autocomplete="off" required{"" if here else " disabled"}>
{cameras}</select></div>
"""
    return f"""<section><h2>City and camera</h2>
<label for="city">City</label>
<select name="city" id="city" autocomplete="off">{names}</select>
{lists}<p class="soft">If a camera goes down, the frame shows another from the same city.</p>
{button}</section>"""


def camera_status(cities):
    """What the frame is showing and why, as (text, whether something is wrong)."""
    key, camera, _ = chosen(cities)
    city = cities[key]["name"]
    playing, down = player_report(cities)

    if len(down) == len(cities[key]["sources"]):
        return (f"No {city} camera is working right now. The frame keeps trying.", True)
    if camera == ALL and playing:
        skipped = f" Skipping {' and '.join(down)}: down right now." if down else ""
        return f"Showing {playing}.{skipped}", bool(down)
    if playing == camera:
        return f"Showing {camera}.", False
    if camera in down and playing:
        return (f"{camera} is down right now, so the frame is showing {playing} instead. "
                "To try your choice again, tap Save.", True)
    if camera in down:
        return f"{camera} is down right now. Trying another {city} camera…", True
    name = f"the {city} cameras" if camera == ALL else camera
    return f"Connecting to {name}… This can take a minute.", False


def page(error="", body=""):
    boxes = ""
    if error:
        boxes += f'<section class="bad" role="alert"><p>{html.escape(error)}</p></section>'
    return document(f"<h1>{html.escape(socket.gethostname())} frame</h1>{boxes}{body}")


def home_page(frame, cities, error=""):
    """For the home network: must not ask for or show any password."""
    text, wrong = camera_status(cities)
    wifi = frame.home_wifi()
    network = f"the Wi-Fi network “{wifi}”" if wifi else "your home network"
    return page(error or frame.message, f"""
<section id="status" class="{"bad" if wrong else "note"}" role="status">
<p>{html.escape(text)}</p></section>
<form method="post" action="/">{camera_card(cities, "<button>Save</button>")}</form>
<form method="post" action="/hotspot"><section><h2>Hotspot</h2>
<p>The frame is on {html.escape(network)}.</p>
<p class="soft">To change that, turn on the frame's own hotspot and join it with
your phone. The picture stops until you finish, or for about {HOTSPOT_TIME // 60} minutes.</p>
<button>Turn on hotspot</button></section></form>
<script>{CAMERA_SCRIPT}{STATUS_SCRIPT}</script>""")


def hotspot_page(frame, cities, error=""):
    saved = frame.saved_name()
    networks = option("keep", f"Keep {saved}", True) if saved else ""
    networks += "".join(option(f"ssid:{n}", n, False) for n in frame.networks)
    networks += option("other", "Another network…", False)
    return page(error or frame.message, f"""
<form method="post" action="/">{camera_card(cities)}
<section><h2>Wi-Fi</h2>
<select name="wifi" id="wifi" aria-label="Wi-Fi network">{networks}</select>
<div id="other"><label for="ssid">Network name</label>
<input name="ssid" id="ssid" autocapitalize="none" autocorrect="off" autocomplete="off"></div>
<div id="secret"><label for="password">Wi-Fi password</label>
<input name="password" id="password" type="password" autocomplete="off">
<label class="check"><input type="checkbox" id="show">Show password</label>
<p class="soft">2.4 GHz networks only. A new network replaces the saved one.</p></div>
</section>
<button>Save and connect</button></form>
<script>{CAMERA_SCRIPT}{SCRIPT}</script>""")


def starting_page():
    return document(f"""<h1>Starting the hotspot</h1>
<section><ol><li>In about half a minute, join the Wi-Fi network
<strong>{html.escape(hotspot_name())}</strong>. Its password is on the frame's label and
screen.</li>
<li>The setup page should open by itself. If not, go to
<strong>http://{HOTSPOT_IP}</strong>.</li></ol></section>""")


def connecting_page(name):
    return document(f"""<h1>Connecting to {html.escape(name)}</h1>
<section><p>The picture should appear within a few minutes.</p>
<p>The {html.escape(hotspot_name())} network turns off now. If it comes back in a minute
or two, the connection failed: join it again to retry.</p></section>""")


class BadInput(Exception):
    pass


def wanted_view(form, cities):
    city, camera = form.get("city"), form.get("camera")
    if city not in cities or camera not in [ALL, *(s["name"] for s in cities[city]["sources"])]:
        raise BadInput("Choose a city, then one of its cameras.")
    return city, camera


def wanted_wifi(form, networks):
    """The network to connect to, as join()'s arguments, or None to keep the saved one."""
    choice, password = form.get("wifi", "keep"), form.get("password", "")
    if choice == "keep":
        return None
    ssid = form.get("ssid", "") if choice == "other" else choice.removeprefix("ssid:")
    if not 1 <= len(ssid.encode()) <= 32 or not ssid.isprintable():
        raise BadInput("Enter the network's name, up to 32 characters.")
    if not password and networks.get(ssid):
        raise BadInput(f"Enter the password for “{ssid}”.")
    if password and not re.fullmatch(r"[ -~]{8,63}|[0-9A-Fa-f]{64}", password):
        raise BadInput("A Wi-Fi password has 8 to 63 characters.")
    return ssid, password, ssid not in networks


class Server(ThreadingHTTPServer):
    """Turns connections away while MAX_CONNECTIONS are open."""

    def __init__(self, *args):
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(*args)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def make_handler(frame, cities):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *args):
            pass

        def send(self, body, status=200, kind="text/html"):
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            # Other websites must not show this page inside theirs to steal taps.
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(data)

        def redirect(self, url):
            self.send_response(302)
            self.send_header("Location", url)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def on_hotspot(self):
            subnet = HOTSPOT_IP.rpartition(".")[0] + "."
            return frame.hotspot and self.client_address[0].startswith(subnet)

        def host_is_ours(self):
            """Was the frame asked for by its own name or address? If not, it is a phone's
            test page, or another website that pointed its name at the frame."""
            try:
                host = urlsplit("//" + self.headers.get("Host", "")).hostname
            except ValueError:
                return False
            name = socket.gethostname().lower()
            return host in (self.connection.getsockname()[0], name, f"{name}.local")

        def do_GET(self):
            hotspot = self.on_hotspot()
            path = self.path.partition("?")[0]
            if not self.host_is_ours() or (hotspot and path != "/"):
                # On the hotspot, this makes phones open the page by themselves.
                return self.redirect(f"http://{self.connection.getsockname()[0]}/")
            if path == "/status":
                text, wrong = camera_status(cities)
                return self.send(json.dumps({"text": text, "wrong": wrong}),
                                 kind="application/json")
            if path != "/":
                return self.send_error(404)
            if hotspot:
                frame.last_visit = time.monotonic()
                return self.send(hotspot_page(frame, cities))
            self.send(home_page(frame, cities))

        def do_POST(self):
            hotspot = self.on_hotspot()
            length = self.headers.get("Content-Length", "")
            if not length.isdigit() or int(length) > 4096:
                return self.send_error(400)
            text = self.rfile.read(int(length)).decode("utf-8", "replace")
            form = {k: v[0] for k, v in parse_qs(text, keep_blank_values=True).items()}
            # There is no password at home, so refuse posts from other websites.
            # Browsers always name the website a post comes from.
            origin = self.headers.get("Origin")
            if not self.host_is_ours() or origin not in (None, f"http://{self.headers['Host']}"):
                return self.send_error(403)
            if hotspot and self.path == "/":
                return self.save_on_hotspot(form)
            if not hotspot and self.path == "/":
                return self.save_at_home(form)
            if not hotspot and self.path == "/hotspot":
                log.info("hotspot asked for on the page")
                frame.message = ""
                frame.hotspot_wanted.set()
                return self.send(starting_page())
            self.send_error(404)

        def save_view(self, city, camera):
            """Returns whether that changed anything."""
            *before, seconds = chosen(cities)
            if [city, camera] == before:
                return False
            write_settings(city, "" if camera == ALL else camera,
                           seconds if camera == ALL else 0)
            log.info("chosen: %s, %s", city, camera)
            return True

        def save_at_home(self, form):
            """Changes the camera only: anything about Wi-Fi is ignored here."""
            try:
                view = wanted_view(form, cities)
            except BadInput as error:
                return self.send(home_page(frame, cities, error=str(error)), 400)
            frame.message = ""
            # Saving a camera that is down again means: try it now.
            if self.save_view(*view) or camera_status(cities)[1]:
                old_player = read_status().get("pid")
                player("restart")
                frame.announce(old_player)
            self.redirect("/")

        def save_on_hotspot(self, form):
            frame.last_visit = time.monotonic()
            try:
                view = wanted_view(form, cities)
                wifi = wanted_wifi(form, frame.networks)
                name = wifi[0] if wifi else frame.saved_name()
                if not name:
                    raise BadInput("Choose a Wi-Fi network.")
            except BadInput as error:
                return self.send(hotspot_page(frame, cities, error=str(error)), 400)
            frame.message = ""
            frame.picked = self.save_view(*view) or frame.picked
            # First, in case the phone leaves before the answer. REPLY_TIME gives the
            # answer time to arrive.
            frame.requests.put(wifi)
            self.send(connecting_page(name))

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", action="store_true",
                        help="print what to write on the frame's label, then exit")
    parser.add_argument("--forget-wifi", action="store_true",
                        help="forget the saved Wi-Fi, so that the hotspot starts, then exit")
    args = parser.parse_args()
    if args.label:
        print(f"Wi-Fi name:      {hotspot_name()}\n"
              f"Password:        {frame_password()}\n"
              f"Then open:       http://{HOTSPOT_IP}\n"
              f"On home Wi-Fi:   http://{socket.gethostname()}.local")
        return

    if args.forget_wifi:
        print("Forgetting the saved Wi-Fi. The hotspot starts in about two minutes.", flush=True)
        forget_wifi()
        return

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cities = load_cities()
    frame = Frame(cities)
    server = Server(("", 80), make_handler(frame, cities))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    frame.watch()


if __name__ == "__main__":
    main()
