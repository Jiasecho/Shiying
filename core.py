"""Download and media operations. GUI workers communicate over JSON lines."""
from __future__ import annotations

import http.cookiejar
from collections import Counter
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

ROOT = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
HLS_KIND = "HLS 流"


def is_hls_manifest(url, content_type=""):
    mime = content_type.split(";", 1)[0].strip().lower()
    return urlsplit(url).path.lower().endswith((".hls", ".m3u8")) or mime in {
        "application/vnd.apple.mpegurl", "application/vnd.apple.mpegurl.audio",
        "application/x-mpegurl", "application/mpegurl", "audio/mpegurl", "audio/x-mpegurl",
        "application/hls", "video/hls",
    }


def extract_url(text):
    match = re.search(r'https?://[^\s<>"\u3000]+', text.strip())
    if not match:
        raise ValueError("请粘贴以 http:// 或 https:// 开头的视频网址。")
    url = match.group().rstrip("，。；！、）】》）.,;!)]}")
    parts = urlsplit(url)
    if not parts.hostname or parts.username or parts.password:
        raise ValueError("这不是有效的网页链接。")
    return url


def emit(kind, **data):
    print(json.dumps({"kind": kind, **data}, ensure_ascii=False), flush=True)


def ffmpeg_path():
    local = ROOT / "tools" / "ffmpeg.exe"
    if local.is_file():
        return str(local)
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def brief_error(error):
    # Signed media URLs and cookies do not belong in UI logs.
    text = re.sub(r'\x1b\[[0-9;]*m', '', str(error))
    text = re.sub(r'https?://[^\s\]\)]+', '[网址]', text)[-1600:]
    if "HTTP Error 412" in text:
        return "网站暂时限制了本次访问。可在“打开网页捕获”中正常登录、播放后重新识别，或稍后再试。\n" + text
    if "HTTP Error 403" in text:
        return "网站拒绝了本次媒体请求。请重试以刷新下载地址；如仍失败，可在网页捕获中重新登录。\n" + text
    if "Requested format is not available" in text:
        return "没有找到所选模式需要的媒体轨道，请换一个识别结果或登录后重试。\n" + text
    if "Response data has no m3u header" in text:
        return "链接未返回有效的 HLS 清单。可刷新播放页，再捕获一次。\n" + text
    return text


class Logger:
    def __init__(self, diagnostic=False):
        self.diagnostic = diagnostic

    def debug(self, text):
        if text.startswith("[shiying:bilibili]"):
            for marker, description in (
                ("Downloading webpage", "正在读取视频页面…"),
                ("Extracting videos in anthology", "正在确认视频与分 P 信息…"),
                ("Downloading video format", "正在获取可用音画轨道…"),
                ("Extracting chapters", "正在整理视频信息…"),
            ):
                if marker in text:
                    emit("status", text=description)
                    break
        if self.diagnostic or "B站媒体检查 ·" in text:
            emit("log", text=brief_error(text))

    def warning(self, text):
        emit("log", text=brief_error(text))

    def error(self, text):
        emit("log", text=brief_error(text))


def download_options(req):
    mode = req.get("mode", "full")
    label = {"full": "完整视频", "audio": "音频", "video": "无声视频"}[mode]
    opts = {
        "quiet": True, "no_warnings": False, "logger": Logger(req.get("diagnostic", False)),
        "verbose": req.get("diagnostic", False),
        "noplaylist": True, "playlistend": 20, "socket_timeout": 25,
        "retries": 3, "fragment_retries": 3, "concurrent_fragment_downloads": 4,
        "windowsfilenames": True, "overwrites": False,
        "ffmpeg_location": ffmpeg_path(),
        "format": {"full": "bv*+ba/b", "audio": "ba/b", "video": "bv/b"}[mode],
        "outtmpl": str(Path(req.get("output", ROOT / "videos")) / (
            "%(title).150B [%(id)s] [" + label + "]%(expected_duration& [完整版]|)s"
            "%(shiying_retry& [重新下载{0}]|)s.%(ext)s")),
        "http_headers": req.get("headers", {}),
        "cachedir": False,
    }
    # Playwright already bundles Node; reuse it for sites needing JavaScript.
    try:
        from playwright._impl._driver import compute_driver_executable
        node, _ = compute_driver_executable()
        opts["js_runtimes"] = {"node": {"path": str(node)}}
    except ImportError:
        pass
    return opts


