#!/usr/bin/env python3
"""Play a city's live cam full screen, forever.

Standard library only; needs Python 3.11+, VLC, and yt-dlp for YouTube sources.
"""

import argparse
import functools
import json
import logging
import os
import shlex
import signal
import subprocess
import sys
import time
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger("homesic-cam")

CITIES_FILE = Path(__file__).resolve().with_name("cities.toml")
USER_AGENT = "Mozilla/5.0 (X11; Linux) homesic-cam"

# The Pi Zero W's hardware decodes H.264 only, and its CPU cannot take over, so
# every format picked here must stay H.264 (avc1). 1080p60 is beyond the rated
# 1080p30 but measured fine; if frames start dropping, lower this to 720.
YOUTUBE_FORMAT = "b[vcodec^=avc1][height<=1080]"

CHECK_EVERY = 60  # seconds between checks that the stream is still advancing
MAX_BAD_CHECKS = 3  # consecutive failed checks before the player is restarted
# YouTube playlist URLs expire after about 6 hours, so restart before that.
MAX_SESSION = 5 * 3600
RETRY_DELAYS = (5, 15, 30, 60)  # seconds, after every source has failed
PLAYER_START = 8  # seconds VLC takes to show a picture on a Zero W
NOTICE = 10  # seconds to leave on the screen that the chosen camera is down
SKIP_FAILED = 600  # when rotating, leave a failed source out for this long


def load_cities(path=CITIES_FILE):
    with open(path, "rb") as f:
        return tomllib.load(f)


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read().decode("utf-8", "replace")


def resolve(source):
    """Return the .m3u8 URL for a source. Raises if there isn't one."""
    kind, url = source["type"], source["url"]
    if kind == "hls":
        return url
    if kind == "dacast":
        query = urllib.parse.urlencode({"contentId": url, "provider": "universe"})
        answer = json.loads(fetch(f"https://playback.dacast.com/content/access?{query}"))
        if not answer.get("hls"):
            raise RuntimeError(f"no stream from Dacast: {answer}")
        return answer["hls"]
    if kind == "youtube":
        wanted = "is_live"
        if title := source.get("title"):
            wanted += f" & title~='{title}'"
        result = subprocess.run(
            [os.environ.get("YT_DLP", "yt-dlp"), "--no-warnings", "--no-playlist",
             "--playlist-items", "1:60",  # live streams are listed first
             "--match-filters", wanted, "-f", YOUTUBE_FORMAT, "-g", url],
            capture_output=True, text=True, timeout=240,  # slow on a Zero W
        )
        lines = result.stdout.split()
        if result.returncode or not lines:
            raise RuntimeError(result.stderr.strip()[-300:] or "no matching live stream")
        return lines[0]
    raise ValueError(f"unknown source type {kind!r}")


def media_playlist(url):
    """Follow a master playlist to its first variant; return the media playlist URL."""
    text = fetch(url)
    if "#EXT-X-STREAM-INF" not in text:
        return url
    variant = next(l for l in text.splitlines() if l.strip() and not l.startswith("#"))
    return urllib.parse.urljoin(url, variant.strip())


def playlist_text(url):
    """Fetch a media playlist, raising if it isn't a live one."""
    text = fetch(url)
    if "#EXTINF" not in text:
        raise RuntimeError("playlist has no video segments")
    if "#EXT-X-ENDLIST" in text:
        raise RuntimeError("stream has ended")
    return text


def player_command(url):
    # --quiet: VLC otherwise logs a harmless HTTP/2 error every second or two, which
    # buries this script's messages and wears the SD card.
    default = "cvlc --quiet --no-audio --no-osd --no-video-title-show --fullscreen --play-and-exit"
    return shlex.split(os.environ.get("PLAYER") or default) + [url]


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def play(url, max_seconds, started=lambda: None):
    """Run the player until it exits, the stream stalls, or max_seconds pass.

    Calls started() once the stream has proved to be live and the player is running.
    Returns True if the session ran its full length.
    """
    playlist = media_playlist(url)
    last = playlist_text(playlist)
    process = subprocess.Popen(player_command(url))
    try:
        started()
        deadline = time.monotonic() + max_seconds
        bad = 0
        while (left := deadline - time.monotonic()) > 0:
            try:
                code = process.wait(min(CHECK_EVERY, left))
                log.warning("player exited with code %s", code)
                return False
            except subprocess.TimeoutExpired:
                pass
            try:
                current = playlist_text(playlist)
                bad = bad + 1 if current == last else 0
                last = current
            except Exception as error:
                bad += 1
                log.warning("stream check failed: %s", error)
            if bad >= MAX_BAD_CHECKS:
                log.warning("stream stalled, restarting player")
                return False
        return True
    finally:
        stop(process)


