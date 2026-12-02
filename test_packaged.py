"""Smoke-test the actual windowless executable, including its IPC pipes."""
import json
import http.server
import queue
from pathlib import Path
import subprocess
import threading
import time
import unittest
from urllib.parse import urlsplit

from core import ROOT, NO_WINDOW
from test_media import MediaTests
from task_engine import TaskManager


class PackagedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        MediaTests.setUpClass()
        cls.fixtures = MediaTests

    @classmethod
    def tearDownClass(cls):
        MediaTests.tearDownClass()

    def call(self, req):
        req["diagnostic"] = True
        p = subprocess.run([str(ROOT / "拾影.exe"), "--worker"],
                           input=json.dumps(req, ensure_ascii=False) + "\n",
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=90, creationflags=NO_WINDOW)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        events = [json.loads(line) for line in p.stdout.splitlines() if line.startswith("{")]
        self.assertTrue(events, p.stderr)
        return events[-1]

    def test_packaged_inspect(self):
        result = self.call({"action": "inspect", "url": self.fixtures.base + "/index.html", "mode": "full"})
        self.assertEqual(result["kind"], "result")

    def test_packaged_download_modes(self):
        for mode, types in (("audio", {"audio"}), ("video", {"video"}), ("full", {"audio", "video"})):
            result = self.call({"action": "download", "url": self.fixtures.base + "/stream.mpd",
                                "mode": mode, "output": str(self.fixtures.root / ("packaged-" + mode))})
            self.assertEqual(result["kind"], "done", result)
            self.assertEqual(len(result["files"]), 1, result)
            p = subprocess.run([str(ROOT / "tools" / "ffprobe.exe"), "-v", "error", "-show_streams", "-of", "json", result["files"][0]],
                               capture_output=True, check=True, creationflags=NO_WINDOW)
            self.assertEqual({s["codec_type"] for s in json.loads(p.stdout)["streams"]}, types)

    def test_packaged_hls_link(self):
        url = self.fixtures.base + "/stream.hls?signature=example"
        identified = self.call({"action": "inspect", "url": url, "mode": "full"})
        self.assertEqual(identified["entries"][0]["url"], url)
        result = self.call({"action": "download", "url": url, "mode": "full",
                            "output": str(self.fixtures.root / "packaged-hls")})
        self.assertEqual(result["kind"], "done", result)
        self.assertEqual(len(result["files"]), 1, result)
        path = Path(result["files"][0])
        self.assertEqual(path.suffix, ".mp4")
        p = subprocess.run([str(ROOT / "tools" / "ffprobe.exe"), "-v", "error", "-show_streams",
                            "-of", "json", str(path)], capture_output=True, check=True, creationflags=NO_WINDOW)
        self.assertEqual({s["codec_type"] for s in json.loads(p.stdout)["streams"]}, {"audio", "video"})

    def test_packaged_multiple_videos_on_one_page(self):
        result = self.call({"action": "inspect", "url": self.fixtures.base + "/multi.html"})
        self.assertEqual(len(result["entries"]), 2)
        files = []
        for entry in result["entries"]:
            result = self.call({**entry, "action": "download", "mode": "full",
                                "output": str(self.fixtures.root / "packaged-multi")})
            self.assertEqual(len(result["files"]), 1, result)
            files.extend(result["files"])
        self.assertEqual(len(set(files)), 2)
        self.assertNotEqual(Path(files[0]).read_bytes(), Path(files[1]).read_bytes())

    def test_packaged_merge(self):
        result = self.call({"action": "merge", "mode": "mux", "inputs": [str(self.fixtures.root / "silent.mp4"), str(self.fixtures.root / "audio.m4a")],
                            "target": str(self.fixtures.root / "packaged-merge.mkv")})
        self.assertEqual(result["kind"], "done")

    def test_packaged_inspection_while_two_real_downloads_are_waiting(self):
        """Hold two HTTP transfers open and identify another page concurrently."""
        release = threading.Event()
        both_entered = threading.Event()
        entered = set()
        lock = threading.Lock()
        fixture_root = self.fixtures.root

        class GatedHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(fixture_root), **kwargs)

            def translate_path(self, path):
                name = urlsplit(path).path
                if name in {"/one.mp4", "/two.mp4"}:
                    return str(fixture_root / ("sample.mp4" if name == "/one.mp4" else "silent.mp4"))
                return super().translate_path(path)

            def do_GET(self):
                name = urlsplit(self.path).path
                if name in {"/one.mp4", "/two.mp4"}:
                    with lock:
                        entered.add(name)
                        if len(entered) == 2:
                            both_entered.set()
                    if not release.wait(45):
                        self.send_error(503)
                        return
                super().do_GET()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GatedHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        manager = TaskManager(queue.Queue(), worker_command=[str(ROOT / "拾影.exe"), "--worker"])

        def wait_for(predicate, timeout=30):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if predicate():
                    return
                time.sleep(0.02)
            self.fail("Packaged concurrent operation timed out")

        try:
            ids = [manager.submit({"action": "download", "url": base + name, "mode": "full",
                                   "output": str(fixture_root / "packaged-parallel")}, title=name)
                   for name in ("/one.mp4", "/two.mp4")]
            self.assertTrue(both_entered.wait(25), "Both actual packaged workers must reach HTTP concurrently")
            inspection = manager.submit({"action": "inspect", "url": base + "/index.html", "mode": "full"})
            wait_for(lambda: manager.get(inspection)["state"] in {"done", "error"})
            self.assertEqual(manager.get(inspection)["state"], "done", manager.get(inspection)["text"])
            self.assertTrue(all(manager.get(key)["state"] == "running" for key in ids))
            release.set()
            wait_for(lambda: all(manager.get(key)["state"] in {"done", "error"} for key in ids))
            files = []
            for key in ids:
                task = manager.get(key)
                self.assertEqual(task["state"], "done", task["text"])
                self.assertEqual(len(task["files"]), 1)
                self.assertTrue(Path(task["files"][0]).is_file())
                files.extend(task["files"])
            self.assertEqual(len(set(files)), 2)
        finally:
            release.set()
            manager.close(wait=True)
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2, defaultTest="PackagedTests")
