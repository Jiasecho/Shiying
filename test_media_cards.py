"""Rich result cards retain the exact media identity used for downloading."""
import contextlib
import io
import json
from unittest import TestCase, main
from unittest.mock import MagicMock, patch

import core


class MediaCardTests(TestCase):
    def inspect_result(self, info, url="https://example.invalid/watch"):
        stream = io.StringIO()
        with patch.object(core, "download_options", return_value={}), \
                patch.object(core, "make_ydl", return_value=MagicMock()), \
                patch.object(core, "extract_media", return_value=info), \
                contextlib.redirect_stdout(stream):
            core.inspect({"url": url})
        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        return next(event["entries"] for event in events if event["kind"] == "result")

    def test_result_keeps_media_identity_duration_and_web_thumbnail(self):
        thumbnail = "https://images.example.invalid/video.jpg?expires=synthetic"
        rows = self.inspect_result({
            "id": 12345, "title": "Video", "duration": 128.5,
            "thumbnail": thumbnail, "extractor_key": "Example",
            "formats": [{"height": 1080}, {"height": 720}, {"height": 2160, "has_drm": True}],
        })
        self.assertEqual(rows[0]["id"], "12345")
        self.assertEqual(rows[0]["duration"], 128.5)
        self.assertEqual(rows[0]["thumbnail"], thumbnail)
        self.assertEqual(rows[0]["heights"], [1080, 720])

    def test_embedded_cards_keep_distinct_ids_and_exact_download_selector(self):
        webpage = "https://example.invalid/watch"
        rows = self.inspect_result({"webpage_url": webpage, "entries": [
            {"id": "first", "title": "Part 1", "playlist_index": 1,
             "webpage_url": webpage, "extractor_key": "HTML5MediaEmbed",
             "thumbnail": "https://images.example.invalid/first.jpg", "duration": 60,
             "formats": [{"url": "https://media.example.invalid/first.mp4?signature=secret"}]},
            {"id": "second", "title": "Part 2", "playlist_index": 2,
             "webpage_url": webpage, "extractor_key": "HTML5MediaEmbed",
             "thumbnail": "https://images.example.invalid/second.jpg", "duration": 90,
             "formats": [{"url": "https://media.example.invalid/second.mp4?signature=secret"}]},
        ]})
        self.assertEqual([row["id"] for row in rows], ["first", "second"])
        for number, row in enumerate(rows, 1):
            self.assertEqual(row["url"], webpage)
            self.assertEqual(row["playlist_item"]["index"], number)
            self.assertEqual(row["playlist_item"]["id"], row["id"])
            self.assertEqual(row["playlist_item"]["paths"], [
                f"https://media.example.invalid/{row['id']}.mp4"])

    def test_non_web_or_embedded_credentials_are_not_thumbnail_requests(self):
        for thumbnail in ("file:///C:/private.png", "data:image/png;base64,private",
                          "javascript:alert(1)", "//images.example.invalid/image.jpg",
                          "https://user:password@images.example.invalid/image.jpg", "https://[invalid"):
            with self.subTest(thumbnail=thumbnail):
                rows = self.inspect_result({"id": "video", "title": "Video", "thumbnail": thumbnail})
                self.assertNotIn("thumbnail", rows[0])


if __name__ == "__main__":
    main(verbosity=2)
