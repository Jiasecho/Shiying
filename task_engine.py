"""Independent worker processes and download scheduling for the desktop app.

Requests and login information live in memory only. The GUI consumes tagged
events without sharing a mutable "current request" between concurrent jobs.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from typing import Callable
from uuid import uuid4

from core import NO_WINDOW, ROOT, brief_error


TERMINAL_STATES = frozenset({"done", "error", "cancelled"})
ACTIVE_STATES = frozenset({"queued", "running"})


@dataclass
class _Task:
    id: str
    request: dict
    title: str
    action: str
    dedup_key: tuple
    created_at: float = field(default_factory=time.time)
    state: str = "queued"
    progress: float = 0.0
    text: str = "等待开始"
    files: list = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    process: subprocess.Popen | None = None
    terminal_kind: str | None = None
    terminal_text: str = ""


class TaskManager:
    """Schedule inspect/merge separately from a bounded download pool.

    ``runner``, when supplied for testing, is called as
    ``runner(task_id, authenticated_request, cancel_event, emit)`` and returns
    the child exit code (or None for zero). ``emit`` takes a worker event dict.
    Each attempt gets a fresh ID, including retries, so late events from an old
    attempt cannot alter its replacement.
    """

    def __init__(self, events: queue.Queue, authenticate: Callable | None = None,
                 download_limit: int = 2, runner: Callable | None = None,
                 worker_command=None):
        self.events = events
        self.authenticate = authenticate or (lambda req: req)
        self.download_limit = self._validate_limit(download_limit)
        self._runner = runner
        self._worker_command = list(worker_command) if worker_command is not None else None
        self._condition = threading.Condition(threading.RLock())
        self._tasks: dict[str, _Task] = {}
        self._threads: set[threading.Thread] = set()
        self._kill_threads: set[threading.Thread] = set()
        self._closed = False
        self._dispatcher = threading.Thread(target=self._dispatch, name="shiying-scheduler", daemon=True)
        self._dispatcher.start()

    @staticmethod
    def _validate_limit(value):
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 4:
            raise ValueError("同时下载数量应为 1 到 4。")
        return value

    @staticmethod
    def _dedup_key(req):
        action = req["action"]
        if action == "merge":
            return action, os.path.normcase(os.path.abspath(str(req.get("target", ""))))
        output = str(req.get("output", ROOT / "videos"))
        return (action, req.get("url", ""), req.get("mode", "full"),
                json.dumps(req.get("playlist_item"), sort_keys=True, ensure_ascii=False),
                os.path.normcase(os.path.abspath(output)))

    @staticmethod
    def _snapshot(task):
        return {"id": task.id, "title": task.title, "action": task.action,
                "state": task.state, "progress": task.progress, "text": task.text,
                "files": list(task.files), "request": deepcopy(task.request),
                "created_at": task.created_at, "cancel_requested": task.cancel_event.is_set()}

    def get(self, task_id):
        with self._condition:
            task = self._tasks.get(task_id)
            return self._snapshot(task) if task is not None else None

    def snapshots(self):
        with self._condition:
            return [self._snapshot(task) for task in self._tasks.values()]

    def counts(self):
        with self._condition:
            counts = Counter(task.state for task in self._tasks.values())
            counts["active"] = counts["queued"] + counts["running"]
            counts["downloading"] = sum(t.action == "download" and t.state == "running"
                                        for t in self._tasks.values())
            return {key: counts[key] for key in
                    ("queued", "running", "done", "error", "cancelled", "active", "downloading")}

    def _state_event(self, kind, task):
        self.events.put({"kind": kind, "task_id": task.id, "task": self._snapshot(task)})

    def submit(self, req, title=""):
        request = deepcopy(req)
        action = request.get("action")
        if action not in {"inspect", "download", "merge"}:
            raise ValueError("不支持的任务类型。")
        key = self._dedup_key(request)
        with self._condition:
            if self._closed:
                raise RuntimeError("拾影正在关闭，不能添加新任务。")
            duplicate = next((task for task in self._tasks.values()
                              if task.state in ACTIVE_STATES and task.dedup_key == key), None)
            if duplicate is not None:
                return duplicate.id
            task = _Task(id=uuid4().hex, request=request,
                         title=title or request.get("title") or request.get("url") or "文件合并",
                         action=action, dedup_key=key)
            self._tasks[task.id] = task
            self._state_event("task_added", task)
            self._condition.notify_all()
            return task.id

    def retry(self, task_id):
        with self._condition:
            task = self._tasks.get(task_id)
            if task is None or task.state not in {"error", "cancelled"}:
                return None
            request, title = deepcopy(task.request), task.title
        return self.submit(request, title)

    def set_download_limit(self, value):
        value = self._validate_limit(value)
        with self._condition:
            self.download_limit = value
            self._condition.notify_all()

    def _finish(self, task, state, text):
        # The caller holds the condition; only one path finishes each attempt.
        if task.state in TERMINAL_STATES:
            return
        task.state = state
        task.text = text
        if state == "done":
            task.progress = 1.0
        task.process = None
        self._state_event("task_state", task)
        self._state_event("task_finished", task)
        self._condition.notify_all()

    def cancel(self, task_id):
        with self._condition:
            task = self._tasks.get(task_id)
            if task is None or task.state not in ACTIVE_STATES or task.cancel_event.is_set():
                return False
            task.cancel_event.set()
            if task.state == "queued":
                self._finish(task, "cancelled", "已取消")
            else:
                task.text = "正在取消…"
                self._state_event("task_state", task)
                if task.process is not None:
                    self._kill_async(task.process)
            self._condition.notify_all()
            return True

    def close(self, wait=False, timeout=10.0):
        with self._condition:
            self._closed = True
            for task in self._tasks.values():
                if task.state in ACTIVE_STATES and not task.cancel_event.is_set():
                    task.cancel_event.set()
                    if task.state == "queued":
                        self._finish(task, "cancelled", "已取消")
                    else:
                        task.text = "正在取消…"
                        self._state_event("task_state", task)
                        if task.process is not None:
                            self._kill_async(task.process)
            self._condition.notify_all()
        if wait:
            deadline = time.monotonic() + max(0, timeout)
            self._dispatcher.join(max(0, deadline - time.monotonic()))
            while True:
                with self._condition:
                    threads = list(self._threads | self._kill_threads)
                if not threads or time.monotonic() >= deadline:
                    break
                for thread in threads:
                    thread.join(max(0, deadline - time.monotonic()))

    def _dispatch(self):
        with self._condition:
            while not self._closed:
                running = Counter(task.action for task in self._tasks.values() if task.state == "running")
                limits = {"inspect": 1, "download": self.download_limit, "merge": 1}
                started = False
                for task in self._tasks.values():
                    if task.state != "queued" or running[task.action] >= limits[task.action]:
                        continue
                    task.state = "running"
                    task.text = "正在识别…" if task.action == "inspect" else "准备下载…" if task.action == "download" else "准备合并…"
                    running[task.action] += 1
                    self._state_event("task_state", task)
                    thread = threading.Thread(target=self._execute, args=(task,),
                                              name=f"shiying-{task.action}-{task.id[:6]}", daemon=True)
                    self._threads.add(thread)
                    thread.start()
                    started = True
                if not started:
                    self._condition.wait()

    def _emit_worker(self, task, req, event):
        if not isinstance(event, dict) or not isinstance(event.get("kind"), str):
            return
        kind = event["kind"]
        if kind not in {"progress", "status", "log", "error", "result", "done"}:
            return
        event = deepcopy(event)
        with self._condition:
            if task.cancel_event.is_set() or task.state != "running" or task.terminal_kind is not None:
                return
            if kind == "result":
                entries = event.get("entries")
                if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
                    return
                for entry in entries:
                    if "cookies" in req:
                        entry.setdefault("cookies", deepcopy(req["cookies"]))
                    if "bilibili_playback" in req:
                        entry.setdefault("bilibili_playback", deepcopy(req["bilibili_playback"]))
                    if req.get("headers"):
                        entry["headers"] = {**req["headers"], **entry.get("headers", {})}
            if kind == "progress":
                try:
                    progress = float(event.get("value", 0))
                except (TypeError, ValueError):
                    progress = 0
                if math.isfinite(progress):
                    task.progress = max(task.progress, min(1.0, max(0.0, progress)))
                event["value"] = task.progress
            if kind in {"status", "progress", "error", "done"} and isinstance(event.get("text"), str):
                task.text = event["text"]
            if kind in {"error", "result", "done"}:
                expected = "result" if task.action == "inspect" else "done"
                if kind != "error" and kind != expected:
                    return
                task.terminal_kind = kind
                task.terminal_text = event.get("text") or ("识别完成" if kind == "result" else "任务完成")
                if kind == "done":
                    task.files = [path for path in event.get("files", []) if isinstance(path, str)]
            event["task_id"] = task.id
            self.events.put(event)

    def _execute(self, task):
        state, text = "error", "任务意外退出，请重试。"
        try:
            if task.action in {"inspect", "download"}:
                self._emit_worker(task, task.request, {"kind": "status", "text": "正在读取网站登录状态…"})
            request = self.authenticate(deepcopy(task.request))
            if not isinstance(request, dict):
                raise RuntimeError("无法准备当前任务的登录状态。")
            if task.cancel_event.is_set():
                state, text = "cancelled", "已取消"
                return
            emit = lambda event: self._emit_worker(task, request, event)
            if task.action in {"inspect", "download"}:
                emit({"kind": "status", "text": "正在识别视频信息…" if task.action == "inspect" else "正在获取下载信息…"})
            if self._runner is not None:
                code = self._runner(task.id, request, task.cancel_event, emit)
            else:
                code = self._run_process(task, request, emit)
            if task.cancel_event.is_set():
                state, text = "cancelled", "已取消"
            elif code not in (None, 0):
                text = task.terminal_text if task.terminal_kind == "error" else "任务意外退出，请重试。"
            elif task.terminal_kind == "error":
                text = task.terminal_text
            elif task.terminal_kind == ("result" if task.action == "inspect" else "done"):
                state, text = "done", task.terminal_text
            if state == "error" and task.terminal_kind != "error":
                emit({"kind": "error", "text": text})
        except Exception as error:
            if task.cancel_event.is_set():
                state, text = "cancelled", "已取消"
            else:
                text = brief_error(error)
                self._emit_worker(task, task.request, {"kind": "error", "text": text})
        finally:
            with self._condition:
                if task.cancel_event.is_set():
                    state, text = "cancelled", "已取消"
                self._finish(task, state, text)
                self._threads.discard(threading.current_thread())
                self._condition.notify_all()

    def _run_process(self, task, req, emit):
        if task.cancel_event.is_set():
            return 0
        command = self._worker_command or (
            [sys.executable, "--worker"] if getattr(sys, "frozen", False)
            else [sys.executable, "-u", str(ROOT / "app.py"), "--worker"])
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                creationflags=NO_WINDOW, env=env)
        with self._condition:
            task.process = proc
            cancelled = task.cancel_event.is_set()
            if cancelled:
                self._kill_async(proc)
        # Discard diagnostics; a child must not fill stderr while we're reading stdout.
        stderr_reader = threading.Thread(target=lambda: proc.stderr.read(), daemon=True)
        stderr_reader.start()
        try:
            if not cancelled:
                proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            proc.stdin.close()
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except (ValueError, TypeError):
                    continue
                emit(event)
            return proc.wait()
        finally:
            if proc.poll() is None:
                self._kill_async(proc)
            proc.stdout.close()
            if not proc.stdin.closed:
                proc.stdin.close()
            stderr_reader.join(timeout=1)
            if not stderr_reader.is_alive():
                proc.stderr.close()

    def _kill_async(self, proc):
        if proc.poll() is not None:
            return
        def kill():
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                   capture_output=True, creationflags=NO_WINDOW, timeout=8)
                else:
                    proc.kill()
                if proc.poll() is None:
                    proc.kill()
            except (OSError, subprocess.SubprocessError):
                try:
                    proc.kill()
                except OSError:
                    pass
            finally:
                with self._condition:
                    self._kill_threads.discard(threading.current_thread())
                    self._condition.notify_all()
        # Keep the short shutdown helper alive even after the GUI window closes.
        thread = threading.Thread(target=kill, name="shiying-stop-worker", daemon=False)
        self._kill_threads.add(thread)
        thread.start()
