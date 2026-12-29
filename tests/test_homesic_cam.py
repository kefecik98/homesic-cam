import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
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
                    page = "/streams" if "title" in source else "/live"
                    self.assertTrue(source["url"].endswith(page))


class YouTubeTest(unittest.TestCase):
    def filters(self, source, stdout="https://x/index.m3u8\n"):
        done = mock.Mock(returncode=0, stdout=stdout, stderr="")
        with mock.patch.object(cam.subprocess, "run", return_value=done) as run:
            cam.resolve({"type": "youtube", "url": "u", **source})
        command = run.call_args.args[0]
        return command[command.index("--match-filters") + 1]

    def test_only_live_streams_are_accepted(self):
        self.assertEqual(self.filters({}), "is_live")

    def test_title_picks_one_stream_from_a_channel(self):
        self.assertEqual(self.filters({"title": "Sky"}), "is_live & title~='Sky'")

    def test_no_match_is_an_error(self):
        with self.assertRaises(RuntimeError):
            self.filters({}, stdout="")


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

    def test_dead_stream_is_never_reported_as_started(self):
        started = mock.Mock()
        with mock.patch.object(cam, "fetch", return_value=LIVE + "#EXT-X-ENDLIST"), \
                self.assertRaises(RuntimeError):
            cam.play("u", 5, started)
        started.assert_not_called()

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

        def play(name, _, started):
            tried.append(name)
            result = next(results)
            if isinstance(result, BaseException):
                raise result
            started()
            return result

        with mock.patch.object(cam, "resolve", side_effect=lambda s: s["name"]), \
                mock.patch.object(cam, "play", side_effect=play), \
                mock.patch.object(cam.time, "sleep") as sleep, \
                self.assertLogs(cam.log), self.assertRaises(Stop):
            cam.run(sources, self.report)
        return tried, [c.args[0] for c in sleep.call_args_list]

    def setUp(self):
        self.reports = []

    def report(self, playing=None, down=()):
        self.reports.append((playing, "".join(sorted(down))))

    def test_reports_a_camera_that_is_down_and_what_plays_instead(self):
        self.order([RuntimeError("down"), True])
        self.assertEqual(self.reports, [
            (None, ""), (None, "a"),  # a is never called playing
            (None, "a"), ("b", "a"),  # b plays instead
            (None, "")])  # when b's session ends, a again

    def test_reports_when_nothing_works(self):
        self.order([False, False])
        self.assertIn((None, "ab"), self.reports)

    def test_falls_back_then_returns_to_preferred(self):
        self.assertEqual(self.order([RuntimeError("down"), True]),
                         (["a", "b", "a"], [cam.NOTICE]))

    def test_no_pause_for_a_notice_once_something_has_played(self):
        self.assertEqual(self.order([True, RuntimeError("down"), True])[1], [])
        self.assertEqual(self.order([False, True])[1], [])  # it played, then dropped

    def test_fallback_is_not_cut_short_to_retry_the_chosen_camera(self):
        lengths = []

        def play(name, seconds, started):
            lengths.append(seconds)
            if len(lengths) == 1:
                raise RuntimeError("down")
            raise Stop

        with mock.patch.object(cam, "resolve"), mock.patch.object(cam, "play", play), \
                mock.patch.object(cam.time, "sleep"), self.assertLogs(cam.log), \
                self.assertRaises(Stop):
            cam.run([{"name": "a"}, {"name": "b"}])
        self.assertEqual(lengths, [cam.MAX_SESSION] * 2)

    def test_waits_longer_each_time_everything_fails(self):
        self.assertEqual(self.order([False] * 4), (["a", "b"] * 2 + ["a"], [5, 15]))


class CameraTest(unittest.TestCase):
    sources = [{"name": n} for n in "abc"]

    def names(self, wanted):
        return "".join(s["name"] for s in cam.preferred_first(self.sources, wanted))

    def test_chosen_camera_comes_first_and_the_rest_stay_as_fallbacks(self):
        self.assertEqual(self.names("c"), "cab")

    def test_no_choice_keeps_the_order(self):
        self.assertEqual(self.names(""), "abc")

    def test_camera_that_no_longer_exists_is_ignored(self):
        with self.assertLogs(cam.log):
            self.assertEqual(self.names("gone"), "abc")


class RotateTest(unittest.TestCase):
    def rotate(self, results):
        """Names played and looked up by rotate() given play()'s results."""
        sources = [{"name": n} for n in "abc"]
        results = iter([*results, Stop()])
        played, looked_up = [], []

        def play(name, _, started):
            played.append(name)
            result = next(results)
            if isinstance(result, BaseException):
                raise result
            started()
            return result

        def resolve(source):
            looked_up.append(source["name"])
            return source["name"]

        with mock.patch.object(cam, "resolve", side_effect=resolve), \
                mock.patch.object(cam, "play", side_effect=play), \
                mock.patch.object(cam.time, "sleep") as sleep, \
                self.assertLogs(cam.log), self.assertRaises(Stop):
            cam.rotate(sources, 60, self.report)
        return "".join(played), "".join(looked_up), sleep.call_count

    def setUp(self):
        self.reports = []

    def report(self, playing=None, down=()):
        self.reports.append((playing, "".join(sorted(down))))

    def test_reports_what_is_skipped(self):
        self.rotate([True, False, True, True])
        self.assertEqual(self.reports, [("a", ""), ("b", ""), ("c", "b"), ("a", "b")])

    def test_reports_when_nothing_works(self):
        self.rotate([False] * 3)
        self.assertIn((None, "abc"), self.reports)

    def test_cycles_and_looks_each_link_up_once(self):
        self.assertEqual(self.rotate([True] * 6), ("abcabca", "abc", 0))

    def test_failed_source_is_left_out_of_the_next_round(self):
        played, _, _ = self.rotate([True, False, True, True, True])
        self.assertEqual(played, "abcaca")

    def test_waits_then_tries_all_again_when_everything_fails(self):
        self.assertEqual(self.rotate([False] * 3), ("abca", "abca", 1))


class StatusTest(unittest.TestCase):
    def test_goes_to_the_folder_from_systemd_and_nowhere_without_one(self):
        with tempfile.TemporaryDirectory() as folder:
            with mock.patch.dict(os.environ, RUNTIME_DIRECTORY=folder):
                cam.write_status("chicago|x", "y", {"x"})
            self.assertEqual(json.loads(Path(folder, "status.json").read_text()),
                             {"view": "chicago|x", "playing": "y", "down": ["x"],
                              "pid": os.getpid()})
            self.assertEqual(os.listdir(folder), ["status.json"])
        with mock.patch.dict(os.environ):
            os.environ.pop("RUNTIME_DIRECTORY", None)
            cam.write_status("chicago|x")


if __name__ == "__main__":
    unittest.main()
