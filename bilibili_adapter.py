"""Metadata fallback for Bilibili pages that no longer embed INITIAL_STATE."""
import math
from urllib.parse import parse_qs, urlsplit
from yt_dlp.extractor.bilibili import BiliBiliIE
from yt_dlp.utils import ExtractorError


BILIBILI_CHUNK_SIZE = 8 * 1024 * 1024


class BilibiliPreviewError(ExtractorError):
    """The account response contains only a preview."""


def positive_seconds(value, scale=1):
    try:
        seconds = float(value) / scale
    except (ValueError, TypeError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def playback_duration(play_info):
    """Use the shortest declared media duration when fields disagree."""
    durations = [positive_seconds(play_info.get("timelength"), 1000)]
    dash = play_info.get("dash")
    if isinstance(dash, dict):
        durations.append(positive_seconds(dash.get("duration")))
    segments = play_info.get("durl") or []
    lengths = [positive_seconds(segment.get("length"), 1000) for segment in segments if isinstance(segment, dict)]
    if lengths and len(lengths) == len(segments) and all(lengths):
        durations.append(sum(lengths))
    return min((duration for duration in durations if duration is not None), default=None)


def playback_rank(play_info):
    descriptions = play_info.get("accept_description") or []
    invalid = play_info.get("is_preview") or play_info.get("is_drm") or "试看" in str(descriptions)
    return (not invalid, playback_duration(play_info) or 0)


class ShiyingBiliIE(BiliBiliIE):
    IE_NAME = "shiying:bilibili"

    def __init__(self, downloader=None, browser_playback=None):
        super().__init__(downloader)
        self.browser_playback = browser_playback or []
        self.video_metadata = {}
        self.part_number = 1
        self.playback_source = "播放接口"
        self.stream_duration = None

    def _search_json(self, start_pattern, string, name, video_id, **kwargs):
        result = super()._search_json(start_pattern, string, name, video_id, **kwargs)
        # The native extractor discards the page duration when returning the
        # selected stream. Keep only this video's own metadata for comparison.
        if name == "initial state" and isinstance(result, dict):
            metadata = result.get("videoData") or result.get("videoInfo")
            if isinstance(metadata, dict):
                self.video_metadata = metadata
        elif name == "play info":
            self.playback_source = "网页播放器"
        return result

    def selected_page(self):
        pages = self.video_metadata.get("pages") or []
        return next((page for page in pages if page.get("page") == self.part_number), self.video_metadata)

    def expected_duration(self):
        if self.video_metadata.get("is_upower_exclusive"):
            return positive_seconds(self.selected_page().get("duration"))
        return None

    def extract_formats(self, play_info):
        play_info = play_info or {}
        descriptions = play_info.get("accept_description") or []
        if isinstance(descriptions, str):
            descriptions = [descriptions]
        if play_info.get("is_drm"):
            raise ExtractorError("网站返回了受 DRM 保护的视频，无法保存完整媒体。", expected=True)
        if play_info.get("is_preview") or any("试看" in str(text) for text in descriptions):
            raise BilibiliPreviewError(
                "B 站仅返回了试看内容。请确认当前账号已获得该视频的观看权限，"
                "并在拾影的捕获窗口重新登录后重试。",
                expected=True)
        actual = self.stream_duration = playback_duration(play_info)
        expected = self.expected_duration()
        if expected:
            page = self.selected_page()
            bvid = self.video_metadata.get("bvid", "未知视频")
            cid = page.get("cid", self.video_metadata.get("cid", "未知"))
            self.to_screen(f"B站媒体检查 · {bvid} / cid {cid} · 页面 {expected:g} 秒 · "
                           f"播放流 {f'{actual:g} 秒' if actual else '时长未知'} · {self.playback_source}")
            if actual is not None and actual < expected - max(5, expected * 0.01):
                raise BilibiliPreviewError(
                    f"B 站仅返回了 {actual:g} 秒的媒体，页面标明完整版为 {expected:g} 秒。"
                    "该响应可能是试看内容，请确认账号的观看权限，并在捕获窗口重新登录后重试。", expected=True)
        formats = super().extract_formats(play_info)
        if isinstance(play_info.get("dash"), dict):
            # Some Bilibili CDNs reject whole-file and open-ended requests
            # with 403, but serve the exact same track with bounded ranges.
            # Let yt-dlp handle ranges, resumptions and byte validation.
            for fmt in formats:
                if fmt.get("vcodec") == "none" or fmt.get("acodec") == "none":
                    fmt["downloader_options"] = {
                        **fmt.get("downloader_options", {}),
                        "http_chunk_size": BILIBILI_CHUNK_SIZE,
                    }
        return formats

    def _download_playinfo(self, bvid, cid, headers=None, query=None, fatal=True):
        matching = [playback["data"] for playback in self.browser_playback
                    if playback.get("bvid") == bvid and str(playback.get("cid")) == str(cid)
                    and isinstance(playback.get("data"), dict)]
        if matching:
            # Background player requests may return another preview after the
            # full stream. Prefer the longest valid response for this exact cid.
            best = max(matching, key=playback_rank)
            valid, actual = playback_rank(best)
            expected = self.expected_duration()
            if valid and (not expected or actual >= expected - max(5, expected * 0.01)):
                self.playback_source = "捕获播放器"
                return best
            self.to_screen("B站媒体检查 · 捕获响应可能是试看，正在用当前登录状态重新请求播放接口。")
        self.playback_source = "播放接口"
        return super()._download_playinfo(bvid, cid, headers=headers, query=query, fatal=fatal)

    def _real_extract(self, url):
        self.video_metadata = {}
        self.stream_duration = None
        self.playback_source = "网页播放器"
        parts = parse_qs(urlsplit(url).query).get("p")
        try:
            self.part_number = int(parts[-1]) if parts else 1
        except ValueError:
            raise ExtractorError("链接中的分 P 无效。", expected=True)
        video_id, prefix = self._match_valid_url(url).group("id", "prefix")
        bvid = "BV" + video_id if prefix.upper() == "BV" else None
        has_browser_playback = any(
            p.get("bvid") == bvid if bvid else str(p.get("aid")) == video_id
            for p in self.browser_playback)
        if not has_browser_playback:
            try:
                result = super()._real_extract(url)
                if result.get("_type") == "playlist":
                    # Native multi-part links must keep this account/preview
                    # validation when yt-dlp resolves each child entry.
                    result["entries"] = (
                        {**entry, "ie_key": self.ie_key()} if entry.get("ie_key") == BiliBiliIE.ie_key() else entry
                        for entry in result["entries"])
                elif self.expected_duration():
                    result["expected_duration"] = self.expected_duration()
                    result["duration"] = self.stream_duration
                return result
            except ExtractorError as error:
                if "Unable to extract initial state" not in str(error) and not isinstance(error, BilibiliPreviewError):
                    raise
        video_id, prefix = self._match_valid_url(url).group("id", "prefix")
        query = {"bvid": "BV" + video_id} if prefix.upper() == "BV" else {"aid": video_id}
        headers = {"Referer": "https://www.bilibili.com/", "Origin": "https://www.bilibili.com"}
        meta = self._download_json("https://api.bilibili.com/x/web-interface/view", video_id,
                                   query=query, headers=headers, note="Reading video metadata")
        if meta.get("code") != 0 or not meta.get("data"):
            raise ExtractorError("B 站未返回视频信息；请在捕获浏览器中登录后重试。", expected=True)
        data = meta["data"]
        self.video_metadata = data
        pages = data.get("pages") or [{"cid": data["cid"], "page": 1, "duration": data.get("duration")}]
        bvid = data["bvid"]
        if not parts and len(pages) > 1 and self._yes_playlist(bvid, bvid):
            return self.playlist_from_matches(
                pages, bvid, data["title"], ie=ShiyingBiliIE,
                getter=lambda p: f'https://www.bilibili.com/video/{bvid}?p={p["page"]}')
        number = self.part_number
        page = next((p for p in pages if p.get("page") == number), None)
        if page is None:
            raise ExtractorError("链接中的分 P 不存在。", expected=True)
        cid = page["cid"]
        # Some player requests identify the video by aid rather than bvid.
        # Resolve that identity using the page metadata before matching the cid.
        for playback in self.browser_playback:
            if playback.get("aid") and str(playback["aid"]) == str(data.get("aid")):
                playback["bvid"] = bvid
        play = self._download_playinfo(bvid, cid, headers=headers, query={"qn": 127, "fnver": 0, "fourk": 1})
        formats = self.extract_formats(play)
        if not formats:
            raise ExtractorError("当前账号没有获取到完整媒体流，请在捕获窗口中登录有权限的账号后重试。", expected=True)
        title = data["title"]
        if len(pages) > 1:
            title += f" - P{number} {page.get('part', '')}"
        return {"id": f"{bvid}_{cid}", "title": title, "formats": formats,
                "duration": self.stream_duration, "expected_duration": self.expected_duration(),
                "thumbnail": data.get("pic"),
                "uploader": (data.get("owner") or {}).get("name"),
                "webpage_url": f"https://www.bilibili.com/video/{bvid}?p={number}",
                "http_headers": headers}
