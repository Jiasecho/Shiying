"""App-owned login reuse tests; all cookies and browser contexts are synthetic."""
import queue
import tempfile
import threading
import time
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import MagicMock, patch

from capture import BrowserCapture


BILI_URL = "https://www.bilibili.com/video/BV1bK411W797/"
SYNTHETIC_COOKIE = {"name": "SESSDATA", "value": "synthetic-login-only", "domain": ".bilibili.com"}


class BrowserLoginTests(TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.profile = Path(self.temp.name) / "owned-profile"
        self.events = queue.Queue()
        self.capture = BrowserCapture(self.profile, self.events)
        self.capture._credentials_timeout = 0.5

    def context(self, cookies=None):
        context = MagicMock()
        page = MagicMock()
        page.url = BILI_URL
        page.evaluate.return_value = "Synthetic browser agent"
        page.wait_for_timeout.side_effect = lambda delay: time.sleep(0.005)
        context.pages = [page]
        context.cookies.return_value = [dict(SYNTHETIC_COOKIE)] if cookies is None else cookies
        return context, page

    def playwright(self, context):
        playwright = MagicMock()
        playwright.chromium.launch_persistent_context.return_value = context
        patcher = patch("playwright.sync_api.sync_playwright")
        start = patcher.start()
        self.addCleanup(patcher.stop)
        start.return_value.__enter__.return_value = playwright
        return playwright

    def test_no_profile_is_anonymous_without_launching_browser(self):
        with patch("playwright.sync_api.sync_playwright") as start:
            self.assertEqual(self.capture.credentials_for(BILI_URL), {})
        start.assert_not_called()
        self.assertFalse(self.profile.exists())

    def test_closed_profile_reads_saved_scoped_login_headlessly(self):
        self.profile.mkdir()
        context, page = self.context()
        playwright = self.playwright(context)
        result = self.capture.credentials_for(BILI_URL)
        self.assertEqual(result["cookies"], [SYNTHETIC_COOKIE])
        self.assertEqual(result["headers"], {"User-Agent": "Synthetic browser agent"})
        context.cookies.assert_called_once_with([BILI_URL, "https://www.bilibili.com/", "https://api.bilibili.com/"])
        call = playwright.chromium.launch_persistent_context.call_args
        self.assertEqual(call.args, (str(self.profile),))
        self.assertTrue(call.kwargs["headless"])
        self.assertFalse(call.kwargs["accept_downloads"])
        self.assertGreater(call.kwargs["timeout"], 0)
        context.close.assert_called_once()
        page.goto.assert_not_called()

    def test_logged_out_profile_explicitly_clears_old_cookie_snapshots(self):
        self.profile.mkdir()
        context, _ = self.context(cookies=[])
        self.playwright(context)
        self.assertEqual(self.capture.credentials_for(BILI_URL), {
            "cookies": [], "headers": {"User-Agent": "Synthetic browser agent"}})

    def test_b23_short_link_includes_bilibili_login_origins(self):
        url = "https://b23.tv/synthetic"
        self.assertEqual(self.capture._credential_urls(url), [
            url, "https://www.bilibili.com/", "https://api.bilibili.com/"])

    def test_unrelated_url_never_requests_bilibili_or_other_site_cookies(self):
        self.profile.mkdir()
        context, _ = self.context(cookies=[])
        self.playwright(context)
        url = "https://bilibili.com.example.invalid/video"
        self.capture.credentials_for(url)
        context.cookies.assert_called_once_with([url])

    def test_live_context_is_read_on_its_owner_thread(self):
        context, page = self.context()
        playwright = self.playwright(context)
        opened = threading.Event()
        page.goto.side_effect = lambda *args, **kwargs: opened.set()
        owner_threads = []
        context.cookies.side_effect = lambda urls: (owner_threads.append(threading.get_ident()) or [dict(SYNTHETIC_COOKIE)])
        self.capture.start(BILI_URL)
        try:
            self.assertTrue(opened.wait(1))
            result = self.capture.credentials_for("https://b23.tv/synthetic")
            self.assertEqual(result["cookies"], [SYNTHETIC_COOKIE])
            self.assertEqual(owner_threads, [self.capture.thread.ident])
            self.assertNotEqual(owner_threads[0], threading.get_ident())
            self.assertEqual(playwright.chromium.launch_persistent_context.call_count, 1)
        finally:
            self.capture.stop()
            self.capture.thread.join(2)
        self.assertFalse(self.capture.thread.is_alive())
        self.assertFalse(any(event["kind"] == "capture_error" for event in list(self.events.queue)))

    def test_live_request_times_out_without_returning_stale_credentials(self):
        self.capture._active = True
        self.capture._credentials_timeout = 0.02
        with self.assertRaisesRegex(TimeoutError, "读取登录状态超时"):
            self.capture.credentials_for(BILI_URL)

    def test_browser_closure_releases_pending_login_request(self):
        context, page = self.context()
        self.playwright(context)
        opened = threading.Event()
        finish_navigation = threading.Event()
        def navigate(*args, **kwargs):
            opened.set()
            finish_navigation.wait(1)
            self.capture.stop()
        page.goto.side_effect = navigate
        self.capture.start(BILI_URL)
        self.assertTrue(opened.wait(1))
        errors = []
        def request():
            try:
                self.capture.credentials_for(BILI_URL)
            except Exception as error:
                errors.append(error)
        worker = threading.Thread(target=request)
        worker.start()
        deadline = time.monotonic() + 1
        while self.capture.commands.empty() and time.monotonic() < deadline:
            time.sleep(0.005)
        finish_navigation.set()
        worker.join(2)
        self.capture.thread.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], RuntimeError)
        self.assertIn("已关闭", str(errors[0]))

    def test_closed_profile_failure_never_exposes_browser_error_details(self):
        self.profile.mkdir()
        context, _ = self.context()
        playwright = self.playwright(context)
        playwright.chromium.launch_persistent_context.side_effect = RuntimeError("synthetic-sensitive-token")
        with self.assertRaises(RuntimeError) as result:
            self.capture.credentials_for(BILI_URL)
        self.assertNotIn("synthetic-sensitive-token", str(result.exception))
        self.assertIn("无法读取拾影保存的登录状态", str(result.exception))

    def test_profile_lock_has_a_bounded_wait(self):
        self.profile.mkdir()
        self.capture._credentials_timeout = 0.02
        self.capture._profile_lock.acquire()
        try:
            with self.assertRaisesRegex(TimeoutError, "登录状态正在使用中"):
                self.capture.credentials_for(BILI_URL)
        finally:
            self.capture._profile_lock.release()

    def test_visible_capture_waits_for_saved_login_read_to_close(self):
        self.profile.mkdir()
        saved, _ = self.context()
        live, page = self.context()
        playwright = self.playwright(saved)
        reading = threading.Event()
        finish_read = threading.Event()
        operations = []
        def read(urls):
            reading.set()
            finish_read.wait(1)
            return [dict(SYNTHETIC_COOKIE)]
        saved.cookies.side_effect = read
        saved.close.side_effect = lambda: operations.append("saved closed")
        def launch(*args, **kwargs):
            if kwargs["headless"]:
                return saved
            operations.append("visible launched")
            return live
        playwright.chromium.launch_persistent_context.side_effect = launch
        page.goto.side_effect = lambda *args, **kwargs: self.capture.stop()
        results = []
        worker = threading.Thread(target=lambda: results.append(self.capture.credentials_for(BILI_URL)))
        worker.start()
        self.assertTrue(reading.wait(1))
        self.capture.start(BILI_URL)
        self.assertEqual(operations, [])
        finish_read.set()
        worker.join(2)
        self.capture.thread.join(2)
        self.assertEqual(operations, ["saved closed", "visible launched"])
        self.assertEqual(results[0]["cookies"], [SYNTHETIC_COOKIE])
        self.assertFalse(self.capture.thread.is_alive())


if __name__ == "__main__":
    main()
