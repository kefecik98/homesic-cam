#!/usr/bin/env python3
"""Blank the credentials that Raspberry Pi Imager leaves behind. Run by install.sh.

Imager writes the Wi-Fi password, a hash of the login password and any Raspberry Pi
Connect key to the boot partition, and cloud-init copies them into its data and log.
This overwrites each copy in place with x's and keeps the rest of those files. Then
it searches the card and lists where the Wi-Fi password is still stored, which should
only be NetworkManager's own settings. Never prints a credential.
"""

import json
import os
import re
import sys
from pathlib import Path

WIFI_FILE, USER_FILE = "boot/firmware/network-config", "boot/firmware/user-data"
COPIES = ("var/lib/cloud", "run/cloud-init", "var/log/cloud-init.log",
          "var/log/cloud-init-output.log")
SEARCHED = ("boot/firmware", "etc", "home", "root", "var/backups", "var/lib/cloud",
            "var/lib/NetworkManager", "var/log", "var/tmp", "tmp")
IN_USE = ("etc/netplan", "etc/NetworkManager/system-connections")


def values(text, keys):
    """The values of these YAML keys, in each way another file may spell them."""
    found = set()
    for raw in re.findall(rf"^\s*(?:{keys}):[ \t]*(\S.*?)[ \t]*$", text, re.M):
        value = raw
        if raw[0] == raw[-1] == '"':
            value = raw[1:-1]
            found.add(value)
            try:
                value = json.loads(raw)
            except ValueError:
                pass
        elif raw[0] == raw[-1] == "'":
            value = raw[1:-1].replace("''", "'")
        found |= {value, json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1],
                  repr(value)[1:-1]}
    # Anything shorter is no credential, and would match by chance.
    return {v.encode() for v in found if len(v) >= 8 and set(v) != {"x"}}


def files(root, tops):
    for top in tops:
        path = root / top
        if path.is_file():
            yield path
        for folder, _, names in os.walk(path):
            for name in names:
                file = Path(folder, name)
                if file.is_file() and not file.is_symlink():
                    yield file


def overwrite(path, secrets):
    """Same length, same place, so that the old text isn't left in free space."""
    data = path.read_bytes()
    clean = data
    for secret in sorted(secrets, key=len, reverse=True):
        clean = clean.replace(secret, b"x" * len(secret))
    if clean != data:
        with open(path, "r+b") as f:
            f.write(clean)
            f.flush()
            os.fsync(f.fileno())
    return clean != data


def scrub(root):
    """Returns (files blanked, files that still hold the Wi-Fi password)."""
    def text(name):
        path = root / name
        return path.read_text(errors="replace") if path.is_file() else ""

    user = text(USER_FILE)
    wifi = values(text(WIFI_FILE), "password")
    secrets = wifi | values(user, "passwd|hashed_passwd|plain_text_passwd")
    secrets |= {key.encode() for key in re.findall(r"rpuak_[A-Za-z0-9]+", user)}
    # The boot files last: they are where the values come from if this is cut short.
    blanked = [path for path in files(root, (*COPIES, WIFI_FILE, USER_FILE))
               if overwrite(path, secrets)]
    left = [path for path in files(root, SEARCHED)
            if wifi and path.stat().st_size < 50_000_000
            and any(secret in path.read_bytes() for secret in wifi)]
    return blanked, left


def main():
    root = Path("/")
    blanked, left = scrub(root)
    for path in blanked:
        print(f"Blanked the credentials in {path}")
    for path in left:
        if any(path.is_relative_to(root / folder) for folder in IN_USE):
            print(f"The Wi-Fi password is in use, in {path} (only root can read it)")
        else:
            print(f"WARNING: the Wi-Fi password is still in {path}", file=sys.stderr)
    if not blanked:
        print("No credentials left over from Raspberry Pi Imager.")


if __name__ == "__main__":
    main()
