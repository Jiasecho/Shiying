"""A Bilibili CDN fixture that rejects non-bounded requests with HTTP 403."""
import contextlib
import hashlib
import http.server
import io
import json
from pathlib import Path
import re
import threading
from unittest import TestCase, main
from unittest.mock import patch

from yt_dlp import YoutubeDL

import core
import bilibili_adapter
from bilibili_adapter import ShiyingBiliIE
import test_media


class BilibiliTransferTests(TestCase):
    @classmethod
    def setUpClass(cls):
        test_media.MediaTests.setUpClass()
        cls.fixtures = test_media.MediaTests

    @classmethod
    def tearDownClass(cls):
        cls.fixtures.tearDownClass()

    def setUp(self):
        self.ranges = []
        payload = (self.fixtures.root / "audio.m4a").read_bytes()
        observed = self.ranges

        class BoundedOnlyHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                value = self.headers.get("Range", "")
                observed.append(value)
                match = re.fullmatch(r"bytes=(\d+)-(\d+)", value)
                if match is None:
                    self.send_error(403)
                    return
                start, end = map(int, match.groups())
                end = min(end, len(payload) - 1)
                if start > end:
                    self.send_error(416)
                    return
                content = payload[start:end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "audio/mp4")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *args):
                pass

        self.payload = payload
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), BoundedOnlyHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/audio.m4s"

    def formats(self):
        play = {"timelength": 1500, "dash": {"audio": [{
            "id": 30280, "baseUrl": self.url, "mimeType": "audio/mp4",
            "codecs": "mp4a.40.2", "bandwidth": 128000,
        }], "video": [{"id": 80, "baseUrl": self.url + "?video", "mimeType": "video/mp4",
                         "codecs": "avc1.640028", "height": 1080, "width": 1920}]}}
        with YoutubeDL({"quiet": True, "no_warnings": True, "cachedir": False}) as ydl:
            return ShiyingBiliIE(ydl).extract_formats(play)

    def download(self, formats, name):
        entry = {"id": name, "title": name, "formats": formats, "duration": 1.5}
        output = self.fixtures.root / name
        stream = io.StringIO()
        with patch.object(ShiyingBiliIE, "_real_extract", return_value=entry), contextlib.redirect_stdout(stream):
            core.download({"url": "https://www.bilibili.com/video/BV1bK411W797/", "mode": "audio", "output": str(output)})
        return [json.loads(line) for line in stream.getvalue().splitlines()]

    def test_original_whole_file_request_is_rejected_by_cdns(self):
        formats = self.formats()
        for fmt in formats:
            fmt.pop("downloader_options", None)
        with self.assertRaises(Exception) as error:
            self.download(formats, "whole-file-rejected")
        self.assertIn("403", str(error.exception))
        self.assertEqual(self.ranges, [""])

    def test_audio_is_reassembled_byte_exact_from_bounded_ranges(self):
        with patch.object(bilibili_adapter, "BILIBILI_CHUNK_SIZE", 1024):
            formats = self.formats()
        events = self.download(formats, "bounded-audio-success")
        result = events[-1]
        self.assertEqual(result["kind"], "done")
        self.assertEqual(len(result["files"]), 1)
        path = Path(result["files"][0])
        self.assertEqual(path.suffix, ".m4a")
        self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), hashlib.sha256(self.payload).digest())
        self.assertGreater(len(self.ranges), 1)
        ranges = [tuple(map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", value).groups())) for value in self.ranges]
        self.assertEqual(ranges[0][0], 0)
        self.assertTrue(all(current[0] == previous[1] + 1 for previous, current in zip(ranges, ranges[1:])))

    def test_both_audio_and_video_keep_their_original_codecs_and_quality(self):
        formats = self.formats()
        self.assertEqual({fmt["downloader_options"]["http_chunk_size"] for fmt in formats}, {8 * 1024 * 1024})
        audio = next(fmt for fmt in formats if fmt.get("vcodec") == "none")
        video = next(fmt for fmt in formats if fmt.get("acodec") == "none")
        self.assertEqual((audio["format_id"], audio["acodec"]), ("30280", "mp4a.40.2"))
        self.assertEqual((video["height"], video["vcodec"]), (1080, "avc1.640028"))


if __name__ == "__main__":
    main(verbosity=2)
