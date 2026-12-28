import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import homesic_cam as cam

LIVE = "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:{}\n#EXTINF:4,\nseg.ts\n"


class Stop(BaseException):
    """Breaks out of run()'s endless loop."""


class CitiesTest(unittest.TestCase):
    def test_every_source_is_well_formed(self):
        cities = cam.load_cities()
        self.assertLessEqual({"stlouis", "chicago"}, set(cities))
        for city in cities.values():
            self.assertTrue(city["name"] and city["sources"])
            for source in city["sources"]:
                self.assertIn(source["type"], ("hls", "dacast", "youtube"))
                if source["type"] == "youtube":
                    self.assertTrue(source["url"].endswith("/live"))


class PlaylistTest(unittest.TestCase):
    def test_master_playlist_is_followed(self):
        master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nsource/index.m3u8\n"
        with mock.patch.object(cam, "fetch", return_value=master):
            self.assertEqual(cam.media_playlist("https://x/a/master.m3u8"),
                             "https://x/a/source/index.m3u8")

    def test_ended_stream_is_rejected(self):
        with mock.patch.object(cam, "fetch", return_value=LIVE + "#EXT-X-ENDLIST"):
            with self.assertRaises(RuntimeError):
                cam.playlist_text("u")


class PlayTest(unittest.TestCase):
    def play(self, player, pages, max_seconds):
        with mock.patch.dict(os.environ, PLAYER=player), \
                mock.patch.object(cam, "CHECK_EVERY", 0.05), \
                mock.patch.object(cam, "fetch", side_effect=pages), \
                mock.patch.object(cam, "stop", wraps=cam.stop) as stop:
            result = cam.play("u", max_seconds)
        self.assertIsNotNone(stop.call_args.args[0].poll(), "player left running")
        return result

    def advancing(self):
        n = 0
        while True:
            yield LIVE.format(n)
            n += 1

    def test_healthy_stream_plays_to_the_end_of_the_session(self):
        self.assertTrue(self.play("sh -c 'sleep 30'", self.advancing(), 0.5))

    def test_player_exit_is_noticed(self):
        self.assertFalse(self.play("false", self.advancing(), 5))

    def test_stalled_stream_is_stopped(self):
        frozen = iter(lambda: LIVE.format(1), None)
        self.assertFalse(self.play("sh -c 'sleep 30'", frozen, 5))


class RunTest(unittest.TestCase):
    def order(self, results):
        """Names tried by run() when play() gives these results."""
        sources = [{"name": "a"}, {"name": "b"}]
        tried = []
        results = iter([*results, Stop()])

        def play(name, _):
            tried.append(name)
            result = next(results)
            if isinstance(result, BaseException):
                raise result
            return result

        with mock.patch.object(cam, "resolve", side_effect=lambda s: s["name"]), \
                mock.patch.object(cam, "play", side_effect=play), \
                mock.patch.object(cam.time, "sleep") as sleep, \
                self.assertLogs(cam.log), self.assertRaises(Stop):
            cam.run(sources)
        return tried, [c.args[0] for c in sleep.call_args_list]

    def test_falls_back_then_returns_to_preferred(self):
        self.assertEqual(self.order([RuntimeError("down"), True]), (["a", "b", "a"], []))

    def test_waits_longer_each_time_everything_fails(self):
        self.assertEqual(self.order([False] * 4), (["a", "b"] * 2 + ["a"], [5, 15]))


if __name__ == "__main__":
    unittest.main()
