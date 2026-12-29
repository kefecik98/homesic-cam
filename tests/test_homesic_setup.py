import html
import json
import os
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import homesic_setup as setup

CITIES = setup.load_cities()
ARCH = CITIES["stlouis"]["sources"][0]["name"]
RIVER = CITIES["stlouis"]["sources"][2]["name"]
SECRET = "correct horse"


class FakeNetworkManager:
    """Stands in for nmcli(): saved profiles, and which networks accept us."""

    def __init__(self, saved, works):
        self.saved = {f"id-{ssid}": ssid for ssid in saved}
        self.works, self.active = set(works), None

    def __call__(self, *args, timeout=90):
        args = [a for a in args if a not in ("--wait", "30", "60")]
        if args[:2] == ["connection", "add"]:
            ssid = args[args.index("ssid") + 1]
            self.saved[f"new-{ssid}"] = ssid
        elif args[:2] == ["connection", "up"]:
            self.active = None
            if args[2] not in self.works:
                raise setup.NetworkError("Secrets were required, but not provided")
            self.active = args[2]
        elif args[:2] == ["connection", "delete"]:
            if self.saved.pop(args[2], None) is None:
                raise setup.NetworkError("unknown connection")
        elif "UUID,TYPE,NAME" in args:
            return "lo-id:loopback:lo\n" + "".join(
                f"{uuid}:802-11-wireless:any name\n" for uuid in self.saved)
        elif "-g" in args:
            return self.saved[args[-1]] + "\n"
        elif "SIGNAL,SECURITY,SSID" in args:
            return "40:WPA2:Far\n90:WPA2:My\\: home\n70::Cafe\n60:WPA2:My\\: home\n50:WPA2:\n"
        return ""


