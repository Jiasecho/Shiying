"""User-opened, isolated Edge session; no access to existing browser profiles."""
import queue
import re
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from core import HLS_KIND, is_hls_manifest


def bilibili_playback(url, payload):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "api.bilibili.com":
        return None
    if parts.path not in {"/x/player/playurl", "/x/player/wbi/playurl"}:
        return None
    query = parse_qs(parts.query)
    cid = query.get("cid", [""])[0]
    bvid = query.get("bvid", [""])[0]
    aid = query.get("avid", query.get("aid", [""]))[0]
    if not cid.isdigit() or not (re.fullmatch(r"BV[0-9A-Za-z]+", bvid) or aid.isdigit()):
        return None
    if not isinstance(payload, dict) or payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
        return None
    return {"bvid": bvid, "aid": aid, "cid": cid, "data": payload["data"]}


def media_kind(url, content_type=""):
    path = urlsplit(url).path.lower()
    mime = content_type.split(";", 1)[0].lower()
    if is_hls_manifest(url, content_type):
        return HLS_KIND
    if path.endswith(".mpd") or mime == "application/dash+xml":
        return "DASH 流"
    if path.endswith((".mp4", ".webm", ".mov", ".flv")) or mime in {"video/mp4", "video/webm", "video/quicktime"}:
        return "视频流（可能只有画面）"
    if path.endswith((".m4a", ".mp3", ".aac")) or mime.startswith("audio/"):
        return "音频流"
    return None


