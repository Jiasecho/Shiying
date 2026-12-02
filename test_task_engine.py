"""Scheduler overlap, per-job cancellation, and real child-process IPC tests."""
from copy import deepcopy
import json
import queue
import sys
import threading
import time
from unittest import TestCase, main

from task_engine import TaskManager, TERMINAL_STATES


def request(name, action="download", **values):
    return {"action": action, "url": "https://example.invalid/" + name,
            "mode": "full", "output": "synthetic-output", **values}


class ControlledRunner:
    def __init__(self):
        self.lock = threading.Lock()
        self.started = []
        self.active = set()
        self.releases = {}
        self.emitters = {}
        self.requests = {}
        self.max_downloads = 0

    def release(self, task_id):
        with self.lock:
            self.releases[task_id].set()

    def __call__(self, task_id, req, cancelled, emit):
        release = threading.Event()
        with self.lock:
            self.started.append(task_id)
            self.active.add(task_id)
            self.releases[task_id] = release
            self.emitters[task_id] = emit
            self.requests[task_id] = deepcopy(req)
            self.max_downloads = max(self.max_downloads, sum(
                self.requests[item]["action"] == "download" for item in self.active))
        try:
            emit({"kind": "progress", "value": 0.2, "text": req["url"]})
            while not release.wait(0.005):
                if cancelled.is_set():
                    return 0
            if req["action"] == "inspect":
                emit({"kind": "result", "entries": [{"url": req["url"], "title": req["url"]}]})
            else:
                emit({"kind": "done", "files": [req["url"].rsplit("/", 1)[-1]], "text": "Finished"})
            return 0
        finally:
            with self.lock:
                self.active.discard(task_id)


CHILD = r'''
import json, os, sys, time
req=json.loads(sys.stdin.readline())
if req.get('noise'):
    print('third-party non-JSON diagnostic',flush=True)
    print('{invalid json',flush=True)
print(json.dumps({'kind':'log','text':'started:'+req['marker']}),flush=True)
if req.get('exit_without_result'):
    raise SystemExit(0)
if req.get('stderr_noise'):
    sys.stderr.write('diagnostics\n'*20000)
    sys.stderr.flush()
deadline=time.monotonic()+req.get('delay',0)
while time.monotonic()<deadline:
    time.sleep(0.01)
if req['action']=='inspect':
    print(json.dumps({'kind':'result','entries':[{'title':req['marker'],'url':req['url']}]}),flush=True)
else:
    print(json.dumps({'kind':'done','text':'finished:'+req['marker'],'files':[req['marker']]}),flush=True)
'''


