"""Check automatic browser login use through the actual worker request path."""
import io
import json
import queue
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import MagicMock, patch

from app import App


URL = "https://www.bilibili.com/video/BV1bK411W797/"
COOKIE = {"name": "SESSDATA", "value": "synthetic-test-session", "domain": ".bilibili.com", "path": "/"}


class AppLoginTests(TestCase):
    def app(self, credentials=None):
        app = SimpleNamespace(capture=MagicMock(), cancelled=False, events=queue.Queue(), process=None)
        app.capture.credentials_for.return_value = credentials if credentials is not None else {
            "cookies": [COOKIE], "headers": {"User-Agent": "test-browser"}}
        app.authenticated_request = lambda req: App.authenticated_request(app, req)
        return app

    def test_pasted_link_automatically_gets_login_without_capture_button(self):
        app = self.app()
        original = {"action": "inspect", "url": URL}
        prepared = app.authenticated_request(original)
        self.assertEqual(prepared["cookies"], [COOKIE])
        self.assertNotIn("cookies", original)
        app.capture.credentials_for.assert_called_once_with(URL)

    def test_download_refreshes_login_and_respects_logout(self):
        app = self.app({"cookies": [], "headers": {"User-Agent": "new-browser"}})
        req = {"action": "download", "url": URL, "cookies": [COOKIE],
               "headers": {"user-agent": "old-browser", "Referer": URL}}
        prepared = app.authenticated_request(req)
        self.assertEqual(prepared["cookies"], [])
        self.assertEqual(prepared["headers"], {"User-Agent": "new-browser", "Referer": URL})

    def test_explicit_import_wins_over_browser_and_old_capture(self):
        app = self.app()
        prepared = app.authenticated_request({"action": "inspect", "url": URL,
                                              "cookiefile": "chosen-by-user.txt", "cookies": [COOKIE]})
        self.assertEqual(prepared["cookiefile"], "chosen-by-user.txt")
        self.assertNotIn("cookies", prepared)
        app.capture.credentials_for.assert_not_called()

    def test_no_profile_keeps_anonymous_request_and_captured_media_keeps_source(self):
        app = self.app({})
        anonymous = {"action": "inspect", "url": URL}
        self.assertEqual(app.authenticated_request(anonymous), anonymous)
        app.capture.reset_mock()
        captured = {"action": "download", "url": "https://media.example.invalid/video.mp4",
                    "cookies": [], "headers": {"Referer": "https://example.invalid/"}}
        self.assertEqual(app.authenticated_request(captured), captured)
        app.capture.credentials_for.assert_not_called()

    def test_worker_sends_login_and_retains_it_on_result_for_download(self):
        app = self.app()
        proc = MagicMock()
        proc.stdout = io.StringIO(json.dumps({"kind": "result", "entries": [{"url": URL, "title": "Test"}]}) + "\n")
        proc.stderr = io.StringIO("")
        proc.wait.return_value = 0
        with patch("app.subprocess.Popen", return_value=proc), patch("app.threading.Thread"):
            App.run_worker(app, {"action": "inspect", "url": URL})
        sent = json.loads(proc.stdin.write.call_args.args[0])
        self.assertEqual(sent["cookies"], [COOKIE])
        events = list(app.events.queue)
        entry = next(e for e in events if e["kind"] == "result")["entries"][0]
        self.assertEqual(entry["cookies"], [COOKIE])
        self.assertEqual(entry["headers"]["User-Agent"], "test-browser")
        self.assertEqual(events[-1]["kind"], "worker_exit")

    def test_login_read_failure_stops_download_instead_of_anonymous_retry(self):
        app = self.app()
        app.capture.credentials_for.side_effect = RuntimeError("无法读取当前登录状态，请关闭捕获窗口后重试。")
        with patch("app.subprocess.Popen") as launch:
            App.run_worker(app, {"action": "download", "url": URL})
        launch.assert_not_called()
        events = list(app.events.queue)
        self.assertEqual(events[0]["kind"], "error")
        self.assertNotIn(COOKIE["value"], json.dumps(events))
        self.assertEqual(events[-1]["kind"], "worker_exit")


if __name__ == "__main__":
    main(verbosity=2)
