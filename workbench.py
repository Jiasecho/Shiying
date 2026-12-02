"""Light, persistent download workspace with independent task lanes."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import customtkinter as ctk
from PIL import Image, ImageOps

from capture import BrowserCapture
from core import ROOT, NO_WINDOW, extract_url, brief_error
from task_engine import TaskManager

APP_VERSION = "2026.12.02.3"
BG = "#F5F7FA"
PANEL = "#FFFFFF"
SIDE = "#DFE8F0"
SIDE_SELECTED = "#F6F9FC"
FIELD = "#F0F4F7"
ACCENT = "#69849E"
HOVER = "#58738D"
INK = "#26394B"
MUTED = "#7B8B99"
LINE = "#E3EAF0"
TINT = "#EAF0F5"
GREEN = "#638875"
RED = "#AE6D6D"
MODE_NAMES = {"完整视频": "full", "仅音频": "audio", "无声视频": "video"}
MODE_LABELS = {value: key for key, value in MODE_NAMES.items()}
STATE_NAMES = {"queued": "等待中", "running": "进行中", "done": "已完成", "error": "未完成", "cancelled": "已取消"}


def urls_in(text):
    urls = []
    for candidate in re.findall(r'https?://[^\s<>"\u3000]+', text):
        try:
            url = extract_url(candidate)
        except ValueError:
            continue
        if url not in urls:
            urls.append(url)
    return urls


def duration_text(seconds):
    try:
        total = max(0, int(float(seconds)))
    except (TypeError, ValueError, OverflowError):
        return "时长待识别"
    if total >= 3600:
        return f"{total // 3600}:{total // 60 % 60:02}:{total % 60:02}"
    return f"{total // 60}:{total % 60:02}"


def source_text(entry):
    extractor = entry.get("extractor", "")
    if extractor in {"ShiyingBili", "BiliBili"} or "bilibili.com" in (urlsplit(entry.get("url", "")).hostname or ""):
        return "哔哩哔哩"
    if extractor == "ShiyingHls":
        return "HLS 视频"
    return entry.get("media_kind") or (urlsplit(entry.get("url", "")).hostname or "网页视频")


class Workbench(ctk.CTk):
    def __init__(self, *, data_dir=None, manager_factory=TaskManager, thumbnail_loader=True):
        super().__init__()
        ctk.set_appearance_mode("light")
        self.title("拾影")
        self.configure(fg_color=BG)
        scale = self._get_window_scaling()
        screen_w = int(self.winfo_screenwidth() / scale)
        screen_h = int(self.winfo_screenheight() / scale)
        width, height = min(1120, screen_w - 60), min(790, screen_h - 90)
        self.minsize(min(940, width), min(650, height))
        self.geometry(f"{width}x{height}+{max(0, int((screen_w-width)*scale/2))}+{max(0, int((screen_h-height)*scale/2))}")
        self.data = Path(data_dir) if data_dir else ROOT / "data"
        self.data.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.data / "settings.json"
        try:
            settings = json.loads(self.settings_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            settings = {}
        if not isinstance(settings, dict):
            settings = {}
        output = settings.get("output")
        self.output_dir = Path(output) if isinstance(output, str) and output.strip() else ROOT / "videos"
        self.cookiefile = ""
        self.events = queue.Queue()
        self.capture = BrowserCapture(self.data / "browser", self.events)
        self.capture_active = False
        self.closing = False
        self.auto = ctk.BooleanVar(value=bool(settings.get("clipboard", False)))
        self.auto_download = ctk.BooleanVar(value=bool(settings.get("auto_download", False)))
        self.mode = ctk.StringVar(value="完整视频")
        limit = settings.get("download_limit", 2)
        limit = limit if isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= 4 else 2
        self.limit_var = ctk.StringVar(value=str(limit))
        self.manager = manager_factory(self.events, authenticate=self.authenticate_task, download_limit=limit)
        self.entries = {}
        self.candidate_widgets = {}
        self.task_widgets = {}
        self.task_entries = {}
        self.inspections = {}
        self.entry_serial = 0
        self.current_page = "下载中心"
        self.log_lines = deque(maxlen=1000)
        self.task_logs = {}
        self.log_window = None
        self.last_clip = ""
        self.thumbnail_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="thumbnail") if thumbnail_loader else None
        self.thumbnail_cache = {}
        self.concat_paths = []
        # Kept for the isolated worker compatibility entry point.
        self.process = None
        self.cancelled = False
        self.build_ui()
        self.protocol("WM_DELETE_WINDOW", self.close)
        try:
            self.iconbitmap(str(Path(__file__).resolve().parent / "art" / "shiying.ico"))
            self.last_clip = self.clipboard_get()
        except (tk.TclError, OSError):
            pass
        self.log(f"拾影版本 {APP_VERSION}")
        self.after(80, self.poll)
        self.after(800, self.watch_clipboard)
        self.after_idle(self.url.focus_set)

    def font(self, size=14, bold=False):
        return ctk.CTkFont(family="Microsoft YaHei UI", size=size, weight="bold" if bold else "normal")

    def label(self, parent, text, size=13, bold=False, color=INK, **kwargs):
        return ctk.CTkLabel(parent, text=text, font=self.font(size, bold), text_color=color, height=22, **kwargs)

    def button(self, parent, text, command, primary=False, **kwargs):
        options = dict(height=34, width=94, corner_radius=9, font=self.font(12, primary),
                       fg_color=ACCENT if primary else FIELD, hover_color=HOVER if primary else TINT,
                       text_color="#FFFFFF" if primary else INK, text_color_disabled="#A7B3BE")
        options.update(kwargs)
        return ctk.CTkButton(parent, text=text, command=command, **options)

    def card(self, parent, **kwargs):
        return ctk.CTkFrame(parent, fg_color=PANEL, corner_radius=14, border_width=1, border_color=LINE, **kwargs)

    def switch(self, parent, text, variable, command):
        return ctk.CTkSwitch(parent, text=text, variable=variable, command=command,
                             font=self.font(12), text_color=INK, width=40, switch_width=34,
                             switch_height=18, progress_color=ACCENT, fg_color="#D8E1E8",
                             button_color="#FFFFFF", button_hover_color="#FFFFFF")

    def option(self, parent, variable, values, command=None, width=116):
        return ctk.CTkOptionMenu(parent, variable=variable, values=values, command=command, width=width,
                                 height=30, corner_radius=8, font=self.font(12), dropdown_font=self.font(12),
                                 fg_color=FIELD, button_color=FIELD, button_hover_color=TINT,
                                 text_color=INK, dropdown_fg_color=PANEL, dropdown_text_color=INK,
                                 dropdown_hover_color=TINT)

    def build_ui(self):
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=1)
        self.sidebar = ctk.CTkFrame(self, width=196, fg_color=SIDE, corner_radius=0)
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.grid_propagate(False)
        self.sidebar.grid_columnconfigure(0, weight=1)
        self.sidebar.grid_rowconfigure(3, weight=1)
        brand = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        brand.grid(row=0, column=0, sticky="ew", padx=20, pady=(30, 29))
        with Image.open(Path(__file__).resolve().parent / "art" / "brand.png") as image:
            self.brand_image = ctk.CTkImage(light_image=image.copy(), dark_image=image.copy(), size=(38, 38))
        ctk.CTkLabel(brand, text="", image=self.brand_image, width=38, height=38).pack(side="left", padx=(0, 10))
        self.label(brand, "拾影", 23, True).pack(side="left")
        nav = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        nav.grid(row=1, column=0, sticky="ew", padx=12)
        self.nav_buttons = {}
        for page in ("下载中心", "正在下载", "已完成", "文件合并"):
            button = self.button(nav, page, lambda name=page: self.show_page(name),
                                 height=43, anchor="w", fg_color="transparent", hover_color="#EAF0F5",
                                 font=self.font(13), border_spacing=16)
            button.pack(fill="x", pady=3)
            self.nav_buttons[page] = button
        account = ctk.CTkFrame(self.sidebar, fg_color="#E9EFF5", corner_radius=12,
                              border_width=1, border_color="#F4F8FC")
        account.grid(row=2, column=0, sticky="ew", padx=14, pady=(30, 8))
        self.label(account, "网站账号", 12, True).pack(anchor="w", padx=12, pady=(11, 0))
        self.account_label = self.label(account, "登录后自动复用", 11, color=MUTED)
        self.account_label.pack(anchor="w", padx=12, pady=(1, 6))
        self.button(account, "登录 / 网页捕获", self.open_capture, height=29,
                    fg_color="#D9E4EE", width=142).pack(fill="x", padx=10, pady=(0, 6))
        self.button(account, "识别当前网页", self.browser_inspect, height=27,
                    fg_color="transparent").pack(fill="x", padx=10, pady=(0, 9))
        bottom = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        bottom.grid(row=4, column=0, sticky="ew", padx=14, pady=(8, 14))
        self.button(bottom, "下载设置", lambda: self.show_page("设置"), fg_color="transparent", anchor="w").pack(fill="x")
        self.button(bottom, "任务记录", self.show_log, fg_color="transparent", anchor="w").pack(fill="x", pady=(2, 10))
        directory = ctk.CTkFrame(bottom, fg_color="#D4E0EB", corner_radius=11)
        directory.pack(fill="x", pady=(4, 12))
        self.label(directory, "保存到", 11, color="#718598").pack(anchor="w", padx=12, pady=(9, 0))
        self.dir_short = self.button(directory, self.output_dir.name or "下载目录", self.open_output,
                                     height=28, anchor="w", fg_color="transparent", width=144)
        self.dir_short.pack(fill="x", padx=7, pady=(0, 7))
        self.label(bottom, f"拾影  {APP_VERSION}", 10, color="#8699AA").pack(anchor="w", padx=8)

        self.main = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        self.main.grid(row=0, column=1, sticky="nsew")
        self.main.grid_columnconfigure(0, weight=1)
        self.main.grid_rowconfigure(3, weight=1)
        heading = ctk.CTkFrame(self.main, fg_color="transparent")
        heading.grid(row=0, column=0, sticky="ew", padx=28, pady=(28, 17))
        self.heading_label = self.label(heading, "下载中心", 25, True)
        self.heading_label.pack(side="left")
        self.summary_label = self.label(heading, "准备好保存下一段精彩", 12, color=MUTED)
        self.summary_label.pack(side="right", pady=(7, 0))

        self.link_panel = self.card(self.main)
        self.link_panel.grid(row=1, column=0, sticky="ew", padx=28, pady=(0, 13))
        self.link_panel.grid_columnconfigure(0, weight=1)
        self.url = ctk.CTkEntry(self.link_panel, height=48, border_width=0, fg_color=PANEL, text_color=INK,
                               placeholder_text="粘贴视频链接或分享文字…", placeholder_text_color="#9AA8B5",
                               font=self.font(14), corner_radius=12)
        self.url.grid(row=0, column=0, sticky="ew", padx=(15, 10), pady=10)
        self.url.bind("<Return>", lambda _: self.recognize())
        self.button(self.link_panel, "粘贴", self.paste, width=60, fg_color=FIELD).grid(row=0, column=1, padx=(0, 8))
        self.add_btn = self.button(self.link_panel, "识别链接", self.recognize, primary=True, width=100)
        self.add_btn.grid(row=0, column=2, padx=(0, 16))
        self.inspect_label = self.label(self.link_panel, "", 11, color=ACCENT, anchor="w")
        self.toolbar = ctk.CTkFrame(self.main, fg_color="transparent")
        self.toolbar.grid(row=2, column=0, sticky="ew", padx=30, pady=(0, 13))
        self.label(self.toolbar, "默认方式", 11, color=MUTED).pack(side="left", padx=(0, 8))
        self.option(self.toolbar, self.mode, list(MODE_NAMES), width=110).pack(side="left")
        self.label(self.toolbar, "同时下载", 11, color=MUTED).pack(side="left", padx=(19, 7))
        self.option(self.toolbar, self.limit_var, ["1", "2", "3", "4"], self.change_limit, width=60).pack(side="left")
        self.switch(self.toolbar, "复制后识别", self.auto, self.enable_clipboard).pack(side="right")

        self.page_host = ctk.CTkFrame(self.main, fg_color="transparent")
        self.page_host.grid(row=3, column=0, sticky="nsew", padx=22)
        self.page_host.grid_columnconfigure(0, weight=1)
        self.page_host.grid_rowconfigure(0, weight=1)
        self.download_view = ctk.CTkScrollableFrame(self.page_host, fg_color="transparent", corner_radius=0,
                                                  scrollbar_button_color="#D2DDE6", scrollbar_button_hover_color="#B9C9D8")
        self.download_view.grid(row=0, column=0, sticky="nsew")
        self.download_view.grid_columnconfigure(0, weight=1)
        self.empty = self.card(self.download_view, height=280)
        self.empty.grid_propagate(False)
        self.empty.grid_columnconfigure(0, weight=1)
        self.label(self.empty, "↓", 48, color="#93AABD").grid(row=0, column=0, pady=(36, 3))
        self.label(self.empty, "添加第一个视频", 20, True).grid(row=1, column=0, pady=(4, 4))
        self.label(self.empty, "下载时也能继续添加链接，任务会自动安排。", 13, color=MUTED).grid(row=2, column=0, pady=(0, 18))
        self.button(self.empty, "从剪贴板添加", self.paste, primary=True, width=150).grid(row=3, column=0)

        self.candidate_section = ctk.CTkFrame(self.download_view, fg_color="transparent")
        self.candidate_section.grid_columnconfigure(0, weight=1)
        candidate_bar = ctk.CTkFrame(self.candidate_section, fg_color="transparent")
        candidate_bar.grid(row=0, column=0, sticky="ew", pady=(3, 12))
        self.candidate_title = self.label(candidate_bar, "待下载", 15, True)
        self.candidate_title.pack(side="left")
        self.download_btn = self.button(candidate_bar, "下载所选", self.start_download, primary=True, width=128)
        self.download_btn.pack(side="right")
        self.button(candidate_bar, "全选 / 取消", self.toggle_all_results, width=92,
                    fg_color="transparent").pack(side="right", padx=(0, 9))
        self.candidate_list = ctk.CTkFrame(self.candidate_section, fg_color="transparent")
        self.candidate_list.grid(row=1, column=0, sticky="ew")
        self.candidate_list.grid_columnconfigure(0, weight=1)

        self.tasks_section = ctk.CTkFrame(self.download_view, fg_color="transparent")
        self.tasks_section.grid_columnconfigure(0, weight=1)
        task_bar = ctk.CTkFrame(self.tasks_section, fg_color="transparent")
        task_bar.grid(row=0, column=0, sticky="ew", pady=(9, 11))
        self.tasks_title = self.label(task_bar, "下载任务", 15, True)
        self.tasks_title.pack(side="left")
        self.task_count = self.label(task_bar, "", 11, color=MUTED)
        self.task_count.pack(side="right")
        self.task_list = ctk.CTkFrame(self.tasks_section, fg_color="transparent")
        self.task_list.grid(row=1, column=0, sticky="ew")
        self.task_list.grid_columnconfigure(0, weight=1)
        self.filtered_empty = self.label(self.tasks_section, "这里还没有任务", 14, color=MUTED)
        self.filtered_empty.grid(row=2, column=0, pady=45)
        self.other_views = {}
        self.build_merge()
        self.build_settings()
        self.status = self.label(self.main, "粘贴链接开始 · 自动选择最高可用质量", 11, color=MUTED, anchor="w")
        self.status.grid(row=4, column=0, sticky="ew", padx=30, pady=(9, 14))
        self.bind("<Control-l>", self.focus_link)
        self.bind("<Control-Shift-V>", lambda _: self.paste())
        self.bind("<Control-k>", lambda _: self.show_page("设置"))
        self.bind("<Escape>", lambda _: self.show_page("下载中心"))
        self.show_page("下载中心")

    def set_status(self, text):
        self.status.configure(text=str(text).splitlines()[0][:120])

    def show_page(self, name):
        self.current_page = name
        self.heading_label.configure(text={"设置": "下载设置"}.get(name, name))
        for key, button in self.nav_buttons.items():
            button.configure(fg_color=SIDE_SELECTED if key == name else "transparent",
                             text_color=ACCENT if key == name else INK)
        is_download = name in {"下载中心", "正在下载", "已完成"}
        if is_download:
            self.link_panel.grid()
            self.toolbar.grid()
            self.download_view.grid()
        else:
            self.link_panel.grid_remove()
            self.toolbar.grid_remove()
            self.download_view.grid_remove()
        for key, view in self.other_views.items():
            if key == name:
                view.grid(row=0, column=0, sticky="nsew")
            else:
                view.grid_remove()
        self.refresh_lists()

    def focus_link(self, _event=None):
        self.show_page("下载中心")
        self.url.focus_set()
        self.url.select_range(0, "end")
        return "break"

    def paste(self):
        try:
            text = self.clipboard_get()
        except tk.TclError:
            self.set_status("剪贴板中没有链接文字。")
            return
        self.url.delete(0, "end")
        self.url.insert(0, text.strip().replace("\n", " "))
        self.last_clip = text
        return self.recognize(source={"url": text})

    def recognize(self, source=None):
        text = (source or {}).get("url", self.url.get())
        urls = urls_in(text)
        if not urls:
            self.set_status("请先粘贴有效的视频网址。")
            return []
        self.show_page("下载中心")
        ids = []
        for url in urls:
            req = {k: v for k, v in (source or {}).items() if k not in {"kind", "url"}}
            req.update(action="inspect", url=url, mode=MODE_NAMES[self.mode.get()],
                       output=str(self.output_dir), cookiefile=self.cookiefile)
            parts = urlsplit(url)
            video_id = parts.path.rstrip("/").rsplit("/", 1)[-1]
            suffix = f" / {video_id}" if re.fullmatch(r"(?:BV[0-9A-Za-z]+|av[0-9]+)", video_id) else ""
            task_id = self.manager.submit(req, title=f"识别 · {parts.hostname or '网页'}{suffix}")
            self.inspections.setdefault(task_id, {"mode": self.mode.get(), "auto": self.auto_download.get(),
                                                  "output": str(self.output_dir), "cookiefile": self.cookiefile})
            ids.append(task_id)
        self.set_status(f"已添加 {len(ids)} 个链接，正在识别；当前下载会继续。")
        return ids

    def add_entry(self, entry, context=None):
        context = context or {"mode": self.mode.get(), "output": str(self.output_dir), "cookiefile": self.cookiefile}
        capture_key = entry.get("capture_key")
        identity = capture_key or (entry.get("url"), json.dumps(entry.get("playlist_item"), sort_keys=True), entry.get("id"))
        for key, existing in self.entries.items():
            if existing["identity"] == identity:
                existing["entry"] = dict(entry)
                self.candidate_widgets[key]["title"].configure(text=entry.get("title", "网页视频"))
                return key
        self.entry_serial += 1
        key = str(self.entry_serial)
        selection = ctk.BooleanVar(value=True)
        selected_mode = ctk.StringVar(value=context.get("mode", "完整视频"))
        self.entries[key] = {"entry": dict(entry), "selected": selection, "mode": selected_mode,
                             "context": dict(context), "identity": identity}
        card = self.card(self.candidate_list)
        card.grid_columnconfigure(2, weight=1)
        checkbox = ctk.CTkCheckBox(card, text="", variable=selection, width=22, checkbox_width=19, checkbox_height=19,
                                  border_width=1, corner_radius=5, border_color="#BDCADA", fg_color=ACCENT,
                                  hover_color=TINT, command=self.update_selection)
        checkbox.grid(row=0, column=0, rowspan=2, padx=(15, 12), pady=20)
        thumbnail = ctk.CTkLabel(card, text="▶", width=104, height=65, corner_radius=9,
                                fg_color=TINT, text_color="#91A7BA", font=self.font(24))
        thumbnail.grid(row=0, column=1, rowspan=2, padx=(0, 15), pady=15)
        title = self.label(card, entry.get("title", "网页视频"), 13, True, anchor="w", justify="left", wraplength=365)
        title.grid(row=0, column=2, sticky="w", pady=(16, 3), padx=(0, 10))
        heights = entry.get("heights") or []
        quality = f"{max(heights)}p" if heights else "最高可用质量"
        detail = self.label(card, f"{source_text(entry)}   ·   {duration_text(entry.get('duration'))}   ·   {quality}", 11, color=MUTED, anchor="w")
        detail.grid(row=1, column=2, sticky="w", pady=(0, 17), padx=(0, 10))
        self.option(card, selected_mode, list(MODE_NAMES), width=112).grid(row=0, column=3, rowspan=2, padx=(0, 17))
        self.candidate_widgets[key] = {"card": card, "title": title, "thumbnail": thumbnail}
        if entry.get("thumbnail"):
            self.load_thumbnail(key, entry["thumbnail"])
        self.refresh_lists()
        return key

    def update_selection(self):
        selected = sum(item["selected"].get() for item in self.entries.values())
        self.candidate_title.configure(text=f"待下载  {len(self.entries)}")
        self.download_btn.configure(text=f"下载所选  {selected}" if selected else "选择要下载的视频",
                                     state="normal" if selected else "disabled")

    def toggle_all_results(self):
        select = not self.entries or not all(item["selected"].get() for item in self.entries.values())
        for item in self.entries.values():
            item["selected"].set(select)
        self.update_selection()

    def start_download(self):
        selected = [key for key, item in self.entries.items() if item["selected"].get()]
        for key in selected:
            item = self.entries[key]
            task_id = self.queue_download(item["entry"], item["mode"].get(), item["context"])
            if task_id:
                self.entries.pop(key)
                self.candidate_widgets.pop(key)["card"].destroy()
        self.refresh_lists()
        if selected:
            self.set_status("已加入下载任务，可继续粘贴其他链接。")

    def queue_download(self, entry, mode, context=None):
        if entry.get("media_kind") == "音频流" and mode != "仅音频":
            self.set_status("此项仅有音频，请将下载方式改为“仅音频”。")
            return None
        context = context or {}
        req = {key: entry[key] for key in ("url", "cookies", "headers", "media_kind", "playlist_item", "bilibili_playback") if key in entry}
        req.update(action="download", mode=MODE_NAMES[mode], output=context.get("output", str(self.output_dir)),
                   cookiefile=context.get("cookiefile", self.cookiefile))
        task_id = self.manager.submit(req, title=entry.get("title", "网页视频"))
        self.task_entries[task_id] = {**entry, "mode_label": mode}
        return task_id

    def refresh_lists(self):
        if not hasattr(self, "download_btn"):
            return
        self.update_selection()
        snapshots = self.manager.snapshots()
        inspecting = [task for task in snapshots if task["action"] == "inspect" and task["state"] in {"queued", "running"}]
        if inspecting:
            self.inspect_label.configure(text=f"正在识别 {len(inspecting)} 个网页 · 可以继续添加链接")
            self.inspect_label.grid(row=1, column=0, columnspan=3, sticky="ew", padx=18, pady=(0, 10))
        else:
            self.inspect_label.grid_remove()
        download_tasks = [task for task in snapshots if task["action"] in {"download", "merge"}]
        display_tasks = sorted(download_tasks + [task for task in snapshots if task["action"] == "inspect"
                                                  and task["state"] in {"error", "cancelled"}],
                               key=lambda task: task["created_at"])
        candidates_visible = self.current_page == "下载中心" and bool(self.entries)
        if candidates_visible:
            self.candidate_section.grid(row=1, column=0, sticky="ew", pady=(0, 15))
            for row, widgets in enumerate(self.candidate_widgets.values()):
                widgets["card"].grid(row=row, column=0, sticky="ew", pady=(0, 9))
        else:
            self.candidate_section.grid_remove()
        visible = []
        for task in display_tasks:
            state = task["state"]
            if self.current_page == "已完成" and state != "done":
                continue
            if self.current_page == "正在下载" and state not in {"queued", "running"}:
                continue
            visible.append(task)
        for widgets in self.task_widgets.values():
            widgets["card"].grid_remove()
        for row, task in enumerate(reversed(visible)):
            self.update_task(task)
            self.task_widgets[task["id"]]["card"].grid(row=row, column=0, sticky="ew", pady=(0, 9))
        self.tasks_title.configure(text="已完成" if self.current_page == "已完成" else "下载任务")
        self.task_count.configure(text=f"{len(visible)} 项 · 本次运行" if visible else "")
        show_task_section = bool(display_tasks) or self.current_page in {"正在下载", "已完成"}
        if show_task_section:
            self.tasks_section.grid(row=2, column=0, sticky="ew")
        else:
            self.tasks_section.grid_remove()
        if visible:
            self.filtered_empty.grid_remove()
        else:
            self.filtered_empty.grid()
        if not self.entries and not display_tasks and self.current_page == "下载中心":
            self.empty.grid(row=0, column=0, sticky="ew", pady=(10, 0))
        else:
            self.empty.grid_remove()
        active = sum(task["state"] == "running" for task in download_tasks)
        queued = sum(task["state"] == "queued" for task in download_tasks)
        completed = sum(task["state"] == "done" for task in download_tasks)
        self.summary_label.configure(text=f"{active} 个进行中  ·  {queued} 个等待" if active or queued else "自动选择最高可用质量")
        self.nav_buttons["正在下载"].configure(text=f"正在下载   {active + queued}" if active + queued else "正在下载")
        self.nav_buttons["已完成"].configure(text=f"已完成   {completed}" if completed else "已完成")

    def update_task(self, task):
        task_id = task["id"]
        if task["action"] == "inspect" and task["state"] not in {"error", "cancelled"}:
            return
        if task_id not in self.task_widgets:
            card = self.card(self.task_list)
            card.grid_columnconfigure(1, weight=1)
            badge = ctk.CTkLabel(card, text="↓", width=40, height=42, corner_radius=11,
                                fg_color=TINT, text_color=ACCENT, font=self.font(23))
            badge.grid(row=0, column=0, rowspan=2, padx=(17, 14), pady=(17, 11))
            title = self.label(card, task["title"], 13, True, anchor="w", wraplength=440, justify="left")
            title.grid(row=0, column=1, sticky="w", pady=(16, 3), padx=(0, 10))
            detail = self.label(card, "", 11, color=MUTED, anchor="w")
            detail.grid(row=1, column=1, sticky="ew", pady=(0, 10), padx=(0, 12))
            action = self.button(card, "取消", lambda key=task_id: self.manager.cancel(key), width=62, height=28)
            action.grid(row=0, column=2, rowspan=2, padx=(0, 16))
            progress = ctk.CTkProgressBar(card, height=4, corner_radius=2, fg_color=FIELD, progress_color="#8AA2B7")
            progress.grid(row=2, column=0, columnspan=3, sticky="ew", padx=17, pady=(0, 12))
            progress.set(0)
            self.task_widgets[task_id] = {"card": card, "title": title, "detail": detail,
                                          "action": action, "progress": progress, "badge": badge}
        widgets = self.task_widgets[task_id]
        state = task["state"]
        mode = "网页识别" if task["action"] == "inspect" else self.task_entries.get(task_id, {}).get("mode_label") or ("文件合并" if task["action"] == "merge" else MODE_LABELS.get(task.get("request", {}).get("mode"), "完整视频"))
        text = str(task.get("text") or STATE_NAMES.get(state, state)).splitlines()[0]
        if state == "done":
            text = "已保存 · 点击打开查看文件"
        elif state == "queued":
            text = "等待空闲位置，之后会自动开始"
        elif state == "cancelled":
            text = "已取消 · 可重新加入任务"
        widgets["detail"].configure(text=f"{mode}  ·  {text[:64]}", text_color=RED if state == "error" else MUTED)
        widgets["progress"].set(1 if state == "done" else min(1, max(0, task.get("progress", 0))))
        widgets["progress"].configure(progress_color=GREEN if state == "done" else "#8AA2B7")
        widgets["badge"].configure(text="✓" if state == "done" else "!" if state == "error" else "↓",
                                     text_color=GREEN if state == "done" else RED if state == "error" else ACCENT)
        if state in {"error", "cancelled"}:
            widgets["action"].configure(text="重试", state="normal", command=lambda key=task_id: self.retry_task(key))
        elif state == "done":
            widgets["action"].configure(text="打开", state="normal", command=lambda key=task_id: self.open_task(key))
        elif task.get("cancel_requested"):
            widgets["action"].configure(text="取消中", state="disabled")
        else:
            widgets["action"].configure(text="取消", state="normal", command=lambda key=task_id: self.manager.cancel(key))

    def retry_task(self, task_id):
        new_id = self.manager.retry(task_id)
        if new_id:
            self.task_entries[new_id] = dict(self.task_entries.get(task_id, {}))
            if task_id in self.inspections:
                self.inspections[new_id] = dict(self.inspections[task_id])
            self.set_status("任务已重新加入，不影响其他下载。")

    def open_task(self, task_id):
        task = self.manager.get(task_id)
        files = task.get("files", []) if task else []
        if files and Path(files[0]).is_file():
            subprocess.Popen(["explorer.exe", "/select,", str(Path(files[0]))], creationflags=NO_WINDOW)
        else:
            self.open_output()

    def load_thumbnail(self, key, url):
        if not self.thumbnail_pool:
            return
        if url in self.thumbnail_cache:
            self.apply_thumbnail(key, self.thumbnail_cache[url])
            return
        def fetch():
            try:
                parts = urlsplit(url)
                if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
                    return
                with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=8) as response:
                    data = response.read(3 * 1024 * 1024 + 1)
                if len(data) > 3 * 1024 * 1024:
                    return
                with Image.open(BytesIO(data)) as image:
                    image = ImageOps.fit(image.convert("RGB"), (208, 130), Image.Resampling.LANCZOS)
                self.events.put({"kind": "thumbnail", "key": key, "url": url, "image": image})
            except Exception:
                pass
        self.thumbnail_pool.submit(fetch)

    def apply_thumbnail(self, key, image):
        widgets = self.candidate_widgets.get(key)
        if widgets:
            photo = ctk.CTkImage(light_image=image, dark_image=image, size=(104, 65))
            widgets["thumbnail"].configure(text="", image=photo)
            widgets["image"] = photo

    def authenticate_task(self, req):
        prepared = self.authenticated_request(req)
        if prepared.get("action") in {"inspect", "download"}:
            host = urlsplit(prepared.get("url", "")).hostname or ""
            is_bilibili = host in {"bilibili.com", "b23.tv"} or host.endswith(".bilibili.com")
            if prepared.get("cookiefile"):
                self.events.put({"kind": "account_state", "text": "使用导入的登录文件"})
            elif is_bilibili and "cookies" in prepared:
                has_login = any(cookie.get("name") == "SESSDATA" for cookie in prepared["cookies"])
                self.events.put({"kind": "account_state", "text": "已读取 B 站登录" if has_login else "未读取到 B 站登录"})
        return prepared

    def authenticated_request(self, req):
        req = req.copy()
        if req.get("action") not in {"inspect", "download"}:
            return req
        if req.get("cookiefile"):
            req.pop("cookies", None)
            return req
        host = urlsplit(req["url"]).hostname or ""
        is_bilibili = host in {"bilibili.com", "b23.tv"} or host.endswith(".bilibili.com")
        if "cookies" in req and not is_bilibili:
            return req
        auth = self.capture.credentials_for(req["url"])
        if "cookies" in auth:
            req["cookies"] = auth["cookies"]
        if auth.get("headers"):
            headers = req.get("headers", {}).copy()
            for name, value in auth["headers"].items():
                headers = {key: old for key, old in headers.items() if key.lower() != name.lower()}
                headers[name] = value
            req["headers"] = headers
        return req

    def poll(self):
        if self.closing:
            return
        dirty = False
        try:
            for _ in range(200):
                event = self.events.get_nowait()
                kind = event.get("kind")
                task_id = event.get("task_id")
                if kind in {"task_added", "task_state", "task_finished"}:
                    dirty = True
                    task = event.get("task") or self.manager.get(task_id)
                    if task and task["action"] == "inspect":
                        if kind == "task_finished" and task["state"] == "error":
                            self.set_status("链接识别未完成，可在任务记录查看原因。")
                        elif task["state"] in {"queued", "running"}:
                            self.set_status("正在识别新链接，下载任务会继续。")
                elif kind == "result":
                    context = self.inspections.get(task_id, {"mode": self.mode.get()})
                    entries = event.get("entries", [])
                    for entry in entries:
                        if context.get("auto") and len(entries) == 1:
                            self.queue_download(entry, context.get("mode", "完整视频"), context)
                        else:
                            self.add_entry(entry, context)
                    self.set_status(f"识别到 {len(entries)} 个视频，选好后加入下载。")
                    dirty = True
                elif kind in {"progress", "status"} and task_id:
                    task = self.manager.get(task_id)
                    if task and task["action"] != "inspect":
                        self.update_task(task)
                    elif task and task["state"] == "running":
                        self.set_status(event.get("text", "正在识别视频信息…"))
                elif kind == "status":
                    self.set_status(event.get("text", ""))
                elif kind in {"log", "error", "done"}:
                    if event.get("text"):
                        self.log(event["text"], task_id)
                    dirty |= kind in {"error", "done"}
                elif kind == "captured":
                    self.add_entry(event["entry"])
                    self.log("捕获到一个网页媒体，可选择后下载。")
                    dirty = True
                elif kind == "browser_page":
                    self.url.delete(0, "end")
                    self.url.insert(0, event["url"])
                    self.recognize(event)
                elif kind == "capture_closed":
                    self.capture_active = False
                elif kind == "capture_error":
                    self.set_status("网页捕获未完成，请查看任务记录。")
                    self.log(event.get("text", "捕获未完成"))
                elif kind == "account_state":
                    self.account_label.configure(text=event["text"])
                elif kind == "thumbnail":
                    self.thumbnail_cache[event["url"]] = event["image"]
                    self.apply_thumbnail(event["key"], event["image"])
        except queue.Empty:
            pass
        if dirty:
            self.refresh_lists()
        self.after(80, self.poll)

    def save_settings(self):
        settings = {"output": str(self.output_dir), "clipboard": self.auto.get(),
                    "auto_download": self.auto_download.get(), "download_limit": int(self.limit_var.get())}
        try:
            self.settings_file.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            self.set_status("设置暂时无法保存，本次运行仍然有效。")

    def change_limit(self, value):
        self.limit_var.set(str(value))
        self.manager.set_download_limit(int(value))
        self.save_settings()
        self.set_status(f"同时下载 {value} 个；正在运行的任务会继续。")

    def enable_clipboard(self):
        try:
            self.last_clip = self.clipboard_get()
        except tk.TclError:
            self.last_clip = ""
        self.save_settings()
        self.set_status("已开启复制后识别，下载时复制新链接也会添加。" if self.auto.get() else "已关闭复制后识别。")

    def watch_clipboard(self):
        if self.closing:
            return
        if self.auto.get():
            try:
                text = self.clipboard_get()
                if text != self.last_clip:
                    self.last_clip = text
                    if urls_in(text):
                        self.recognize({"url": text})
            except tk.TclError:
                pass
        self.after(700, self.watch_clipboard)

    def open_capture(self):
        try:
            url = extract_url(self.url.get())
        except ValueError:
            url = "https://www.bilibili.com/"
        self.capture_active = True
        self.capture.start(url)
        self.set_status("正在打开登录窗口，登录后可直接粘贴新链接。")

    def browser_inspect(self):
        if not self.capture_active:
            self.set_status("请先打开左侧的“登录 / 网页捕获”。")
            return
        self.capture.current_page()

    def open_output(self):
        self.output_dir.mkdir(exist_ok=True, parents=True)
        os.startfile(self.output_dir)

    def choose_output(self):
        selected = filedialog.askdirectory(initialdir=str(self.output_dir if self.output_dir.exists() else ROOT))
        if selected:
            self.output_dir = Path(selected)
            self.dir_short.configure(text=self.output_dir.name)
            self.dir_label.configure(text=str(self.output_dir))
            self.save_settings()

    def build_settings(self):
        view = ctk.CTkScrollableFrame(self.page_host, fg_color="transparent", scrollbar_button_color=LINE)
        self.other_views["设置"] = view
        view.grid_columnconfigure(0, weight=1)
        general = self.card(view)
        general.grid(row=0, column=0, sticky="ew", pady=(3, 16))
        self.label(general, "添加与下载", 17, True).pack(anchor="w", padx=22, pady=(20, 13))
        self.switch(general, "复制链接后自动识别，下载过程中也能追加", self.auto, self.enable_clipboard).pack(anchor="w", padx=22, pady=8)
        self.switch(general, "只识别出一个视频时，自动加入下载", self.auto_download, self.save_settings).pack(anchor="w", padx=22, pady=(8, 13))
        row = ctk.CTkFrame(general, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=(4, 20))
        self.label(row, "同时下载数量", 13).pack(side="left")
        self.option(row, self.limit_var, ["1", "2", "3", "4"], self.change_limit, width=76).pack(side="right")
        directory = self.card(view)
        directory.grid(row=1, column=0, sticky="ew", pady=(0, 16))
        self.label(directory, "保存位置", 17, True).pack(anchor="w", padx=22, pady=(18, 7))
        self.dir_label = self.label(directory, str(self.output_dir), 12, color=MUTED, anchor="w", wraplength=610, justify="left")
        self.dir_label.pack(anchor="w", fill="x", padx=22)
        self.button(directory, "更改目录", self.choose_output).pack(anchor="w", padx=22, pady=(12, 18))
        login = self.card(view)
        login.grid(row=2, column=0, sticky="ew", pady=(0, 16))
        self.label(login, "网站登录", 17, True).pack(anchor="w", padx=22, pady=(18, 6))
        self.label(login, "在拾影打开的网页窗口中登录后，之后的识别和下载会自动复用。", 12, color=MUTED, wraplength=610, justify="left").pack(anchor="w", padx=22)
        login_row = ctk.CTkFrame(login, fg_color="transparent")
        login_row.pack(fill="x", padx=22, pady=(14, 10))
        self.button(login_row, "打开登录窗口", self.open_capture, primary=True, width=122).pack(side="left", padx=(0, 8))
        self.button(login_row, "导入登录文件…", self.import_cookies, width=126).pack(side="left", padx=(0, 8))
        self.button(login_row, "清除本次导入", self.clear_cookies, width=112).pack(side="left")
        self.cookie_label = self.label(login, "未导入文件 · 默认使用拾影内的登录", 11, color=MUTED)
        self.cookie_label.pack(anchor="w", padx=22, pady=(0, 17))
        self.label(view, "三种下载方式都选择账号可获取的最高质量，保留原始编码。\n已完成列表保留本次运行记录；视频文件始终保存在下载目录。", 12, color=MUTED, justify="left", anchor="w").grid(row=3, column=0, sticky="ew", padx=6, pady=5)

    def import_cookies(self):
        path = filedialog.askopenfilename(title="选择登录文件", filetypes=[("Cookies 文本", "*.txt")])
        if path:
            self.cookiefile = path
            self.cookie_label.configure(text=f"本次使用：{Path(path).name}")
            self.set_status("已导入登录文件，新添加的任务会使用该文件。")

    def clear_cookies(self):
        self.cookiefile = ""
        self.cookie_label.configure(text="未导入文件 · 默认使用拾影内的登录")
        self.set_status("已清除本次导入，之后使用拾影内的登录。")

    def build_merge(self):
        view = ctk.CTkFrame(self.page_host, fg_color="transparent")
        view.grid_columnconfigure(0, weight=1)
        view.grid_rowconfigure(2, weight=1)
        self.other_views["文件合并"] = view
        self.label(view, "保留原始编码，把分开的画面与声音放到一起。", 13, color=MUTED, anchor="w").grid(row=0, column=0, sticky="ew", padx=7, pady=(4, 17))
        kind = ctk.StringVar(value="音画合并")
        ctk.CTkSegmentedButton(view, values=["音画合并", "多段拼接"], variable=kind, command=self.show_merge,
                               font=self.font(13), height=34, fg_color=LINE, selected_color=ACCENT,
                               selected_hover_color=HOVER, unselected_color=FIELD, unselected_hover_color=TINT,
                               text_color=INK).grid(row=1, column=0, sticky="w", padx=6, pady=(0, 16))
        self.merge_pages = {name: self.card(view) for name in ("音画合并", "多段拼接")}
        mux = self.merge_pages["音画合并"]
        self.label(mux, "配对视频和音频", 18, True).pack(anchor="w", padx=24, pady=(23, 5))
        self.label(mux, "分别选择文件，完成后另存为一个新文件。", 12, color=MUTED).pack(anchor="w", padx=24, pady=(0, 12))
        self.video_path = ctk.StringVar()
        self.audio_path = ctk.StringVar()
        for text, variable in (("视频文件", self.video_path), ("音频文件", self.audio_path)):
            self.label(mux, text, 12, True).pack(anchor="w", padx=24, pady=(16, 6))
            row = ctk.CTkFrame(mux, fg_color="transparent")
            row.pack(fill="x", padx=24)
            ctk.CTkEntry(row, textvariable=variable, height=40, fg_color=FIELD, border_color=LINE,
                         text_color=INK, font=self.font(12), corner_radius=8).pack(side="left", fill="x", expand=True, padx=(0, 9))
            self.button(row, "选择文件", lambda v=variable: self.pick_media(v), height=40).pack(side="right")
        self.button(mux, "合并并另存为…", lambda: self.start_merge("mux"), primary=True, width=150).pack(anchor="e", padx=24, pady=26)
        concat = self.merge_pages["多段拼接"]
        self.label(concat, "按顺序拼接视频", 18, True).pack(anchor="w", padx=24, pady=(23, 5))
        self.label(concat, "片段的编码、尺寸、帧率和音轨参数需要一致。", 12, color=MUTED).pack(anchor="w", padx=24)
        self.parts = tk.Listbox(concat, bg=FIELD, fg=INK, selectbackground="#CBD9E5", selectforeground=INK,
                               font=("Microsoft YaHei UI", 11), borderwidth=0, highlightthickness=0, height=6)
        self.parts.pack(fill="both", expand=True, padx=24, pady=(17, 12))
        controls = ctk.CTkFrame(concat, fg_color="transparent")
        controls.pack(fill="x", padx=24, pady=(0, 22))
        for text, callback, width in (("添加文件", self.add_parts, 90), ("上移", lambda: self.move_part(-1), 55),
                                      ("下移", lambda: self.move_part(1), 55), ("移除", self.remove_part, 55)):
            self.button(controls, text, callback, width=width).pack(side="left", padx=(0, 7))
        self.button(controls, "拼接并另存为…", lambda: self.start_merge("concat"), primary=True, width=140).pack(side="right")
        self.merge_status = self.label(view, "合并任务可以与视频下载同时进行。", 11, color=MUTED, anchor="w")
        self.merge_status.grid(row=3, column=0, sticky="ew", padx=7, pady=14)
        self.show_merge("音画合并")

    def show_merge(self, name):
        for key, panel in self.merge_pages.items():
            if key == name:
                panel.grid(row=2, column=0, sticky="nsew")
            else:
                panel.grid_remove()

    def pick_media(self, variable):
        path = filedialog.askopenfilename(title="选择媒体文件", filetypes=[("媒体文件", "*.mp4 *.mkv *.webm *.mov *.m4a *.mp3 *.aac *.opus *.ts *.m4s"), ("所有文件", "*.*")])
        if path:
            variable.set(path)

    def add_parts(self):
        paths = filedialog.askopenfilenames(filetypes=[("视频文件", "*.mp4 *.mkv *.webm *.mov *.ts *.flv"), ("所有文件", "*.*")])
        self.concat_paths.extend(paths)
        self.refresh_parts()

    def refresh_parts(self):
        self.parts.delete(0, "end")
        for number, path in enumerate(self.concat_paths, 1):
            self.parts.insert("end", f"  {number:02}    {Path(path).name}")

    def move_part(self, step):
        selected = self.parts.curselection()
        if selected and 0 <= selected[0] + step < len(self.concat_paths):
            index, target = selected[0], selected[0] + step
            self.concat_paths[index], self.concat_paths[target] = self.concat_paths[target], self.concat_paths[index]
            self.refresh_parts()
            self.parts.selection_set(target)

    def remove_part(self):
        if self.parts.curselection():
            self.concat_paths.pop(self.parts.curselection()[0])
            self.refresh_parts()

    def start_merge(self, mode):
        inputs = [self.video_path.get(), self.audio_path.get()] if mode == "mux" else list(self.concat_paths)
        if len(inputs) < 2 or any(not Path(path).is_file() for path in inputs):
            self.set_status("请先选择有效的视频和音频文件。" if mode == "mux" else "请至少添加两个有效的视频片段。")
            return
        target = filedialog.asksaveasfilename(title="保存合并结果", defaultextension=".mkv", initialfile="音画合并.mkv" if mode == "mux" else "视频拼接.mkv", filetypes=[("MKV 视频", "*.mkv"), ("MP4 视频", "*.mp4")])
        if target:
            title = ("音画合并" if mode == "mux" else "视频拼接") + " · " + Path(target).name
            self.manager.submit({"action": "merge", "mode": mode, "inputs": inputs, "target": target}, title=title)
            self.merge_status.configure(text="已加入任务，可在“下载中心”查看进度。")
            self.set_status("已添加合并任务，其他下载会继续。")

    def log(self, text, task_id=None):
        task = self.manager.get(task_id) if task_id else None
        prefix = f"[{task['title'][:24]}] " if task else ""
        line = time.strftime("%H:%M  ") + brief_error(prefix + str(text))
        self.log_lines.append(line)
        if task_id:
            self.task_logs.setdefault(task_id, deque(maxlen=100)).append(line)
        if self.log_window is not None and self.log_window.winfo_exists():
            self.logbox.configure(state="normal")
            self.logbox.insert("end", "\n" + line)
            self.logbox.see("end")
            self.logbox.configure(state="disabled")

    def show_log(self):
        if self.log_window is not None and self.log_window.winfo_exists():
            self.log_window.deiconify()
            self.log_window.lift()
            return
        win = self.log_window = ctk.CTkToplevel(self)
        win.title("任务记录 · 拾影")
        win.geometry("740x440")
        win.configure(fg_color=BG)
        self.label(win, "任务记录", 21, True).pack(anchor="w", padx=22, pady=(20, 12))
        self.logbox = ctk.CTkTextbox(win, font=self.font(12), wrap="word", fg_color=PANEL, text_color=INK)
        self.logbox.pack(fill="both", expand=True, padx=20, pady=(0, 20))
        self.logbox.insert("end", "\n".join(self.log_lines) or "暂无任务记录")
        self.logbox.configure(state="disabled")

    def run_worker(self, req):
        """Compatibility worker; normal UI jobs are owned by TaskManager."""
        command = [sys.executable, "--worker"] if getattr(sys, "frozen", False) else [sys.executable, "-u", str(ROOT / "app.py"), "--worker"]
        terminal_event = False
        try:
            req = self.authenticated_request(req)
            if self.cancelled:
                return
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW, env=env)
            self.process = proc
            threading.Thread(target=lambda: proc.stderr.read(), daemon=True).start()
            if self.cancelled:
                self.kill_process(proc)
                return
            proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            proc.stdin.close()
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("kind") == "result":
                    for entry in event.get("entries", []):
                        if "cookies" in req:
                            entry.setdefault("cookies", req["cookies"])
                        if req.get("headers"):
                            entry["headers"] = {**req["headers"], **entry.get("headers", {})}
                terminal_event |= event.get("kind") in {"error", "done", "result"}
                self.events.put(event)
            code = proc.wait()
            if not self.cancelled and (code != 0 or not terminal_event):
                if not terminal_event:
                    self.events.put({"kind": "error", "text": "任务意外退出，请重试。"})
        except Exception as error:
            self.events.put({"kind": "error", "text": brief_error(error)})
        finally:
            self.process = None
            self.events.put({"kind": "worker_exit"})

    def kill_process(self, proc):
        if proc and proc.poll() is None:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)

    def close(self):
        if self.closing:
            return
        active = [task for task in self.manager.snapshots() if task["state"] in {"queued", "running"}]
        if active and not messagebox.askyesno("退出拾影", f"还有 {len(active)} 项任务，退出会停止这些任务。确定退出吗？"):
            return
        self.closing = True
        self.capture.stop()
        self.manager.close(wait=False)
        if self.thumbnail_pool:
            self.thumbnail_pool.shutdown(wait=False, cancel_futures=True)
        self.destroy()
