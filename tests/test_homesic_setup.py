import queue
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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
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
            "REPLY_TIME": 0, "player": self.player, "show": mock.Mock(),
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

    def test_failed_network_is_forgotten_and_the_old_one_returns(self):
        self.assertIn("Bad", setup.join("Bad", SECRET, False))
        self.assertEqual(list(self.nm.saved.values()), ["Old"])
        self.assertEqual(self.nm.active, "id-Old")

    def test_new_password_for_the_same_network(self):
        self.nm.works = {"new-Old"}
        self.assertEqual(setup.join("Old", SECRET, False), "")
        self.assertEqual(list(self.nm.saved), ["new-Old"])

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
        self.frame = setup.Frame()

    def test_retries_the_saved_wifi_by_itself(self):
        with mock.patch.object(setup, "HOTSPOT_TIME", -1), \
                mock.patch.object(self.frame.requests, "get", side_effect=queue.Empty):
            self.frame.get_online()
        self.assertEqual(self.nm.active, "id-Old")
        self.assertEqual([c.args[0] for c in self.player.call_args_list], ["stop", "start"])
        self.assertFalse(self.frame.hotspot)

    def test_wrong_password_brings_the_hotspot_back_with_a_message(self):
        self.nm.works.discard("id-Old")
        self.frame.requests.put(("Bad", SECRET, False))
        self.assertFalse(self.frame.hotspot_session())
        self.assertIn("Bad", self.frame.message)
        self.frame.requests.put(("New", SECRET, False))
        self.assertTrue(self.frame.hotspot_session())
        self.assertIn("Bad", setup.show.call_args_list[-2].args[0])
        self.assertEqual(self.frame.message, "")

    def test_keeps_trying_when_the_hotspot_itself_fails(self):
        self.nm.works = {"id-Old"}
        self.frame.get_online()
        self.assertEqual(self.nm.active, "id-Old")

    def test_password_is_not_logged(self):
        self.frame.requests.put(("New", SECRET, False))
        self.frame.hotspot_session()
        self.assertNotIn(SECRET, "\n".join(self.logs.output))


class PageTest(SetupTest):
    def setUp(self):
        super().setUp()
        self.frame = setup.Frame()
        self.server = setup.Server(("127.0.0.1", 0), setup.make_handler(self.frame, CITIES))
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def ask(self, path="/", form=None, host=None):
        """Returns (status, body or redirect target)."""
        class Stay(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                return None
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}", data,
            {"Host": host} if host else {})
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
        form = {"view": f"stlouis|{RIVER}", "wifi": "keep", **form}
        if not self.frame.hotspot:
            form.setdefault("frame_password", setup.frame_password())
        return self.ask(form=form)

    def test_camera_change_is_saved_and_restarts_the_player(self):
        self.assertEqual(self.save(), (302, "/?saved"))
        self.assertEqual(setup.read_settings()["CAMERA"], RIVER)
        self.player.assert_called_once_with("restart")
        self.assertIn(f'value="stlouis|{RIVER}" selected', self.ask()[1])

    def test_rotation_can_be_chosen(self):
        self.save(view="chicago|*")
        self.assertEqual(setup.read_settings(), {"CITY": "chicago", "CAMERA": "", "ROTATE": "60"})

    def test_saving_without_a_change_leaves_the_picture_alone(self):
        self.save(view=f"stlouis|{ARCH}")
        self.player.assert_not_called()

    def test_home_network_needs_the_frame_password(self):
        for wrong in ("", "nope", "é"):
            status, body = self.save(frame_password=wrong)
            self.assertEqual(status, 403)
            self.assertNotIn(setup.frame_password(), body)
        self.assertEqual(setup.read_settings()["CAMERA"], "")
        self.assertTrue(self.frame.requests.empty())

    def test_wifi_details_are_passed_on(self):
        self.use_hotspot()
        self.frame.networks = {"Home": True, "Cafe": False}
        status, body = self.save(wifi="ssid:Home", password=SECRET)
        self.assertEqual(status, 200)
        self.assertNotIn(SECRET, body)
        self.assertEqual(self.frame.requests.get_nowait(), ("Home", SECRET, False))

    def test_wifi_change_survives_the_phone_leaving_early(self):
        with mock.patch.object(setup, "connecting_page", side_effect=ConnectionError), \
                mock.patch.object(self.server, "handle_error"), \
                self.assertRaises(OSError):
            self.save(wifi="other", ssid="Attic", password=SECRET)
        self.assertEqual(self.frame.requests.get_nowait()[0], "Attic")

    def test_unlisted_network_is_treated_as_hidden(self):
        self.save(wifi="other", ssid="Attic", password=SECRET)
        self.assertEqual(self.frame.requests.get_nowait(), ("Attic", SECRET, True))

    def test_bad_input_is_refused(self):
        self.frame.networks = {"Home": True}
        for form in ({"view": "paris|x"}, {"view": "stlouis|x"}, {"wifi": "other", "ssid": ""},
                     {"wifi": "other", "ssid": "x" * 33}, {"wifi": "other", "ssid": "a\nb"},
                     {"wifi": "ssid:Home"}, {"wifi": "ssid:Home", "password": "short"},
                     {"wifi": "ssid:Home", "password": "line\nbreak"}):
            self.assertEqual(self.save(**form)[0], 400, form)
        self.assertTrue(self.frame.requests.empty())
        self.assertEqual(setup.read_settings()["CAMERA"], "")

    def test_names_are_escaped(self):
        self.frame.networks = {'<script>"': True}
        self.assertNotIn('<script>"', self.ask()[1])

    def test_phone_test_pages_lead_to_the_setup_page(self):
        self.use_hotspot()
        self.assertEqual(self.ask("/generate_204", host="connectivitycheck.gstatic.com"),
                         (302, "http://127.0.0.1/"))
        status, body = self.ask(host="127.0.0.1")
        self.assertEqual(status, 200)
        self.assertNotIn("Frame password", body)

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