def make_ydl(req, opts=None):
    import yt_dlp
    from bilibili_adapter import ShiyingBiliIE
    from hls_adapter import ShiyingHlsIE
    ydl = yt_dlp.YoutubeDL(opts or download_options(req), auto_init=False)
    ydl.add_info_extractor(ShiyingBiliIE(ydl, browser_playback=req.get("bilibili_playback")))
    ydl.add_default_info_extractors()
    # The generic extractor stays ahead of this one for ordinary webpage URLs.
    ydl.add_info_extractor(ShiyingHlsIE(ydl))
    if req.get("cookiefile"):
        jar = http.cookiejar.MozillaCookieJar(req["cookiefile"])
        jar.load(ignore_discard=True, ignore_expires=False)
        for cookie in jar:
            ydl.cookiejar.set_cookie(cookie)
    put_cookies(ydl, req.get("cookies", []))
    return ydl


def extract_media(ydl, req, *, download):
    url = extract_url(req["url"])
    ie_key = "ShiyingHls" if is_hls_manifest(url) or req.get("media_kind") == HLS_KIND else None
    return ydl.extract_info(url, download=download, ie_key=ie_key)


def put_cookies(ydl, cookies):
    for c in cookies:
        domain = c.get("domain", "")
        expires = c.get("expires", -1)
        ydl.cookiejar.set_cookie(http.cookiejar.Cookie(
            0, c["name"], c["value"], None, False, domain, True,
            domain.startswith("."), c.get("path", "/"), True,
            bool(c.get("secure")), int(expires) if expires > 0 else None,
            expires <= 0, None, None, {}, False))


def media_paths(entry):
    paths = set()
    for f in entry.get("formats") or ():
        url = f.get("manifest_url") or f.get("url")
        if url and url.startswith(("http://", "https://")):
            parts = urlsplit(url)
            # Query signatures can rotate each time the same video is listed.
            paths.add(parts._replace(query="", fragment="").geturl())
    return sorted(paths)


def inspect(req):
    opts = download_options(req)
    host = urlsplit(extract_url(req["url"])).hostname
    # Unpinned Bilibili videos can contain multiple parts. Explicit ?p= links
    # still select a single part inside the extractor.
    if host in {"bilibili.com", "www.bilibili.com", "m.bilibili.com", "b23.tv"}:
        opts["noplaylist"] = False
    with make_ydl(req, opts) as ydl:
        emit("status", text="正在连接网站，识别可用媒体…")
        info = extract_media(ydl, req, download=False)
    if not info:
        raise ValueError("没有识别到视频，可以试试“打开网页捕获”。")
    entries = [entry for entry in list(info.get("entries") or [info])[:20] if entry]
    webpage = info.get("webpage_url") or req["url"]
    page_counts = Counter(e.get("webpage_url") or webpage for e in entries)
    result = []
    for e in entries:
        if e.get("is_live"):
            if len(entries) == 1:
                raise ValueError("当前是直播。这个版本处理已结束的视频，暂不录制直播。")
            continue
        formats = [f for f in e.get("formats", []) if not f.get("has_drm")]
        heights = sorted({int(f["height"]) for f in formats if f.get("height")}, reverse=True)
        page = e.get("webpage_url") or webpage
        entry = {"title": e.get("title") or "未命名视频", "url": page,
                 "duration": e.get("duration"), "heights": heights,
                 "extractor": e.get("extractor_key", "视频")}
        if e.get("id") is not None:
            entry["id"] = str(e["id"])
        thumbnail = e.get("thumbnail")
        if isinstance(thumbnail, str):
            try:
                image_url = urlsplit(thumbnail)
                if (image_url.scheme in {"http", "https"} and image_url.hostname
                        and image_url.username is None and image_url.password is None):
                    entry["thumbnail"] = thumbnail
            except ValueError:
                pass
        if e.get("playlist_index") and (page == webpage or page_counts[page] > 1):
            # An embedded video often has no independent webpage. Replay only
            # its playlist position so other entries are never downloaded.
            entry["url"] = webpage
            entry["playlist_item"] = {"index": e["playlist_index"], "id": e["id"]}
            if e.get("extractor_key") in {"Generic", "HTML5MediaEmbed"}:
                # For generic HTML5 embeds the synthetic ID can be only the
                # position. Check the media paths as well if the page changes.
                entry["playlist_item"]["paths"] = media_paths(e)
        result.append(entry)
    if not result:
        raise ValueError("没有找到可下载的视频。")
    emit("result", entries=result)