class SetupTest(unittest.TestCase):
    """Runs against temporary files, a fake NetworkManager and no real waiting."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.player = mock.Mock()
        self.nm = FakeNetworkManager(["Old"], ["id-Old", "new-New"])
        for name, value in {
            "SETTINGS": self.dir / "env", "PASSWORD_FILE": self.dir / "password",
            "STATUS": self.dir / "status.json", "REPLY_TIME": 0, "player": self.player, "show": mock.Mock(),
            "nmcli": lambda *a, **k: self.nm(*a, **k),
            "online": lambda: self.nm.active is not None,
        }.items():
            patch = mock.patch.object(setup, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(setup.time, "sleep")
        patch.start()
        self.addCleanup(patch.stop)
        logs = self.assertLogs(setup.log)
        self.logs = logs.__enter__()
        self.addCleanup(logs.__exit__, None, None, None)
        setup.log.info("start")
        setup.write_settings("stlouis", "", 0)


class FilesTest(SetupTest):
    def test_settings_survive_a_round_trip(self):
        for city, data in CITIES.items():
            for source in data["sources"]:
                setup.write_settings(city, source["name"], 0)
                self.assertEqual(setup.read_settings(),
                                 {"CITY": city, "CAMERA": source["name"], "ROTATE": "0"})

    def test_camera_names_are_safe_in_a_systemd_file(self):
        for city in CITIES.values():
            for source in city["sources"]:
                self.assertNotRegex(source["name"], r"['\"\\\n|]")

    def test_password_is_strong_private_and_kept(self):
        password = setup.frame_password()
        self.assertRegex(password, r"^[a-z2-9]{4}-[a-z2-9]{4}-[a-z2-9]{4}$")
        self.assertEqual(setup.frame_password(), password)
        self.assertEqual(setup.PASSWORD_FILE.stat().st_mode & 0o777, 0o600)


class NetworkTest(SetupTest):
    def test_scan_is_strongest_first_without_repeats(self):
        found = setup.scan()
        self.assertEqual(list(found), ["My: home", "Cafe", "Far"])
        self.assertEqual(found["Cafe"], False)

    def test_new_network_replaces_the_saved_one(self):
        self.assertEqual(setup.join("New", SECRET, False), "")
        self.assertEqual(list(self.nm.saved.values()), ["New"])

    def test_failed_network_is_forgotten_and_the_old_one_kept(self):
        self.assertIn("Bad", setup.join("Bad", SECRET, False))
        self.assertEqual(list(self.nm.saved.values()), ["Old"])

    def test_new_password_for_the_same_network(self):
        self.nm.works = {"new-Old"}
        self.assertEqual(setup.join("Old", SECRET, False), "")
        self.assertEqual(list(self.nm.saved), ["new-Old"])

    def test_wifi_can_be_forgotten_entirely(self):
        with mock.patch.object(setup.signal, "signal"), \
                mock.patch.object(setup.subprocess, "run") as run:
            setup.forget_wifi()
        self.assertEqual(self.nm.saved, {})
        self.assertEqual(run.call_args.args[0][0], "fstrim")

    def test_online_reads_the_default_route(self):
        head = "Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"
        local = "wlan0 002AA8C0 00000000 0001 0 0 600 00FFFFFF 0 0 0\n"
        default = "wlan0 00000000 012AA8C0 0003 0 0 600 00000000 0 0 0\n"
        for text, expected in ((head, False), (head + local, False), (head + default, True)):
            routes = self.dir / "route"
            routes.write_text(text)
            with mock.patch.object(setup, "ROUTES", routes):
                self.assertEqual(REAL_ONLINE(), expected)

    def test_errors_never_contain_the_password(self):
        slow = subprocess.TimeoutExpired(["nmcli", SECRET], 1)
        with mock.patch.object(setup.subprocess, "run", side_effect=slow):
            with self.assertRaises(setup.NetworkError) as caught:
                REAL_NMCLI("connection", "add", SECRET)
        self.assertNotIn(SECRET, repr(caught.exception))
        self.assertIsNone(caught.exception.__cause__)


class HotspotTest(SetupTest):
    def setUp(self):
        super().setUp()
        self.nm.works.add(setup.HOTSPOT)
        self.frame = setup.Frame(CITIES)

    def test_retries_the_saved_wifi_by_itself(self):
        with mock.patch.object(setup, "HOTSPOT_TIME", -1), \
                mock.patch.object(self.frame.requests, "get", side_effect=queue.Empty):
            self.frame.get_online()
        self.assertEqual(self.nm.active, "id-Old")
        self.assertEqual([c.args[0] for c in self.player.call_args_list], ["stop", "start"])
        self.assertFalse(self.frame.hotspot)

    def session(self, *wanted):
        """Run one hotspot session in which someone saves this. Returns its result."""
        with mock.patch.object(self.frame, "next_request", return_value=wanted or None):
            return self.frame.hotspot_session()

    def test_wrong_password_brings_the_hotspot_back_with_a_message(self):
        self.assertFalse(self.session("Bad", SECRET, False))
        self.assertIn("Bad", self.frame.message)
        self.assertTrue(self.session("New", SECRET, False))
        self.assertIn("Bad", setup.show.call_args_list[-2].args[0])
        self.assertEqual(self.frame.message, "")
        self.assertEqual(list(self.nm.saved.values()), ["New"])

    def test_old_save_does_not_leak_into_the_next_session(self):
        self.frame.requests.put(("Bad", SECRET, False))
        self.assertTrue(self.session())
        self.assertTrue(self.frame.requests.empty())
        self.assertEqual(self.nm.active, "id-Old")

    def test_asking_for_the_hotspot_while_online_starts_it_once(self):
        self.nm.active = "id-Old"
        self.frame.hotspot_wanted.set()
        waits = []

        def wait(event, timeout):
            waits.append(event.is_set())
            if len(waits) == 2:
                raise KeyboardInterrupt
            return waits[-1]

        with mock.patch.object(threading.Event, "wait", wait), \
                mock.patch.object(self.frame, "next_request", return_value=None), \
                self.assertRaises(KeyboardInterrupt):
            self.frame.watch()
        self.assertEqual(waits, [True, False])
        self.assertIn("Wi-Fi setup", setup.show.call_args_list[0].args[0])
        self.assertEqual([c.args[0] for c in self.player.call_args_list],
                         ["start", "stop", "start"])

    def test_keeps_trying_when_the_hotspot_itself_fails(self):
        self.nm.works = {"id-Old"}
        self.frame.get_online()
        self.assertEqual(self.nm.active, "id-Old")

    def test_password_is_not_logged(self):
        self.session("New", SECRET, False)
        self.session("Bad", SECRET, False)
        self.assertNotIn(SECRET, "\n".join(self.logs.output))


class StatusTest(SetupTest):
    NAMES = [s["name"] for s in CITIES["stlouis"]["sources"]]

    def status(self, playing=None, down=(), view=f"stlouis|{ARCH}"):
        setup.STATUS.write_text(json.dumps(
            {"view": view, "playing": playing, "down": list(down)}))
        return setup.camera_status(CITIES)

    def test_chosen_camera_is_on(self):
        self.assertEqual(self.status(ARCH), (f"Showing {ARCH}.", False))

    def test_chosen_camera_is_down_and_another_is_on(self):
        text, wrong = self.status(RIVER, [ARCH])
        self.assertTrue(wrong)
        self.assertIn(f"{ARCH} is down right now, so the frame is showing {RIVER}", text)

    def test_chosen_camera_is_down_and_the_next_is_not_on_yet(self):
        text, wrong = self.status(None, [ARCH])
        self.assertTrue(wrong)
        self.assertIn("Trying another St. Louis camera", text)

    def test_every_camera_is_down(self):
        text, wrong = self.status(None, self.NAMES)
        self.assertTrue(wrong)
        self.assertIn("No St. Louis camera is working", text)

    def test_status_from_before_the_last_save_is_ignored(self):
        text, wrong = self.status("x", [ARCH], view="chicago|x")
        self.assertEqual((text[:13], wrong), ("Connecting to", False))

    def test_rotation_names_what_it_skips(self):
        setup.write_settings("stlouis", "", 60)
        self.assertEqual(self.status(ARCH, view="stlouis|*"), (f"Showing {ARCH}.", False))
        text, wrong = self.status(ARCH, [RIVER], view="stlouis|*")
        self.assertTrue(wrong)
        self.assertIn(f"Skipping {RIVER}", text)

    def test_strange_files_are_harmless(self):
        view = f"stlouis|{ARCH}"
        for text in ("", "[]", "5", "{", "[" * 4000, json.dumps({"view": view, "playing": [1], "down": 5}),
                     json.dumps({"view": view, "playing": "<b>evil", "down": [{}, "<b>evil"]})):
            setup.STATUS.write_text(text)
            self.assertEqual(setup.camera_status(CITIES)[0][:13], "Connecting to", text[:60])
        setup.STATUS.unlink()
        secret = self.dir / "secret"
        secret.write_text(json.dumps({"view": view, "playing": ARCH}))
        setup.STATUS.symlink_to(secret)
        self.assertEqual(setup.read_status(), {})
        setup.STATUS.unlink()
        os.mkfifo(setup.STATUS)  # must not wait for a writer
        self.assertEqual(setup.read_status(), {})


class ScreenTest(SetupTest):
    """What the frame's own screen says."""

    def setUp(self):
        super().setUp()
        self.frame = setup.Frame(CITIES)
        self.nm.works.add(setup.HOTSPOT)

    def shown(self):
        return [c.args[0] for c in setup.show.call_args_list]

    def pick(self, *reports):
        """Pick the Arch while the player with pid 1 is on, then have a new player report
        each of these (playing, down) in turn."""
        view = f"stlouis|{ARCH}"
        answers = [{"view": view, "playing": ARCH, "down": [], "pid": 1}, {}] + [
            {"view": view, "playing": p, "down": d, "pid": 2} for p, d in reports]
        # Each look at the status reads it twice: for the pid, then for the rest.
        reads = iter([answers[0], answers[1], *(a for a in answers[1:] for _ in range(2))])
        with mock.patch.object(setup, "read_status", lambda: next(reads)):
            self.frame.watch_pick(self.frame.pick, 1)

    def test_says_that_the_picked_camera_is_down_until_another_is_on(self):
        self.pick((None, []), (None, [ARCH]), (None, [ARCH]), (RIVER, [ARCH]))
        first, last = self.shown()
        self.assertIn(ARCH, first)
        self.assertIn("is down right now", first)
        self.assertEqual(last, "")

    def test_says_nothing_when_the_picked_camera_works(self):
        self.pick((None, []), (ARCH, []))
        self.assertEqual(self.shown(), [])

    def test_a_notice_never_replaces_the_hotspot_instructions(self):
        old = self.frame.pick
        with mock.patch.object(self.frame, "next_request", return_value=None):
            self.frame.get_online()
        setup.show.reset_mock()
        self.frame.say(old, "too late")
        self.assertEqual(self.shown(), [])

    def test_hotspot_shows_its_name_password_and_address(self):
        for asked_for in (True, False):
            setup.show.reset_mock()
            if asked_for:
                self.frame.hotspot_wanted.set()
            with mock.patch.object(self.frame, "next_request", return_value=None):
                self.frame.get_online()
            text = self.shown()[0]
            for part in (setup.hotspot_name(), setup.frame_password(), "http://10.42.0.1"):
                self.assertIn(part, text)

    def test_camera_picked_on_the_hotspot_is_announced_once(self):
        self.frame.announce = mock.Mock()
        self.frame.picked = True
        for _ in range(2):
            with mock.patch.object(self.frame, "next_request", return_value=None):
                self.frame.get_online()
        self.frame.announce.assert_called_once_with()

    def test_text_fits_the_screen(self):
        # 1920x1080 with a 16x32 font
        lines = setup.instructions(["W" * 32], "Couldn't connect to “" + "W" * 32 + "”. Check the "
                                   "password, and that it is a 2.4 GHz network.").splitlines()
        self.assertLessEqual(len(lines), 33)
        self.assertLessEqual(max(map(len, lines)), 120)


