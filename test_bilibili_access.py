"""Mocked Bilibili access tests. No real account, cookies, or website requests."""
import copy
import io
import json
import queue
from contextlib import ExitStack, redirect_stdout
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import MagicMock, patch

from yt_dlp import YoutubeDL
from yt_dlp.extractor.bilibili import BiliBiliIE
from yt_dlp.utils import ExtractorError

from bilibili_adapter import ShiyingBiliIE, playback_duration
from capture import BrowserCapture, bilibili_playback


URL = "https://www.bilibili.com/video/BV1bK411W797?p=1"
SYNTHETIC_SESSION = "synthetic-session-not-a-real-cookie"


class BilibiliAccessTests(TestCase):
    def setUp(self):
        self.ydl = YoutubeDL({"quiet": True, "no_warnings": True, "cachedir": False})
        self.ie = ShiyingBiliIE(self.ydl)
        self.addCleanup(self.ydl.close)
        self.metadata = {
            "bvid": "BV1bK411W797", "aid": 123, "cid": 456,
            "title": "Synthetic supporter video", "duration": 120,
            "is_upower_exclusive": True,
            "pages": [{"page": 1, "cid": 456, "duration": 120, "part": "Part 1"}],
        }
        self.playinfo = {
            "timelength": 120000, "is_preview": False, "is_drm": False,
            "accept_description": ["高清 1080P"],
            "dash": {
                "video": [{"id": 80, "baseUrl": "https://media.example.invalid/video.m4s",
                           "mimeType": "video/mp4", "codecs": "avc1.640028",
                           "width": 1920, "height": 1080, "bandwidth": 1000000}],
                "audio": [{"id": 30280, "baseUrl": "https://media.example.invalid/audio.m4s",
                           "mimeType": "audio/mp4", "codecs": "mp4a.40.2", "bandwidth": 192000}],
            },
        }

    def fallback(self, playinfo=None, *, logged_in=True, exclusive=True):
        metadata = {**self.metadata, "is_upower_exclusive": exclusive}
        playinfo = self.playinfo if playinfo is None else playinfo
        with ExitStack() as stack:
            stack.enter_context(patch.object(BiliBiliIE, "_real_extract", side_effect=ExtractorError("Unable to extract initial state")))
            stack.enter_context(patch.object(self.ie, "_download_json", return_value={"code": 0, "data": metadata}))
            stack.enter_context(patch.object(self.ie, "_get_cookies", return_value={"SESSDATA": SYNTHETIC_SESSION} if logged_in else {}))
            stack.enter_context(patch.object(self.ie, "_download_playinfo", return_value=copy.deepcopy(playinfo)))
            return self.ie._real_extract(URL)

    def embedded(self, playinfo=None, *, exclusive=True, api_playinfo=None):
        playinfo = self.playinfo if playinfo is None else playinfo
        metadata = {**self.metadata, "is_upower_exclusive": exclusive}
        html = ("<html><script>window.__INITIAL_STATE__=" + json.dumps({"videoData": metadata}) + ";</script>"
                "<script>window.__playinfo__=" + json.dumps({"data": playinfo}) + ";</script></html>")
        with ExitStack() as stack:
            stack.enter_context(patch.object(self.ie, "_download_webpage_handle", return_value=(html, SimpleNamespace(url=URL))))
            stack.enter_context(patch.object(self.ie, "_get_cookies", return_value={"SESSDATA": SYNTHETIC_SESSION}))
            def metadata_request(url, *args, **kwargs):
                return {"code": 0, "data": metadata if "x/web-interface/view" in url else []}
            stack.enter_context(patch.object(self.ie, "_download_json", side_effect=metadata_request))
            stack.enter_context(patch.object(BiliBiliIE, "_download_playinfo",
                                            return_value=api_playinfo if api_playinfo is not None else playinfo))
            stack.enter_context(patch.object(self.ie, "_get_chapters", return_value=[]))
            stack.enter_context(patch.object(self.ie, "extract_subtitles", return_value={}))
            stack.enter_context(patch.object(self.ie, "extract_comments", return_value=None))
            return self.ie._real_extract(URL)

    def test_full_supporter_response_allowed_in_fallback(self):
        info = self.fallback()
        self.assertEqual({f.get("vcodec") == "none" for f in info["formats"]}, {True, False})
        self.assertEqual(info["duration"], 120)
        self.assertEqual(info["expected_duration"], 120)

    def test_full_supporter_response_allowed_in_embedded_path(self):
        info = self.embedded()
        self.assertEqual(len(info["formats"]), 2)
        self.assertEqual(info["duration"], 120)
        self.assertEqual(info["expected_duration"], 120)

    def test_unflagged_ten_minute_preview_refused_in_both_paths(self):
        self.metadata["duration"] = 3600
        self.metadata["pages"][0]["duration"] = 3600
        short = {**self.playinfo, "timelength": 600000}
        for path in (self.fallback, self.embedded):
            with self.subTest(path=path.__name__):
                with self.assertRaisesRegex(ExtractorError, "600.*3600"):
                    path(short)

    def test_dash_duration_detects_short_stream_even_with_full_timelength(self):
        short = {**self.playinfo, "dash": {**self.playinfo["dash"], "duration": 60}}
        for path in (self.fallback, self.embedded):
            with self.subTest(path=path.__name__):
                with self.assertRaisesRegex(ExtractorError, "60.*120"):
                    path(short)

    def test_duration_rounding_tolerated_but_not_hidden_by_metadata(self):
        response = {**self.playinfo, "timelength": 119500}
        for path in (self.fallback, self.embedded):
            with self.subTest(path=path.__name__):
                result = path(response)
                self.assertEqual(result["duration"], 119.5)
                self.assertEqual(result["expected_duration"], 120)

    def test_unknown_playback_duration_keeps_expected_duration_separate(self):
        response = {**self.playinfo}
        response.pop("timelength")
        for path in (self.fallback, self.embedded):
            with self.subTest(path=path.__name__):
                result = path(response)
                self.assertIsNone(result["duration"])
                self.assertEqual(result["expected_duration"], 120)

    def test_selected_part_duration_used_instead_of_anthology_total(self):
        self.metadata["duration"] = 240
        self.metadata["pages"].append({"page": 2, "cid": 789, "duration": 120})
        self.assertEqual(self.fallback()["expected_duration"], 120)

    def test_media_duration_uses_shortest_available_declared_duration(self):
        self.assertEqual(playback_duration({"timelength": 3600000, "dash": {"duration": 600}}), 600)
        self.assertEqual(playback_duration({"durl": [{"length": 300000}, {"length": 300000}]}), 600)
        self.assertIsNone(playback_duration({"timelength": "nan", "dash": {"duration": -1}}))

    def test_diagnostic_contains_durations_without_media_or_session_secrets(self):
        with patch.object(self.ie, "to_screen") as output:
            self.embedded()
        text = " ".join(str(call.args[0]) for call in output.call_args_list)
        self.assertIn("120", text)
        self.assertIn("网页播放器", text)
        self.assertNotIn("media.example", text)
        self.assertNotIn(SYNTHETIC_SESSION, text)

    def test_preview_and_drm_refused_in_both_paths(self):
        for path in (self.fallback, self.embedded):
            for change in ({"is_preview": True}, {"is_drm": True}, {"accept_description": ["试看"]}):
                with self.subTest(path=path.__name__, change=change):
                    with self.assertRaises(ExtractorError):
                        path({**self.playinfo, **change})

    def test_ordinary_full_video_remains_available(self):
        for path in (self.fallback, self.embedded):
            with self.subTest(path=path.__name__):
                info = path(exclusive=False)
                self.assertEqual(len(info["formats"]), 2)

    def test_missing_session_reports_actionable_error_without_cookie(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout), self.assertRaises(ExtractorError) as caught:
            self.fallback({"timelength": 0, "dash": {"video": [], "audio": []}}, logged_in=False)
        message = str(caught.exception)
        self.assertRegex(message, "登录|账号")
        self.assertNotIn(SYNTHETIC_SESSION, message + stdout.getvalue())

    def test_browser_playback_selected_only_for_matching_video_and_part(self):
        self.ie.browser_playback = [{"bvid": self.metadata["bvid"], "cid": "456", "data": self.playinfo}]
        fallback = {"is_preview": True}
        with patch.object(BiliBiliIE, "_download_playinfo", return_value=fallback) as network:
            self.assertIs(self.ie._download_playinfo(self.metadata["bvid"], 456), self.playinfo)
            network.assert_not_called()
            self.assertIs(self.ie._download_playinfo(self.metadata["bvid"], 999), fallback)
            self.assertIs(self.ie._download_playinfo("BV1xK411OTHER", 456), fallback)
            self.assertEqual(network.call_count, 2)

    def test_browser_longest_valid_response_wins_over_last_preview(self):
        short = {**self.playinfo, "timelength": 60000}
        self.ie.browser_playback = [
            {"bvid": self.metadata["bvid"], "cid": "456", "data": self.playinfo},
            {"bvid": self.metadata["bvid"], "cid": "456", "data": short},
            {"bvid": self.metadata["bvid"], "cid": "456", "data": {**self.playinfo, "is_preview": True}},
            {"bvid": self.metadata["bvid"], "cid": "456", "data": {**self.playinfo, "is_drm": True}},
        ]
        with patch.object(self.ie, "_download_json", return_value={"code": 0, "data": self.metadata}), \
             patch.object(BiliBiliIE, "_download_playinfo", side_effect=AssertionError("unexpected API request")):
            result = self.ie._real_extract(URL)
        self.assertEqual(result["duration"], 120)
        self.assertEqual(result["expected_duration"], 120)

    def test_duration_context_resets_between_videos(self):
        self.embedded()
        self.assertEqual(self.ie.expected_duration(), 120)
        self.metadata.pop("duration")
        self.metadata["pages"][0].pop("duration")
        result = self.fallback(exclusive=False)
        self.assertIsNone(result.get("expected_duration"))

    def test_browser_full_response_used_by_actual_fallback(self):
        self.ie.browser_playback = [{"bvid": self.metadata["bvid"], "cid": "456", "data": self.playinfo}]
        with patch.object(BiliBiliIE, "_real_extract") as normal, \
             patch.object(self.ie, "_download_json", return_value={"code": 0, "data": self.metadata}), \
             patch.object(BiliBiliIE, "_download_playinfo", side_effect=AssertionError("unexpected API request")):
            result = self.ie._real_extract(URL)
        normal.assert_not_called()
        self.assertEqual(len(result["formats"]), 2)

    def test_browser_preview_still_rejected(self):
        self.ie.browser_playback = [{"bvid": self.metadata["bvid"], "cid": "456",
                                     "data": {**self.playinfo, "is_preview": True}}]
        with patch.object(self.ie, "_download_json", return_value={"code": 0, "data": self.metadata}), \
             patch.object(BiliBiliIE, "_download_playinfo", return_value={**self.playinfo, "is_preview": True}):
            with self.assertRaisesRegex(ExtractorError, "试看"):
                self.ie._real_extract(URL)

    def test_stale_embedded_preview_retries_authenticated_playback(self):
        result = self.embedded({**self.playinfo, "timelength": 60000}, api_playinfo=self.playinfo)
        self.assertEqual(result["duration"], 120)
        self.assertEqual(result["expected_duration"], 120)

    def test_short_browser_response_refreshes_playback(self):
        self.ie.browser_playback = [{"bvid": self.metadata["bvid"], "cid": "456",
                                     "data": {**self.playinfo, "timelength": 60000}}]
        with patch.object(self.ie, "_download_json", return_value={"code": 0, "data": self.metadata}), \
             patch.object(BiliBiliIE, "_download_playinfo", return_value=self.playinfo) as refresh:
            result = self.ie._real_extract(URL)
        refresh.assert_called_once()
        self.assertEqual(result["duration"], 120)

    def test_browser_response_parser_limits_origin_and_video_identity(self):
        url = "https://api.bilibili.com/x/player/wbi/playurl?bvid=BV1bK411W797&cid=456"
        payload = {"code": 0, "data": self.playinfo}
        playback = bilibili_playback(url, payload)
        self.assertEqual(playback["bvid"], self.metadata["bvid"])
        self.assertEqual(playback["cid"], "456")
        self.assertIsNone(bilibili_playback(url.replace("api.bilibili.com", "api.bilibili.com.example"), payload))
        self.assertIsNone(bilibili_playback(url, {"code": -403, "data": self.playinfo}))
        self.assertIsNone(bilibili_playback("https://api.bilibili.com/x/player/playurl?cid=456", payload))
        aid = bilibili_playback("https://api.bilibili.com/x/player/playurl?avid=123&cid=456", payload)
        self.assertEqual(aid["aid"], "123")

    def test_browser_response_for_av_link_resolves_metadata(self):
        self.ie.browser_playback = [{"aid": "123", "cid": "456", "data": self.playinfo}]
        with patch.object(BiliBiliIE, "_real_extract") as normal, \
             patch.object(self.ie, "_download_json", return_value={"code": 0, "data": self.metadata}), \
             patch.object(BiliBiliIE, "_download_playinfo", side_effect=AssertionError("unexpected API request")):
            result = self.ie._real_extract("https://www.bilibili.com/video/av123?p=1")
        normal.assert_not_called()
        self.assertEqual(len(result["formats"]), 2)

    def test_browser_capture_passes_playback_and_api_cookies_to_reinspect(self):
        events = queue.Queue()
        capture = BrowserCapture("unused-test-profile", events, headless=True)
        capture.current_page()
        page = MagicMock()
        page.url = URL
        page.evaluate.side_effect = lambda expression: "test-agent" if expression == "navigator.userAgent" else True
        context = MagicMock()
        context.pages = [page]
        context.cookies.return_value = []
        response = MagicMock()
        response.status = 200
        response.url = "https://api.bilibili.com/x/player/wbi/playurl?bvid=BV1bK411W797&cid=456"
        response.request.frame.page = page
        response.json.return_value = {"code": 0, "data": self.playinfo}
        page.goto.side_effect = lambda *a, **kw: context.on.call_args.args[1](response)
        page.wait_for_timeout.side_effect = lambda delay: capture.stop()
        playwright = MagicMock()
        playwright.chromium.launch_persistent_context.return_value = context
        with patch("playwright.sync_api.sync_playwright") as start:
            start.return_value.__enter__.return_value = playwright
            capture._run(URL)
        results = list(events.queue)
        result = next(event for event in results if event["kind"] == "browser_page")
        self.assertEqual(result["bilibili_playback"][0]["data"], self.playinfo)
        self.assertEqual(result["headers"]["User-Agent"], "test-agent")
        self.assertTrue(context.cookies.called)
        for call in context.cookies.call_args_list:
            self.assertEqual(call.args, ([URL, "https://api.bilibili.com/"],))
        self.assertFalse(any(event["kind"] == "capture_error" for event in results))

    def test_native_playlist_children_keep_access_validation(self):
        playlist = {"_type": "playlist", "entries": [
            {"_type": "url", "url": URL, "ie_key": "BiliBili"},
            {"_type": "url", "url": "https://example.org/", "ie_key": "Generic"},
        ]}
        with patch.object(BiliBiliIE, "_real_extract", return_value=playlist):
            result = self.ie._real_extract(URL)
        entries = list(result["entries"])
        self.assertEqual(entries[0]["ie_key"], self.ie.ie_key())
        self.assertEqual(entries[1]["ie_key"], "Generic")


if __name__ == "__main__":
    main(verbosity=2)
