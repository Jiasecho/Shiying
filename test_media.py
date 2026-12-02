"""Integration tests with generated media, localhost HTTP and real FFmpeg."""
import contextlib
import functools
import http.server
import io
import json
import queue
import time
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import core
from capture import BrowserCapture, media_kind


class MediaRequestHandler(http.server.SimpleHTTPRequestHandler):
    # Some servers label an HLS manifest as a regular video or omit its extension.
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                      ".hls": "video/mp4", ".m3u8": "application/vnd.apple.mpegurl"}


class MediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(dir=core.ROOT / ".tmp", prefix="verification-")
        cls.root = Path(cls.temp.name)
        cls.ff = core.ffmpeg_path()
        cls.run_ff("-f", "lavfi", "-i", "color=c=blue:s=320x180:r=25", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                   "-t", "1.5", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(cls.root / "sample.mp4"))
        cls.run_ff("-i", str(cls.root / "sample.mp4"), "-map", "0:v", "-c", "copy", str(cls.root / "silent.mp4"))
        cls.run_ff("-i", str(cls.root / "sample.mp4"), "-map", "0:a", "-c", "copy", str(cls.root / "audio.m4a"))
        cls.run_ff("-i", str(cls.root / "sample.mp4"), "-map", "0", "-c", "copy", "-f", "dash", "-seg_duration", "1", str(cls.root / "stream.mpd"))
        cls.run_ff("-i", str(cls.root / "sample.mp4"), "-c", "copy", "-f", "hls", "-hls_time", "1",
                   "-hls_playlist_type", "vod", str(cls.root / "stream.m3u8"))
        manifest = (cls.root / "stream.m3u8").read_text(encoding="utf-8")
        (cls.root / "stream.hls").write_text(manifest, encoding="utf-8")
        (cls.root / "manifest").write_text(manifest, encoding="utf-8")
        (cls.root / "live.hls").write_text(manifest.replace("#EXT-X-ENDLIST", ""), encoding="utf-8")
        (cls.root / "index.html").write_text('<html><title>Local media test</title><video controls src="sample.mp4"></video></html>')
        (cls.root / "multi.html").write_text('<html><title>Two videos</title>'
                                            '<video src="sample.mp4"></video><video src="silent.mp4"></video></html>')
        handler = functools.partial(MediaRequestHandler, directory=str(cls.root))
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def run_ff(cls, *args):
        subprocess.run([cls.ff, "-hide_banner", "-loglevel", "error", "-nostdin", "-n", *args],
                       check=True, capture_output=True, creationflags=core.NO_WINDOW, cwd=cls.root)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.temp.cleanup()

    def events(self, fn, req):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            fn(req)
        return [json.loads(line) for line in stream.getvalue().splitlines()]

    def streams(self, path):
        p = subprocess.run([str(core.ROOT / "tools" / "ffprobe.exe"), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                           capture_output=True, check=True, creationflags=core.NO_WINDOW)
        return json.loads(p.stdout)

    def test_url_validation(self):
        self.assertEqual(core.extract_url("分享一下 https://www.bilibili.com/video/BV123?p=2。"), "https://www.bilibili.com/video/BV123?p=2")
        for value in ("file:///secret", "nothing", "https://user:pass@example.com/"):
            with self.assertRaises(ValueError):
                core.extract_url(value)

    def test_capture_filter(self):
        self.assertEqual(media_kind("https://x/a?token=1", "application/vnd.apple.mpegurl"), "HLS 流")
        self.assertEqual(media_kind("https://x/STREAM.HLS?token=1", "video/mp4"), "HLS 流")
        self.assertEqual(media_kind("https://x/a", " audio/x-mpegURL ; charset=utf-8"), "HLS 流")
        self.assertIsNone(media_kind("https://x/segment.ts", "video/mp2t"))
        self.assertIsNone(media_kind("https://x/segment.m4s", "video/iso.segment"))

    def test_browser_capture(self):
        events = queue.Queue()
        capture = BrowserCapture(self.root / "capture-profile", events, headless=True)
        capture.start(self.base + "/index.html")
        observed = []
        deadline = time.monotonic() + 25
        try:
            while time.monotonic() < deadline:
                event = events.get(timeout=10)
                observed.append(event)
                if event["kind"] == "captured":
                    capture.current_page()
                if event["kind"] in {"browser_page", "capture_error"}:
                    break
            self.assertTrue(any(e["kind"] == "captured" for e in observed), observed)
            self.assertTrue(any(e["kind"] == "browser_page" for e in observed), observed)
        finally:
            capture.stop()
            capture.thread.join(timeout=10)
        self.assertFalse(capture.thread.is_alive())

    def test_all_three_download_modes(self):
        for source in ("sample.mp4", "stream.mpd", "stream.hls"):
            for mode, types in (("audio", {"audio"}), ("video", {"video"}), ("full", {"audio", "video"})):
                with self.subTest(source=source, mode=mode):
                    req = {"url": self.base + "/" + source, "mode": mode, "output": str(self.root / f"out-{source}-{mode}")}
                    result = self.events(core.download, req)[-1]
                    self.assertEqual(result["kind"], "done")
                    self.assertEqual(len(result["files"]), 1)
                    streams = self.streams(result["files"][0])["streams"]
                    self.assertEqual({s["codec_type"] for s in streams}, types)
                    self.assertTrue(all(s["codec_name"] in {"h264", "aac"} for s in streams))

    def test_hls_inspect_preserves_the_signed_url(self):
        url = self.base + "/stream.hls?signature=example%2Fopaque#player"
        result = self.events(core.inspect, {"url": url})[-1]
        self.assertEqual(result["kind"], "result")
        self.assertEqual(result["entries"][0]["url"], url)
        self.assertNotIn("signature", result["entries"][0]["title"])

    def test_hls_capture_hint_for_extensionless_url(self):
        req = {"url": self.base + "/manifest", "media_kind": "HLS 流", "output": str(self.root / "captured")}
        result = self.events(core.download, req)[-1]
        self.assertEqual(result["kind"], "done")
        self.assertEqual({s["codec_type"] for s in self.streams(result["files"][0])["streams"]}, {"audio", "video"})

    def test_hls_live_playlist_is_rejected(self):
        req = {"url": self.base + "/live.hls", "output": str(self.root / "live")}
        with self.assertRaisesRegex(ValueError, "直播"):
            self.events(core.inspect, req)
        with self.assertRaisesRegex(ValueError, "直播"):
            self.events(core.download, req)

    def test_inspect_webpage(self):
        events = self.events(core.inspect, {"url": self.base + "/index.html", "mode": "full"})
        self.assertEqual(events[-1]["kind"], "result")
        self.assertEqual(len(events[-1]["entries"]), 1)

    def test_existing_short_file_does_not_block_full_retry(self):
        full = self.root / "full.mp4"
        self.run_ff("-stream_loop", "13", "-i", str(self.root / "sample.mp4"), "-t", "20",
                    "-c", "copy", str(full))
        info = {"id": "supporter-full", "title": "测试完整视频", "duration": 20, "expected_duration": 20,
                "url": self.base + "/full.mp4", "ext": "mp4"}
        req = {"url": self.base + "/full.mp4", "mode": "full", "output": str(self.root / "retry-full")}
        Path(req["output"]).mkdir()
        with core.make_ydl(req) as ydl:
            old_path = Path(ydl.prepare_filename(info))
        old_path.write_bytes((self.root / "sample.mp4").read_bytes())
        old_bytes = old_path.read_bytes()

        def synthetic_extract(ydl, req, *, download):
            return ydl.process_ie_result(dict(info), download=download)

        with patch.object(core, "extract_media", side_effect=synthetic_extract):
            result = self.events(core.download, req)[-1]
        self.assertEqual(result["kind"], "done")
        self.assertEqual(len(result["files"]), 1)
        self.assertNotEqual(Path(result["files"][0]), old_path)
        self.assertTrue(core.duration_is_complete(core.media_duration(result["files"][0]), 20))
        self.assertEqual(old_path.read_bytes(), old_bytes)

    def test_short_download_cannot_report_full_success(self):
        req = {"url": self.base + "/sample.mp4", "mode": "full", "output": str(self.root / "incomplete")}

        def synthetic_extract(ydl, req, *, download):
            return ydl.process_ie_result({"id": "short", "title": "Incomplete", "duration": 20,
                                         "expected_duration": 20, "url": req["url"], "ext": "mp4"},
                                        download=download)

        with patch.object(core, "extract_media", side_effect=synthetic_extract):
            with self.assertRaisesRegex(ValueError, "时长不足"):
                self.events(core.download, req)

    def test_download_each_embedded_video_separately(self):
        url = self.base + "/multi.html"
        entries = self.events(core.inspect, {"url": url, "mode": "full"})[-1]["entries"]
        self.assertEqual(len(entries), 2)
        out = self.root / "multiple"
        for entry, tracks in zip(entries, ({"audio", "video"}, {"video"})):
            with self.subTest(entry=entry["title"]):
                result = self.events(core.download, {**entry, "mode": "full", "output": str(out)})[-1]
                self.assertEqual(len(result["files"]), 1)
                self.assertEqual({s["codec_type"] for s in self.streams(result["files"][0])["streams"]}, tracks)
        self.assertEqual(len(list(out.glob("*.mp4"))), 2)

    def test_download_refuses_reordered_embedded_videos(self):
        page = self.root / "changing.html"
        page.write_text('<html><video src="sample.mp4"></video><video src="silent.mp4"></video></html>')
        url = self.base + "/changing.html"
        entry = self.events(core.inspect, {"url": url})[-1]["entries"][0]
        page.write_text('<html><video src="silent.mp4"></video><video src="sample.mp4"></video></html>')
        out = self.root / "reordered"
        with self.assertRaisesRegex(ValueError, "重新识别"):
            self.events(core.download, {**entry, "output": str(out)})
        self.assertFalse(list(out.iterdir()))

    def test_manual_mux_preserves_codecs(self):
        out = self.root / "merged.mkv"
        self.events(core.merge, {"mode": "mux", "inputs": [str(self.root / "silent.mp4"), str(self.root / "audio.m4a")], "target": str(out)})
        streams = self.streams(out)["streams"]
        self.assertEqual([s["codec_name"] for s in streams], ["h264", "aac"])

    def test_concat_and_overwrite_guard(self):
        out = self.root / "joined.mp4"
        req = {"mode": "concat", "inputs": [str(self.root / "sample.mp4")] * 2, "target": str(out)}
        self.events(core.merge, req)
        self.assertGreater(float(self.streams(out)["format"]["duration"]), 2.8)
        before = out.read_bytes()
        with self.assertRaises(ValueError):
            self.events(core.merge, req)
        self.assertEqual(out.read_bytes(), before)

    def test_incompatible_concat_rejected(self):
        out = self.root / "invalid.mp4"
        with self.assertRaisesRegex(ValueError, "不一致"):
            self.events(core.merge, {"mode": "concat", "inputs": [str(self.root / "sample.mp4"), str(self.root / "silent.mp4")], "target": str(out)})
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