class PageTest(SetupTest):
    def setUp(self):
        super().setUp()
        self.frame = setup.Frame(CITIES)
        self.frame.announce = mock.Mock()
        self.server = setup.Server(("127.0.0.1", 0), setup.make_handler(self.frame, CITIES))
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def ask(self, path="/", form=None, host=None, origin=None):
        """Returns (status, body or redirect target)."""
        class Stay(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                return None
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}", data,
            {k: v for k, v in (("Host", host), ("Origin", origin)) if v})
        try:
            with urllib.request.build_opener(Stay).open(request, timeout=5) as answer:
                return answer.status, answer.read().decode()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.headers.get("Location") or error.read().decode()

    def use_hotspot(self):
        self.frame.hotspot = True
        patch = mock.patch.object(setup, "HOTSPOT_IP", "127.0.0.1")
        patch.start()
        self.addCleanup(patch.stop)

    def save(self, **form):
        return self.ask(form={"city": "stlouis", "camera": RIVER, "wifi": "keep", **form})

    def lists(self):
        """Each city's camera list on the page: (shown and sent, the selected camera)."""
        found = {}
        for city, rest in re.findall(r'<div data-city="(\w+)"(.*?)</div>', self.ask()[1], re.S):
            hidden, disabled = rest.startswith(" hidden>"), "required disabled>" in rest
            self.assertEqual(hidden, disabled)
            found[city] = not hidden, html.unescape(
                re.search(r'value="([^"]*)" selected', rest)[1])
        return found

    def test_only_the_chosen_citys_cameras_are_offered(self):
        self.assertEqual(self.lists(), {"stlouis": (True, ARCH), "chicago": (False, "")})
        self.save(city="chicago", camera="*")
        self.assertEqual(self.lists(), {"stlouis": (False, ""), "chicago": (True, "*")})

    def test_camera_change_is_saved_and_restarts_the_player(self):
        self.assertEqual(self.save(), (302, "/"))
        self.assertEqual(setup.read_settings()["CAMERA"], RIVER)
        self.player.assert_called_once_with("restart")
        self.frame.announce.assert_called_once()
        self.assertEqual(self.lists(), {"stlouis": (True, RIVER), "chicago": (False, "")})

    def test_rotation_can_be_chosen(self):
        self.save(city="chicago", camera="*")
        self.assertEqual(setup.read_settings(), {"CITY": "chicago", "CAMERA": "", "ROTATE": "60"})

    def test_page_says_that_the_camera_is_down_and_saving_retries_it(self):
        setup.STATUS.write_text(json.dumps(
            {"view": f"stlouis|{ARCH}", "playing": RIVER, "down": [ARCH]}))
        self.assertIn("is down right now", self.ask()[1])
        answer = json.loads(self.ask("/status")[1])
        self.assertTrue(answer["wrong"])
        self.assertIn("is down right now", answer["text"])
        self.save(camera=ARCH)
        self.player.assert_called_once_with("restart")

    def test_checking_the_status_never_runs_nmcli(self):
        with mock.patch.object(setup, "nmcli", side_effect=AssertionError):
            self.assertEqual(self.ask("/status")[0], 200)

    def test_saving_without_a_change_leaves_the_picture_alone(self):
        self.save(camera=ARCH)
        self.player.assert_not_called()
        self.frame.announce.assert_not_called()

    def test_home_page_has_no_passwords_and_cannot_change_wifi(self):
        body = self.ask()[1] + self.ask("/hotspot", form={})[1]
        self.assertNotIn(setup.frame_password(), body)
        self.assertNotIn('type="password"', body)
        self.assertEqual(self.save(wifi="other", ssid="Evil", password=SECRET), (302, "/"))
        self.assertTrue(self.frame.requests.empty())

    def test_hotspot_can_be_started_from_home(self):
        status, body = self.ask("/hotspot", form={})
        self.assertEqual(status, 200)
        self.assertIn(setup.hotspot_name(), body)
        self.assertTrue(self.frame.hotspot_wanted.is_set())

    def test_other_websites_cannot_post_here(self):
        ours = f"127.0.0.1:{self.server.server_port}"
        for path in ("/", "/hotspot"):
            form = {"city": "stlouis", "camera": RIVER}
            for host, origin in ((ours, "http://evil.example"), (ours, "null"),
                                 ("evil.example", "http://evil.example"),
                                 ("chi.evil.example", None)):
                self.assertEqual(self.ask(path, form, host, origin)[0], 403, (path, host, origin))
        self.assertEqual(setup.read_settings()["CAMERA"], "")
        self.assertFalse(self.frame.hotspot_wanted.is_set())
        self.player.assert_not_called()

    def test_the_frames_own_page_can_post_by_name_or_address(self):
        name = setup.socket.gethostname()
        for host in (f"127.0.0.1:{self.server.server_port}", name, f"{name}.local"):
            self.assertEqual(self.ask("/", {"city": "stlouis", "camera": RIVER}, host,
                                      f"http://{host.lower()}")[0], 302, host)

    def test_other_names_for_the_frame_lead_to_its_address(self):
        self.assertEqual(self.ask(host="chi.localdomain"), (302, "http://127.0.0.1/"))

    def test_wifi_details_are_passed_on(self):
        self.use_hotspot()
        self.frame.networks = {"Home": True, "Cafe": False}
        status, body = self.save(wifi="ssid:Home", password=SECRET)
        self.assertEqual(status, 200)
        self.assertNotIn(SECRET, body)
        self.assertEqual(self.frame.requests.get_nowait(), ("Home", SECRET, False))

    def test_wifi_change_survives_the_phone_leaving_early(self):
        self.use_hotspot()
        with mock.patch.object(setup, "connecting_page", side_effect=ConnectionError), \
                mock.patch.object(self.server, "handle_error"), \
                self.assertRaises(OSError):
            self.save(wifi="other", ssid="Attic", password=SECRET)
        self.assertEqual(self.frame.requests.get_nowait()[0], "Attic")

    def test_unlisted_network_is_treated_as_hidden(self):
        self.use_hotspot()
        self.save(wifi="other", ssid="Attic", password=SECRET)
        self.assertEqual(self.frame.requests.get_nowait(), ("Attic", SECRET, True))

    def test_bad_input_is_refused(self):
        self.use_hotspot()
        self.frame.networks = {"Home": True}
        for form in ({"city": "paris"}, {"camera": "x"}, {"camera": ""}, {"city": "chicago"},
                     {"wifi": "other", "ssid": ""},
                     {"wifi": "other", "ssid": "x" * 33}, {"wifi": "other", "ssid": "a\nb"},
                     {"wifi": "ssid:Home"}, {"wifi": "ssid:Home", "password": "short"},
                     {"wifi": "ssid:Home", "password": "line\nbreak"}):
            self.assertEqual(self.save(**form)[0], 400, form)
        self.assertTrue(self.frame.requests.empty())
        self.assertEqual(setup.read_settings()["CAMERA"], "")

    def test_names_are_escaped(self):
        self.use_hotspot()
        self.frame.networks = {'<script>"': True}
        self.assertNotIn('<script>"', self.ask()[1])

    def test_phone_test_pages_lead_to_the_setup_page(self):
        self.use_hotspot()
        for host in ("connectivitycheck.gstatic.com", "captive.apple.com", "[bad"):
            self.assertEqual(self.ask("/generate_204", host=host), (302, "http://127.0.0.1/"))
        self.assertEqual(self.ask("/generate_204", host="127.0.0.1")[0], 302)
        status, body = self.ask(host="127.0.0.1")
        self.assertEqual(status, 200)
        self.assertIn("Wi-Fi password", body)

    def test_too_many_connections_are_turned_away_and_then_recover(self):
        address = ("127.0.0.1", self.server.server_port)
        held = [socket.create_connection(address, 5) for _ in range(setup.MAX_CONNECTIONS)]
        with socket.create_connection(address, 5) as extra:
            self.assertEqual(extra.recv(1), b"")  # closed without an answer
        for connection in held:
            connection.close()
        for _ in held:  # every slot is free again once its connection has ended
            self.assertTrue(self.server.slots.acquire(timeout=5))
        for _ in held:
            self.server.slots.release()
        self.assertEqual(self.ask()[0], 200)

    def test_other_paths_do_not_exist_at_home(self):
        self.assertEqual(self.ask("/x")[0], 404)


REAL_ONLINE, REAL_NMCLI = setup.online, setup.nmcli

if __name__ == "__main__":
    unittest.main()