def write_status(view, playing=None, down=()):
    """Tell the setup page what is on. systemd provides the folder, in memory."""
    folder = os.environ.get("RUNTIME_DIRECTORY")
    if not folder:
        return
    try:
        new = Path(folder, "status.new")
        new.write_text(json.dumps({"view": view, "playing": playing, "down": sorted(down),
                                   "pid": os.getpid()}))
        new.replace(Path(folder, "status.json"))
    except OSError as error:
        log.warning("could not write the status: %s", error)


def run(sources, report=lambda playing=None, down=(): None):
    failures = 0
    index = 0
    down = set()  # names of the sources that failed when last tried
    just_chosen = True  # and nothing has played yet

    def on_air():
        nonlocal just_chosen
        just_chosen = False
        report(source["name"], down)

    while True:
        source = sources[index]
        healthy = False
        down.discard(source["name"])
        report(down=down)
        try:
            log.info("connecting to %s", source["name"])
            url = resolve(source)
            log.info("playing %s", source["name"])
            started = time.monotonic()
            completed = play(url, MAX_SESSION, on_air)
            # A stream that ran for a while and then dropped is worth
            # reconnecting to; one that died at once is not.
            healthy = completed or time.monotonic() - started > 600
        except Exception as error:
            log.warning("%s failed: %s", source["name"], error)
        if healthy:
            index = failures = 0
            continue
        down.add(source["name"])
        report(down=down)
        if just_chosen:  # the setup page is now saying so on the screen
            time.sleep(NOTICE)
            just_chosen = False
        index = (index + 1) % len(sources)
        if index == 0:
            delay = RETRY_DELAYS[min(failures, len(RETRY_DELAYS) - 1)]
            failures += 1
            log.warning("no source is working, retrying in %s s", delay)
            time.sleep(delay)


def rotate(sources, seconds, report=lambda playing=None, down=(): None):
    """Show each source in turn for about this many seconds, forever."""
    links = {}  # source name -> (url, when to look it up again)
    skip_until = {}
    while True:
        shown = False
        for source in sources:
            name = source["name"]
            if time.monotonic() < skip_until.get(name, 0):
                continue
            try:
                # Looking up a YouTube link is slow on a Zero W, so reuse it.
                url, expires = links.get(name, (None, 0))
                if not url or time.monotonic() > expires:
                    log.info("connecting to %s", name)
                    url = resolve(source)
                    links[name] = (url, time.monotonic() + MAX_SESSION)
                log.info("playing %s", name)
                down = {n for n, end in skip_until.items() if time.monotonic() < end}
                if not play(url, seconds + PLAYER_START, lambda: report(name, down)):
                    raise RuntimeError("stopped early")
                shown = True
            except Exception as error:
                log.warning("%s failed: %s", name, error)
                links.pop(name, None)
                skip_until[name] = time.monotonic() + SKIP_FAILED
        if not shown:
            report(down=skip_until)
            log.warning("no source is working, retrying in %s s", RETRY_DELAYS[-1])
            skip_until.clear()
            time.sleep(RETRY_DELAYS[-1])


def preferred_first(sources, name):
    """Move the named source to the front; the rest stay as its fallbacks."""
    if name and name not in [s["name"] for s in sources]:
        log.warning("no camera called %r, using the usual order", name)
    return sorted(sources, key=lambda s: s["name"] != name)


def check(cities):
    """Resolve every source and confirm it is live. Returns the failure count."""
    failed = 0
    for key, city in cities.items():
        for source in city["sources"]:
            try:
                playlist_text(media_playlist(resolve(source)))
                print(f"ok    {key}: {source['name']}")
            except Exception as error:
                failed += 1
                print(f"FAIL  {key}: {source['name']}: {error}")
    return failed


def main():
    cities = load_cities()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--city", default=os.environ.get("CITY"),
                        choices=[*cities, "all"], help="defaults to $CITY")
    parser.add_argument("--camera", metavar="NAME", default=os.environ.get("CAMERA"),
                        help="the source to prefer, by its name in cities.toml; "
                             "defaults to $CAMERA, or else the city's first")
    parser.add_argument("--rotate", type=int, metavar="SECONDS",
                        default=os.environ.get("ROTATE") or 0,
                        help="show every source in turn for this long, instead of "
                             "using them as fallbacks; defaults to $ROTATE")
    parser.add_argument("--check", action="store_true",
                        help="test that the city's streams are live, then exit")
    args = parser.parse_args()
    if args.city not in cities and not (args.city == "all" and args.check):
        parser.error(f"set --city or $CITY to one of: {', '.join(cities)}")

    if args.check:
        chosen = cities if args.city == "all" else {args.city: cities[args.city]}
        sys.exit(1 if check(chosen) else 0)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    # Turn systemd's SIGTERM into an exception so play() stops the player.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    sources = preferred_first(cities[args.city]["sources"], args.camera)
    # The view is written the way the setup page writes it.
    camera = "*" if args.rotate > 0 else sources[0]["name"]
    report = functools.partial(write_status, f"{args.city}|{camera}")
    report()
    if args.rotate > 0:
        rotate(sources, args.rotate, report)
    run(sources, report)


if __name__ == "__main__":
    main()
