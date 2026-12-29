#!/usr/bin/env python3
"""Set up a frame from a phone: its city, camera and Wi-Fi.

Serves one page on port 80. When the frame has no Wi-Fi, this also turns the Pi
into a password-protected hotspot to reach the page through. The Zero W has one
radio, so the hotspot and Wi-Fi take turns. Runs as root, with NetworkManager.
Standard library only.
"""

import argparse
import hmac
import html
import logging
import os
import queue
import re
import secrets
import shlex
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from homesic_cam import load_cities

log = logging.getLogger("homesic-setup")

# The only folder that systemd lets this service write to.
SETTINGS = Path("/etc/homesic-cam/settings.env")
PASSWORD_FILE = Path("/etc/homesic-cam/password")
PLAYER = "homesic-cam.service"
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
    """Connect to a new network and forget all others. If it fails, forget the new
    one instead and go back. Returns an error message for the user, or ""."""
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
        reconnect()
        return (f"Couldn't connect to “{ssid}”. Check the password, and that it is "
                "a 2.4 GHz network.")
    log.info("connected to %s", ssid)
    for uuid in old:
        nmcli("connection", "delete", uuid)
    os.sync()
    return ""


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
    retry = "".join(f"\n\n\n   {ssid} is tried again every few minutes." for ssid in saved)
    return f"""

   {message or "This frame is not connected to Wi-Fi."}

   To set it up with your phone:


   1.  Join this Wi-Fi network

         Name       {hotspot_name()}
         Password   {frame_password()}


   2.  Open this address in your browser

         http://{HOTSPOT_IP}{retry}
"""


class Frame:
    """What the page and the network loop share."""

    def __init__(self):
        self.hotspot = False
        self.networks = {}
        self.message = ""
        self.last_visit = 0
        self.requests = queue.Queue()  # join()'s arguments, or None to retry the Wi-Fi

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

    def hotspot_session(self):
        """Run the hotspot until someone saves the page or it is time to retry the
        saved Wi-Fi. Returns True once online."""
        player("stop")
        saved = list(saved_wifi().values())
        self.networks = scan() or self.networks
        start_hotspot()
        log.info("hotspot %s is on", hotspot_name())
        started = self.last_visit = time.monotonic()
        self.hotspot = True
        show(instructions(saved, self.message))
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
            return online()
        return reconnect()

    def get_online(self):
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
        show("")
        player("start")

    def watch(self):
        # Clean up in case this was killed while the hotspot was on.
        stop_hotspot()
        player("start")
        offline_since = None
        while True:
            try:
                wanted = self.next_request(timeout=CHECK_EVERY)
                if wanted:
                    self.message = join(*wanted)
                    player("restart")
            except queue.Empty:
                pass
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
button { width: 100%; min-height: 52px; font: inherit; font-weight: 600; color: #fff;
  background: var(--accent); border: 0; border-radius: 12px; }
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


def document(body):
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>homesic-cam</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>{STYLE}</style></head><body><main>{body}</main></body></html>"""


def option(value, label, selected):
    return (f'<option value="{html.escape(value)}"{" selected" if selected else ""}>'
            f"{html.escape(label)}</option>")


def current_view(cities):
    """The saved choice as "city|camera", and the seconds per camera for ALL."""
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
    return f"{city}|{camera}", rotate or ROTATE_DEFAULT


def form_page(frame, cities, hotspot, note="", error=""):
    chosen, seconds = current_view(cities)
    views = ""
    for key, city in cities.items():
        rows = [(s["name"], s["name"]) for s in city["sources"]]
        rows.append((ALL, f"All {city['name']} cameras, {seconds} seconds each"))
        views += f'<optgroup label="{html.escape(city["name"])}">' + "".join(
            option(f"{key}|{value}", label, f"{key}|{value}" == chosen)
            for value, label in rows) + "</optgroup>"

    saved = frame.saved_name()
    networks = option("keep", f"Keep {saved}", True) if saved else ""
    networks += "".join(option(f"ssid:{n}", n, False) for n in frame.networks)
    networks += option("other", "Another network…", False)

    error = error or frame.message
    boxes = ""
    if note:
        boxes += f'<section class="note"><p>{html.escape(note)}</p></section>'
    if error:
        boxes += f'<section class="bad" role="alert"><p>{html.escape(error)}</p></section>'
    login = "" if hotspot else """
<section><h2>Frame password</h2>
<input name="frame_password" type="password" autocomplete="current-password" required
  aria-label="Frame password">
