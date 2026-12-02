"""Parse known HLS URLs as manifests even when the server labels them as video."""
from urllib.parse import urlsplit

from yt_dlp.extractor.generic import GenericIE


class ShiyingHlsIE(GenericIE):
    IE_NAME = "shiying:hls"
    _VALID_URL = r"https?://.+"

    def _real_extract(self, url):
        display_url = urlsplit(url)._replace(query="", fragment="").geturl()
        video_id = self._generic_id(display_url)
        formats, subtitles = self._extract_m3u8_formats_and_subtitles(url, video_id, "mp4", m3u8_id="hls")
        info = {"id": video_id, "title": self._generic_title(display_url), "webpage_url": url,
                "formats": formats, "subtitles": subtitles}
        self._extra_manifest_info(info, url)
        return info