def download(req):
    from yt_dlp.postprocessor.common import PostProcessor
    from output_lock import OutputLock

    last = [0.0]
    files = []

    def progress(d):
        if d["status"] == "downloading":
            now = time.monotonic()
            if now - last[0] < 0.3:
                return
            last[0] = now
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes", 0)
            emit("progress", value=done / total if total else 0,
                 text=f"下载中 · {done / 1048576:.1f} MB" +
                      (f" / {total / 1048576:.1f} MB" if total else "") +
                      (f" · {d['speed'] / 1048576:.1f} MB/s" if d.get("speed") else ""))
        elif d["status"] == "finished":
            emit("progress", value=1, text="媒体流下载完成，正在整理音画…")

    def post(d):
        if d["status"] == "started" and d.get("postprocessor") not in {"ExistingDurationGuard", "RecordOutput"}:
            emit("status", text="正在合并画面和声音，请稍候…")

    selected = req.get("playlist_item")

    def matches_selection(info):
        return (not selected or (info.get("id") == selected["id"]
                and (not selected.get("paths") or media_paths(info) == selected["paths"])))

    def match_item(info, *, incomplete):
        if info.get("is_live"):
            return "当前是直播，暂不支持录制。"
        if not incomplete and not matches_selection(info):
            return "页面中的视频已变化，请重新识别。"
        return None

    opts = download_options(req)
    if selected:
        opts.update(noplaylist=False, playlist_items=str(selected["index"]))
    opts.update(progress_hooks=[progress], postprocessor_hooks=[post], match_filter=match_item)
    Path(req["output"]).mkdir(parents=True, exist_ok=True)
    held_outputs = set()

    class ExistingDurationGuardPP(PostProcessor):
        def run(self, info):
            output = self._downloader.prepare_filename(info)
            lock = OutputLock(output, on_wait=lambda: emit(
                "status", text="同一文件已有下载任务，正在等待该任务完成…"))
            if lock.key not in held_outputs:
                output_locks.enter_context(lock)
                held_outputs.add(lock.key)
            expected = info.get("expected_duration")
            if expected:
                retry = 0
                while True:
                    path = Path(self._downloader.prepare_filename(info))
                    if not path.is_file() or duration_is_complete(media_duration(path), expected):
                        break
                    retry += 1
                    info["shiying_retry"] = retry
                if retry:
                    emit("log", text="发现同名文件时长不足，已为完整版使用新文件名。")
            return [], info

    completed = []

    class RecordOutputPP(PostProcessor):
        def run(self, info):
            completed.append(dict(info))
            return [], info

    with ExitStack() as output_locks, make_ydl(req, opts) as ydl:
        ydl.add_post_processor(ExistingDurationGuardPP(ydl), when="video")
        ydl.add_post_processor(RecordOutputPP(ydl), when="after_move")
        info = extract_media(ydl, req, download=True)
        if not info:
            raise ValueError("下载没有返回有效视频。")
        if info.get("is_live"):
            raise ValueError("当前是直播，暂不支持录制。")
        for e in completed or list(info.get("entries") or [info]):
            if e and matches_selection(e):
                p = e.get("filepath") or ydl.prepare_filename(e)
                if Path(p).is_file():
                    path = keep_track(Path(p), req.get("mode", "full"))
                    if e.get("expected_duration"):
                        actual = media_duration(path)
                        expected = e["expected_duration"]
                        emit("log", text=f"文件时长检查 · 完整版应为 {expected:g} 秒 · "
                                         f"实际文件 {f'{actual:g} 秒' if actual else '时长未知'}")
                        if not duration_is_complete(actual, expected):
                            raise ValueError("保存的文件时长不足，未完成完整版下载。请查看任务记录中的播放流时长。")
                    files.append(path)
    if selected and not files:
        raise ValueError("所选视频未保存，请重新识别后再试。")
    if not files:
        raise ValueError("没有生成可用的媒体文件，请重新识别后再试。")
    emit("done", text="下载完成 · 原始编码，最高可用质量。", files=files)


def duration_is_complete(actual, expected):
    return actual is not None and actual >= expected - max(5, expected * 0.01)