class BrowserCapture:
    def __init__(self, profile, events, headless=False):
        self.profile = profile
        self.events = events
        self.commands = queue.Queue()
        self.stop_event = threading.Event()
        self.thread = None
        self.headless = headless
        self._state_lock = threading.Lock()
        self._profile_lock = threading.Lock()
        self._active = False
        self._credentials_timeout = 20.0

    def start(self, url):
        with self._state_lock:
            if self._active:
                self.commands.put(("navigate", url))
                return
            self.stop_event.clear()
            self._active = True
            self.thread = threading.Thread(target=self._run, args=(url,), daemon=True)
            self.thread.start()

    def current_page(self):
        self.commands.put(("current", None))

    def stop(self):
        self.stop_event.set()

    @staticmethod
    def _credential_urls(url):
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("登录状态只能用于有效的网页链接。")
        urls = [url]
        host = parts.hostname.lower()
        if host == "bilibili.com" or host.endswith(".bilibili.com") or host == "b23.tv" or host.endswith(".b23.tv"):
            urls.extend(["https://www.bilibili.com/", "https://api.bilibili.com/"])
        return list(dict.fromkeys(urls))

    @classmethod
    def _context_credentials(cls, context, url):
        cookies = context.cookies(cls._credential_urls(url))
        page = context.pages[0] if context.pages else context.new_page()
        user_agent = page.evaluate("navigator.userAgent")
        headers = {"User-Agent": user_agent} if isinstance(user_agent, str) and user_agent else {}
        return {"cookies": cookies, "headers": headers}

    def _live_credentials(self, url, result):
        try:
            response = result.get(timeout=self._credentials_timeout)
        except queue.Empty:
            raise TimeoutError("读取登录状态超时，请等待捕获浏览器加载完成后重试。") from None
        if isinstance(response, Exception):
            raise response
        return response

    def credentials_for(self, url):
        """Read only this app's URL-scoped login, on a background caller thread."""
        self._credential_urls(url)
        result = queue.Queue(maxsize=1)
        with self._state_lock:
            active = self._active
            if active:
                self.commands.put(("credentials", (url, result, time.monotonic() + self._credentials_timeout)))
        if active:
            return self._live_credentials(url, result)
        if not Path(self.profile).is_dir():
            return {}
        if not self._profile_lock.acquire(timeout=self._credentials_timeout):
            raise TimeoutError("登录状态正在使用中，请稍后重试。")
        try:
            with self._state_lock:
                active = self._active
                if active:
                    self.commands.put(("credentials", (url, result, time.monotonic() + self._credentials_timeout)))
            if not active:
                if not Path(self.profile).is_dir():
                    return {}
                return self._saved_credentials(url)
        finally:
            self._profile_lock.release()
        return self._live_credentials(url, result)

    def _saved_credentials(self, url):
        from playwright.sync_api import sync_playwright
        try:
            with sync_playwright() as p:
                context = None
                for channel in ("msedge", "chrome"):
                    try:
                        context = p.chromium.launch_persistent_context(
                            str(self.profile), channel=channel, headless=True,
                            no_viewport=True, accept_downloads=False,
                            timeout=int(self._credentials_timeout * 1000))
                        break
                    except Exception:
                        continue
                if context is None:
                    raise RuntimeError("读取登录状态失败")
                try:
                    return self._context_credentials(context, url)
                finally:
                    context.close()
        except Exception:
            raise RuntimeError("无法读取拾影保存的登录状态，请重新打开网页捕获后再试。") from None

    def _run(self, url):
        from playwright.sync_api import sync_playwright
        from core import brief_error
        seen = set()
        playback_by_page = {}
        profile_acquired = self._profile_lock.acquire(timeout=self._credentials_timeout)
        try:
            if not profile_acquired:
                raise RuntimeError("登录状态正在使用中，请稍后重新打开网页捕获。")
            with self._state_lock:
                self._active = True
            with sync_playwright() as p:
                context = None
                for channel in ("msedge", "chrome"):
                    try:
                        context = p.chromium.launch_persistent_context(
                            str(self.profile), channel=channel, headless=self.headless,
                            no_viewport=True, accept_downloads=False,
                            args=["--start-maximized"])
                        break
                    except Exception:
                        continue
                if context is None:
                    raise RuntimeError("无法启动捕获浏览器，请先安装或更新 Microsoft Edge / Google Chrome。")

                def response_received(response):
                    try:
                        if response.status not in (200, 206):
                            return
                        u = response.url
                        parts = urlsplit(u)
                        if parts.hostname == "api.bilibili.com" and parts.path in {"/x/player/playurl", "/x/player/wbi/playurl"}:
                            playback = bilibili_playback(u, response.json())
                            if playback:
                                from bilibili_adapter import playback_rank
                                page = response.request.frame.page
                                records = playback_by_page.setdefault(page, {})
                                key = (playback["bvid"] or playback["aid"], playback["cid"])
                                candidates = records.setdefault(key, [])
                                candidates.append(playback)
                                candidates.sort(key=lambda candidate: playback_rank(candidate["data"]), reverse=True)
                                del candidates[8:]
                                if len(records) > 20:
                                    del records[next(iter(records))]
                                page_host = urlsplit(page.url).hostname or ""
                                if page_host == "bilibili.com" or page_host.endswith(".bilibili.com"):
                                    headers = response.request.all_headers()
                                    safe = {k: v for k, v in headers.items() if k.lower() in {"referer", "origin", "user-agent"}}
                                    self.events.put({"kind": "captured", "entry": {
                                        "title": page.title() or "B 站视频", "url": page.url,
                                        "media_kind": "B站网页视频", "extractor": "ShiyingBili",
                                        "capture_key": f"bilibili:{key[0]}:{key[1]}",
                                        "bilibili_playback": list(candidates),
                                        "headers": safe,
                                        "cookies": context.cookies([page.url, "https://api.bilibili.com/"]),
                                        "duration": None, "heights": []}})
                            return
                        kind = media_kind(u, response.headers.get("content-type", ""))
                        if not kind or u in seen or len(seen) >= 150:
                            return
                        page = response.request.frame.page
                        page_host = urlsplit(page.url).hostname or ""
                        if page_host == "bilibili.com" or page_host.endswith(".bilibili.com"):
                            # Bilibili sends preview and full tracks on the same page.
                            # Route its result through playback validation above.
                            return
                        seen.add(u)
                        headers = response.request.all_headers()
                        safe = {k: v for k, v in headers.items() if k.lower() in {"referer", "origin", "user-agent"}}
                        self.events.put({"kind": "captured", "entry": {
                            "title": page.title() or "捕获的视频", "url": u, "media_kind": kind,
                            "headers": safe, "cookies": context.cookies([u, page.url]),
                            "duration": None, "heights": [], "extractor": "网页捕获"}})
                    except Exception:
                        pass

                context.on("response", response_received)
                page = context.pages[0] if context.pages else context.new_page()
                self.events.put({"kind": "status", "text": "捕获浏览器已打开；请播放视频，然后返回这里选择识别结果。"})
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=45000)
                except Exception:
                    pass
                while not self.stop_event.is_set() and context.pages:
                    try:
                        cmd, value = self.commands.get_nowait()
                        if cmd == "navigate":
                            seen.clear()
                            page = context.new_page()
                            try:
                                page.goto(value, wait_until="domcontentloaded", timeout=45000)
                            except Exception:
                                pass
                        elif cmd == "credentials":
                            requested_url, result, deadline = value
                            if time.monotonic() <= deadline:
                                try:
                                    result.put_nowait(self._context_credentials(context, requested_url))
                                except Exception:
                                    result.put_nowait(RuntimeError("无法读取当前登录状态，请重新打开网页捕获后再试。"))
                        elif cmd == "current":
                            pages = context.pages
                            selected = pages[-1]
                            for candidate in pages:
                                try:
                                    if candidate.evaluate("document.visibilityState === 'visible'"):
                                        selected = candidate
                                        break
                                except Exception:
                                    pass
                            cookie_urls = [selected.url]
                            selected_host = urlsplit(selected.url).hostname or ""
                            is_bilibili = selected_host == "bilibili.com" or selected_host.endswith(".bilibili.com")
                            if is_bilibili:
                                cookie_urls.append("https://api.bilibili.com/")
                            event = {"kind": "browser_page", "url": selected.url,
                                     "cookies": context.cookies(cookie_urls),
                                     "headers": {"User-Agent": selected.evaluate("navigator.userAgent"),
                                                 "Referer": selected.url}}
                            if is_bilibili:
                                event["bilibili_playback"] = [
                                    playback for candidates in playback_by_page.get(selected, {}).values()
                                    for playback in candidates]
                            self.events.put(event)
                    except queue.Empty:
                        pass
                    context.pages[0].wait_for_timeout(200)
                context.close()
        except Exception as error:
            self.events.put({"kind": "capture_error", "text": brief_error(error)})
        finally:
            with self._state_lock:
                self._active = False
                while True:
                    try:
                        cmd, value = self.commands.get_nowait()
                    except queue.Empty:
                        break
                    if cmd == "credentials":
                        value[1].put_nowait(RuntimeError("捕获浏览器已关闭，请重试以读取保存的登录状态。"))
            if profile_acquired:
                self._profile_lock.release()
            self.events.put({"kind": "capture_closed"})