<p class="soft">It is on the frame's label.</p></section>"""
    return document(f"""
<h1>{html.escape(socket.gethostname())} frame</h1>{boxes}
<form method="post" action="/">
<section><h2>City and camera</h2>
<select name="view" aria-label="City and camera">{views}</select>
<p class="soft">If a camera goes down, the frame shows another from the same city.</p>
</section>
<section><h2>Wi-Fi</h2>
<select name="wifi" id="wifi" aria-label="Wi-Fi network">{networks}</select>
<div id="other"><label for="ssid">Network name</label>
<input name="ssid" id="ssid" autocapitalize="none" autocorrect="off" autocomplete="off"></div>
<div id="secret"><label for="password">Wi-Fi password</label>
<input name="password" id="password" type="password" autocomplete="off">
<label class="check"><input type="checkbox" id="show">Show password</label>
<p class="soft">2.4 GHz networks only. A new network replaces the saved one.</p></div>
</section>{login}
<button>Save</button></form>
<script>{SCRIPT}</script>""")


def connecting_page(name, hotspot):
    if hotspot:
        after = (f"The {hotspot_name()} network turns off now. If it comes back in a "
                 "minute or two, the connection failed: join it again to retry.")
    else:
        after = "If that fails, the frame goes back to the network it is on now."
    return document(f"""<h1>Connecting to {html.escape(name)}</h1>
<section><p>The picture should appear within a few minutes.</p>
<p>{html.escape(after)}</p></section>""")


class BadInput(Exception):
    pass


def wanted_view(form, cities):
    city, _, camera = form.get("view", "").partition("|")
    if city not in cities or camera not in [ALL, *(s["name"] for s in cities[city]["sources"])]:
        raise BadInput("Choose a camera from the list.")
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

        def send(self, body, status=200):
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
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

        def do_GET(self):
            hotspot = self.on_hotspot()
            path, _, query = self.path.partition("?")
            if hotspot and (path != "/" or self.headers.get("Host") != HOTSPOT_IP):
                # Phones load a test page on joining; this makes them open ours.
                return self.redirect(f"http://{HOTSPOT_IP}/")
            if path != "/":
                return self.send_error(404)
            frame.last_visit = time.monotonic()
            note = "Saved. The picture changes in about a minute." if query == "saved" else ""
            self.send(form_page(frame, cities, hotspot, note))

        def do_POST(self):
            hotspot = self.on_hotspot()
            length = self.headers.get("Content-Length", "")
            if not length.isdigit() or int(length) > 4096:
                return self.send_error(400)
            text = self.rfile.read(int(length)).decode("utf-8", "replace")
            form = {k: v[0] for k, v in parse_qs(text, keep_blank_values=True).items()}
            frame.last_visit = time.monotonic()
            # The hotspot already asked for the password. On the home Wi-Fi, asking
            # also stops other websites from posting here through your browser.
            given = form.get("frame_password", "").strip().encode()
            if not hotspot and not hmac.compare_digest(given, frame_password().encode()):
                time.sleep(1)
                return self.send(form_page(frame, cities, hotspot,
                                           error="That isn't the frame's password."), 403)
            try:
                city, camera = wanted_view(form, cities)
                wifi = wanted_wifi(form, frame.networks)
            except BadInput as error:
                return self.send(form_page(frame, cities, hotspot, error=str(error)), 400)

            name = wifi[0] if wifi else hotspot and frame.saved_name()
            if hotspot and not name:
                return self.send(form_page(frame, cities, hotspot,
                                           error="Choose a Wi-Fi network."), 400)
            frame.message = ""

            before, seconds = current_view(cities)
            if f"{city}|{camera}" != before:
                write_settings(city, "" if camera == ALL else camera,
                               seconds if camera == ALL else 0)
                log.info("now showing %s: %s", city, camera)
                if not hotspot and not wifi:
                    player("restart")
            if wifi or hotspot:
                # First, in case the phone leaves before the answer. REPLY_TIME
                # gives the answer time to arrive.
                frame.requests.put(wifi)
                self.send(connecting_page(name, hotspot))
            else:
                self.redirect("/?saved")

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", action="store_true",
                        help="print what to write on the frame's label, then exit")
    args = parser.parse_args()
    if args.label:
        print(f"Wi-Fi name:      {hotspot_name()}\n"
              f"Password:        {frame_password()}\n"
              f"Then open:       http://{HOTSPOT_IP}\n"
              f"On home Wi-Fi:   http://{socket.gethostname()}.local")
        return

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    frame = Frame()
    server = Server(("", 80), make_handler(frame, load_cities()))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    frame.watch()


if __name__ == "__main__":
    main()