def media_duration(path):
    probe = ROOT / "tools" / "ffprobe.exe"
    proc = subprocess.run([str(probe), "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
                          capture_output=True, creationflags=NO_WINDOW)
    try:
        duration = float(json.loads(proc.stdout)["format"]["duration"])
    except (ValueError, TypeError, KeyError):
        return None
    return duration if math.isfinite(duration) and duration > 0 else None


def keep_track(path, mode):
    if mode == "full":
        details = media_details(path)
        if not details["video"]:
            raise ValueError("该链接只提供音频，未得到完整视频。请使用“只下载音频”或换一个网页解析结果。")
        if not details["audio"]:
            emit("log", text="提示：这个资源本身不含声音。若网页另有音频流，请分别下载后手动合并。")
        return str(path)
    details = media_details(path)
    if mode == "audio" and not details["audio"]:
        raise ValueError("该资源只有画面，不含音频。请选择音频流或网页链接。")
    if mode == "video" and not details["video"]:
        raise ValueError("该资源只有音频，不含视频画面。请选择视频流或网页链接。")
    if not (details["audio"] and details["video"]):
        return str(path)
    # A direct MP4 may contain both tracks: extract without re-encoding.
    if mode == "audio":
        match = re.search(r'Audio: (\w+)', details["text"])
        codec = match.group(1) if match else "unknown"
        ext = {"aac": ".m4a", "mp3": ".mp3", "opus": ".opus", "vorbis": ".ogg", "flac": ".flac"}.get(codec, ".mka")
        target = path.with_suffix(ext)
    else:
        target = path
    with tempfile.TemporaryDirectory(prefix="track-", dir=path.parent) as temp:
        staging = Path(temp) / ("track" + target.suffix)
        run_ffmpeg(["-i", str(path), "-map", "0:a:0" if mode == "audio" else "0:v:0",
                    "-c", "copy", str(staging)], "正在无损提取媒体轨道…")
        if target != path and target.exists():
            raise ValueError("音频输出已存在，请更换保存目录或先移走同名文件。")
        if target == path:
            os.replace(staging, target)
        else:
            os.rename(staging, target)
            path.unlink()
    return str(target)


def run_ffmpeg(args, label):
    emit("status", text=label)
    proc = subprocess.Popen([ffmpeg_path(), "-hide_banner", "-nostdin", "-n", *args],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            creationflags=NO_WINDOW)
    _, err = proc.communicate()
    if proc.returncode:
        raise RuntimeError(err.decode("utf-8", "replace")[-2200:])


def media_details(path):
    proc = subprocess.run([ffmpeg_path(), "-hide_banner", "-i", str(path)],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=NO_WINDOW)
    text = proc.stderr.decode("utf-8", "replace")
    return {"video": bool(re.search(r'Stream .*Video:', text)),
            "audio": bool(re.search(r'Stream .*Audio:', text)), "text": text}


def merge(req):
    output = Path(req["target"]).resolve()
    if output.exists():
        raise ValueError("目标文件已存在，请换一个文件名。")
    inputs = [Path(p).resolve() for p in req["inputs"]]
    if not inputs or any(not p.is_file() for p in inputs):
        raise ValueError("输入文件不存在，请重新选择。")
    if output in inputs:
        raise ValueError("输出文件不能覆盖原文件。")
    output.parent.mkdir(parents=True, exist_ok=True)
    # Stage output and atomically rename. Cancel/failure never leaves a false success file.
    with tempfile.TemporaryDirectory(prefix="shiying-", dir=output.parent) as temp:
        staging = Path(temp) / ("result" + output.suffix)
        if req["mode"] == "mux":
            if len(inputs) != 2:
                raise ValueError("请选择一个视频文件和一个音频文件。")
            if not media_details(inputs[0])["video"] or not media_details(inputs[1])["audio"]:
                raise ValueError("第一个文件必须含有画面，第二个文件必须含有音频。")
            run_ffmpeg(["-i", str(inputs[0]), "-i", str(inputs[1]),
                        "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", str(staging)],
                       "正在合并视频与音频…")
        else:
            if len(inputs) < 2:
                raise ValueError("至少添加两个视频才能拼接。")
            signatures = [stream_signature(p) for p in inputs]
            if any(s != signatures[0] for s in signatures[1:]):
                raise ValueError("这些视频的编码、尺寸、帧率或音轨参数不一致，不能直接无损拼接。请选用参数一致的分段；本工具不会自动转码降低质量。")
            manifest = Path(temp) / "parts.txt"
            escaped = [str(p).replace("\\", "/").replace("'", "'\\''") for p in inputs]
            manifest.write_text("".join(f"file '{p}'\n" for p in escaped), encoding="utf-8")
            run_ffmpeg(["-f", "concat", "-safe", "0", "-i", str(manifest), "-map", "0", "-c", "copy",
                        str(staging)], "正在无损拼接视频…")
        # os.rename on Windows refuses to replace an existing target.
        os.rename(staging, output)
    emit("done", text="合并完成，原文件已保留。", files=[str(output)])


def stream_signature(path):
    probe = ROOT / "tools" / "ffprobe.exe"
    if not probe.is_file():
        raise ValueError("缺少媒体检测组件 ffprobe，暂时不能校验无损拼接。")
    p = subprocess.run([str(probe), "-v", "error", "-show_streams", "-show_data", "-of", "json", str(path)],
                       capture_output=True, creationflags=NO_WINDOW)
    if p.returncode:
        raise ValueError(f"无法读取 {path.name}。")
    streams = json.loads(p.stdout)["streams"]
    if not any(s.get("codec_type") == "video" for s in streams):
        raise ValueError(f"{path.name} 不含视频。")
    fields = ("codec_type", "codec_name", "codec_tag_string", "profile", "level", "width", "height",
              "pix_fmt", "sample_aspect_ratio", "r_frame_rate", "time_base", "sample_rate", "channels",
              "channel_layout", "extradata")
    return [tuple(s.get(k) for k in fields) for s in streams]


def worker_main():
    try:
        req = json.loads(sys.stdin.readline())
        {"inspect": inspect, "download": download, "merge": merge}[req["action"]](req)
    except Exception as error:
        emit("error", text=brief_error(error))
        return 1
    return 0