class TaskEngineTests(TestCase):
    def setUp(self):
        self.events = queue.Queue()
        self.managers = []
        self.addCleanup(self.cleanup_managers)

    def cleanup_managers(self):
        for manager in self.managers:
            manager.close(wait=True, timeout=4)

    def manager(self, **kwargs):
        manager = TaskManager(self.events, **kwargs)
        self.managers.append(manager)
        return manager

    def wait_for(self, condition, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.005)
        self.fail("Timed out waiting for task condition")

    def finished(self, manager, task_id):
        return self.wait_for(lambda: manager.get(task_id)["state"] in TERMINAL_STATES)

    def observed(self, kind=None, task_id=None):
        with self.events.mutex:
            return [deepcopy(item) for item in self.events.queue
                    if (kind is None or item["kind"] == kind)
                    and (task_id is None or item.get("task_id") == task_id)]

    def test_two_downloads_overlap_and_third_waits(self):
        runner = ControlledRunner()
        manager = self.manager(runner=runner)
        first, second, third = [manager.submit(request(name), name) for name in ("first", "second", "third")]
        self.wait_for(lambda: len(runner.started) == 2)
        self.assertEqual(manager.get(third)["state"], "queued")
        self.assertEqual(runner.active, {first, second})
        runner.release(first)
        self.wait_for(lambda: third in runner.started)
        self.assertEqual(runner.max_downloads, 2)
        runner.release(second)
        runner.release(third)
        self.finished(manager, third)

    def test_new_link_inspects_and_merge_runs_while_download_slots_are_full(self):
        runner = ControlledRunner()
        manager = self.manager(runner=runner)
        downloads = [manager.submit(request(name)) for name in ("download1", "download2")]
        self.wait_for(lambda: all(task in runner.started for task in downloads))
        inspect = manager.submit(request("new-pasted-link", "inspect"))
        merge = manager.submit({"action": "merge", "target": "synthetic-merge.mkv", "url": "merge"})
        another_inspect = manager.submit(request("next-pasted-link", "inspect"))
        self.wait_for(lambda: inspect in runner.started and merge in runner.started)
        self.assertEqual(manager.get(another_inspect)["state"], "queued")
        self.assertEqual(len(runner.active), 4)
        runner.release(inspect)
        self.wait_for(lambda: another_inspect in runner.started)
        self.assertEqual(manager.get(downloads[0])["state"], "running")

    def test_cancelling_one_download_leaves_other_running_and_starts_next(self):
        runner = ControlledRunner()
        manager = self.manager(runner=runner)
        first, second, third = [manager.submit(request(name)) for name in ("one", "two", "three")]
        self.wait_for(lambda: len(runner.started) == 2)
        self.assertTrue(manager.cancel(first))
        self.finished(manager, first)
        self.wait_for(lambda: third in runner.started)
        self.assertEqual(manager.get(first)["state"], "cancelled")
        self.assertEqual(manager.get(second)["state"], "running")
        self.assertFalse(self.observed("done", first))

    def test_queued_cancel_never_reaches_runner(self):
        runner = ControlledRunner()
        manager = self.manager(runner=runner, download_limit=1)
        first = manager.submit(request("one"))
        self.wait_for(lambda: first in runner.started)
        second = manager.submit(request("two"))
        self.assertTrue(manager.cancel(second))
        self.assertEqual(manager.get(second)["state"], "cancelled")
        runner.release(first)
        self.finished(manager, first)
        self.assertNotIn(second, runner.started)
        self.assertEqual(len(self.observed("task_finished", second)), 1)

    def test_capacity_increase_starts_waiting_job_and_decrease_keeps_running_jobs(self):
        runner = ControlledRunner()
        manager = self.manager(runner=runner, download_limit=1)
        ids = [manager.submit(request(str(n))) for n in range(4)]
        self.wait_for(lambda: len(runner.started) == 1)
        manager.set_download_limit(3)
        self.wait_for(lambda: len(runner.started) == 3)
        manager.set_download_limit(1)
        runner.release(ids[0])
        runner.release(ids[1])
        self.finished(manager, ids[1])
        self.assertEqual(manager.get(ids[2])["state"], "running")
        self.assertEqual(manager.get(ids[3])["state"], "queued")
        runner.release(ids[2])
        self.wait_for(lambda: ids[3] in runner.started)
        self.assertEqual(runner.max_downloads, 3)

    def test_active_duplicates_share_id_and_completed_inspection_can_run_again(self):
        runner = ControlledRunner()
        manager = self.manager(runner=runner)
        original = request("same", "inspect")
        first = manager.submit(original)
        self.assertEqual(manager.submit(original), first)
        self.wait_for(lambda: first in runner.started)
        runner.release(first)
        self.finished(manager, first)
        second = manager.submit(original)
        self.assertNotEqual(first, second)

    def test_snapshot_and_request_are_isolated_from_mutations(self):
        runner = ControlledRunner()
        manager = self.manager(runner=runner)
        req = request("original", headers={"User-Agent": "original"})
        task_id = manager.submit(req)
        req["headers"]["User-Agent"] = "changed-by-caller"
        self.wait_for(lambda: task_id in runner.started)
        snapshot = manager.get(task_id)
        snapshot["request"]["headers"]["User-Agent"] = "changed-snapshot"
        self.assertEqual(manager.get(task_id)["request"]["headers"]["User-Agent"], "original")
        self.assertEqual(runner.requests[task_id]["headers"]["User-Agent"], "original")

    def test_retry_uses_new_id_and_old_late_events_cannot_modify_either_attempt(self):
        runner = ControlledRunner()
        manager = self.manager(runner=runner)
        original = manager.submit(request("retry", mode="audio"), "Audio title")
        self.wait_for(lambda: original in runner.started)
        manager.cancel(original)
        self.finished(manager, original)
        retried = manager.retry(original)
        self.assertNotEqual(retried, original)
        self.wait_for(lambda: retried in runner.started)
        runner.emitters[original]({"kind": "done", "files": ["wrong-old-file"], "text": "Late"})
        self.assertEqual(manager.get(original)["state"], "cancelled")
        self.assertEqual(manager.get(retried)["state"], "running")
        self.assertEqual(manager.get(retried)["title"], "Audio title")
        self.assertEqual(manager.get(retried)["request"]["mode"], "audio")
        self.assertFalse(self.observed("done", original))
        runner.release(retried)
        self.finished(manager, retried)
        self.assertEqual(len(self.observed("task_finished", original)), 1)

    def test_cancel_during_authentication_never_launches_child_or_runner(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def authenticate(req):
            entered.set()
            release.wait(2)
            return req
        runner = ControlledRunner()
        manager = self.manager(authenticate=authenticate, runner=runner)
        task_id = manager.submit(request("login-in-progress"))
        self.assertTrue(entered.wait(1))
        manager.cancel(task_id)
        release.set()
        self.finished(manager, task_id)
        self.assertFalse(runner.started)
        self.assertEqual(manager.get(task_id)["state"], "cancelled")

    def test_close_during_authentication_cancels_everything_and_rejects_submit(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def authenticate(req):
            entered.set()
            release.wait(2)
            return req
        runner = ControlledRunner()
        manager = self.manager(authenticate=authenticate, runner=runner, download_limit=1)
        first = manager.submit(request("first"))
        second = manager.submit(request("second"))
        self.assertTrue(entered.wait(1))
        manager.close()
        release.set()
        self.finished(manager, first)
        self.assertEqual(manager.get(second)["state"], "cancelled")
        self.assertFalse(runner.started)
        with self.assertRaises(RuntimeError):
            manager.submit(request("after-close"))

    def test_auth_error_is_reported_once_without_starting_worker(self):
        runner = ControlledRunner()
        def authenticate(req):
            raise RuntimeError("读取登录状态超时")
        manager = self.manager(authenticate=authenticate, runner=runner)
        task_id = manager.submit(request("failed-login"))
        self.finished(manager, task_id)
        self.assertEqual(manager.get(task_id)["state"], "error")
        self.assertEqual(len(self.observed("error", task_id)), 1)
        self.assertEqual(len(self.observed("task_finished", task_id)), 1)
        self.assertFalse(runner.started)

    def test_real_child_ipc_retains_each_links_authenticated_playback_and_noise_is_ignored(self):
        def authenticate(req):
            req["cookies"] = [{"name": "SESSDATA", "value": "synthetic-session-for-" + req["marker"]}]
            req["headers"] = {"User-Agent": "synthetic-browser-" + req["marker"]}
            return req
        manager = self.manager(authenticate=authenticate, worker_command=[sys.executable, "-u", "-c", CHILD])
        first = manager.submit(request("one", "inspect", marker="one", noise=True, stderr_noise=True,
                                       bilibili_playback=[{"bvid": "BVone", "data": {}}]))
        second = manager.submit(request("two", "inspect", marker="two",
                                        bilibili_playback=[{"bvid": "BVtwo", "data": {}}]))
        self.finished(manager, first)
        self.finished(manager, second)
        for task_id, marker in ((first, "one"), (second, "two")):
            result = self.observed("result", task_id)[0]["entries"][0]
            self.assertEqual(result["title"], marker)
            self.assertEqual(result["cookies"][0]["value"], "synthetic-session-for-" + marker)
            self.assertEqual(result["headers"]["User-Agent"], "synthetic-browser-" + marker)
            self.assertEqual(result["bilibili_playback"][0]["bvid"], "BV" + marker)
            self.assertEqual(manager.get(task_id)["state"], "done")

    def test_real_children_overlap_cancel_one_and_other_still_finishes(self):
        manager = self.manager(worker_command=[sys.executable, "-u", "-c", CHILD])
        first = manager.submit(request("one", marker="one", delay=3))
        second = manager.submit(request("two", marker="two", delay=0.5))
        self.wait_for(lambda: self.observed("log", first) and self.observed("log", second))
        self.assertEqual(manager.get(first)["state"], "running")
        self.assertEqual(manager.get(second)["state"], "running")
        manager.cancel(first)
        self.finished(manager, first)
        self.finished(manager, second)
        self.assertEqual(manager.get(first)["state"], "cancelled")
        self.assertEqual(manager.get(second)["state"], "done")
        self.assertEqual(manager.get(second)["files"], ["two"])
        self.assertFalse(self.observed("done", first))

    def test_successful_exit_without_result_is_error_and_retry_can_complete(self):
        manager = self.manager(worker_command=[sys.executable, "-u", "-c", CHILD])
        task_id = manager.submit(request("silent-exit", "inspect", marker="silent", exit_without_result=True))
        self.finished(manager, task_id)
        self.assertEqual(manager.get(task_id)["state"], "error")
        self.assertEqual(len(self.observed("error", task_id)), 1)

    def test_progress_is_bounded_and_stale_after_terminal_event_is_ignored(self):
        def runner(task_id, req, cancelled, emit):
            for value in (0.7, 0.2, float("nan"), 10):
                emit({"kind": "progress", "value": value, "text": "Downloading"})
            emit({"kind": "done", "files": ["valid.mp4"], "text": "Finished"})
            emit({"kind": "progress", "value": 0.1, "text": "Late"})
            return 0
        manager = self.manager(runner=runner)
        task_id = manager.submit(request("progress"))
        self.finished(manager, task_id)
        self.assertEqual([event["value"] for event in self.observed("progress", task_id)], [0.7, 0.7, 0.7, 1.0])
        self.assertEqual(manager.get(task_id)["text"], "Finished")

    def test_download_limit_validation(self):
        manager = self.manager()
        for bad in (0, 5, True, 1.5, "2"):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                manager.set_download_limit(bad)


if __name__ == "__main__":
    main(verbosity=2)
