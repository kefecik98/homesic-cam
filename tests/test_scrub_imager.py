import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "install"))
import scrub_imager as scrub

HASH = "$y$j9T$made.up/hash"
KEY = "rpuak_MadeUp123"


class ScrubTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def imager(self, quoted):
        """What Imager writes, with this Wi-Fi password as it appears in the YAML."""
        self.write(scrub.WIFI_FILE, "network:\n  wifis:\n    wlan0:\n      access-points:\n"
                   f'        "Home":\n          password: {quoted}\n      optional: true\n')
        self.write(scrub.USER_FILE, f'hostname: chi\nuser:\n  passwd: "{HASH}"\n'
                   f"runcmd:\n  - [ sh, -c, \"printf '{KEY}' > auth.key\" ]\n")

    def names(self, paths):
        return sorted(str(p.relative_to(self.root)) for p in paths)

    def test_every_copy_is_blanked_and_the_rest_is_kept(self):
        self.imager('"made up wifi"')
        log = self.write("var/log/cloud-init.log", "before made up wifi after\n")
        data = self.write("var/lib/cloud/instances/i/user-data.txt", f"{HASH} {KEY} name: ke\n")
        live = self.write("etc/netplan/90-NM-1.yaml", 'password: "made up wifi"\n')
        self.write("etc/shadow", f"ke:{HASH}:1\n")
        blanked, left = scrub.scrub(self.root)
        self.assertEqual(self.names(blanked), [
            scrub.WIFI_FILE, scrub.USER_FILE, "var/lib/cloud/instances/i/user-data.txt",
            "var/log/cloud-init.log"])
        self.assertEqual(log.read_text(), "before xxxxxxxxxxxx after\n")
        self.assertRegex(data.read_text(), r"^x+ x+ name: ke\n$")
        self.assertIn("hostname: chi", (self.root / scrub.USER_FILE).read_text())
        # What the Pi itself uses must not change.
        self.assertEqual(live.read_text(), 'password: "made up wifi"\n')
        self.assertIn(HASH, (self.root / "etc/shadow").read_text())
        self.assertEqual(self.names(left), ["etc/netplan/90-NM-1.yaml"])

    def test_a_copy_somewhere_unexpected_is_reported(self):
        self.imager("made-up-wifi")
        self.write("home/ke/notes", "made-up-wifi")
        self.assertEqual(self.names(scrub.scrub(self.root)[1]), ["home/ke/notes"])

    def test_passwords_with_special_characters(self):
        value = 'a"b\\c é123'
        for quoted in ('"a\\"b\\\\c é123"', "'a\"b\\c é123'"):
            self.imager(quoted)
            copies = [self.write(f"var/lib/cloud/{n}", text) for n, text in enumerate(
                (value, 'a\\"b\\\\c é123', 'a\\"b\\\\c \\u00e9123', repr(value)))]
            scrub.scrub(self.root)
            for copy in copies:
                self.assertRegex(copy.read_text(), r"^'?x+'?$", quoted)

    def test_second_run_changes_nothing(self):
        self.imager('"made up wifi"')
        scrub.scrub(self.root)
        self.assertEqual(scrub.scrub(self.root), ([], []))

    def test_nothing_to_do_without_imager_files(self):
        self.write("var/log/cloud-init.log", "password: hello there\n")
        self.assertEqual(scrub.scrub(self.root), ([], []))


if __name__ == "__main__":
    unittest.main()
