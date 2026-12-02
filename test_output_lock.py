"""Real-process writer exclusion, crash recovery and independent-output overlap."""
import os
import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
from unittest import TestCase, main

from core import NO_WINDOW, ROOT
from output_lock import OutputLock


CHILD = """
from pathlib import Path
import sys
from output_lock import OutputLock
output, directory, action = sys.argv[1:]
with OutputLock(output, directory=directory, on_wait=lambda: print('waiting', flush=True), timeout=8):
    print('locked', flush=True)
    if action == 'hold':
        sys.stdin.readline()
    elif action == 'reuse':
        path = Path(output)
        if path.exists():
            print('reused', flush=True)
        else:
            path.write_text('complete-media', encoding='utf-8')
            print('created', flush=True)
"""


class OutputLockTests(TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=ROOT / ".tmp", prefix="output-lock-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.directory = self.root / "locks"
        self.output = self.root / "video.mp4"

    def child(self, output=None, action="hold"):
        process = subprocess.Popen([sys.executable, "-X", "utf8", "-u", "-c", CHILD, str(output or self.output),
                                    str(self.directory), action], cwd=ROOT, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   encoding="utf-8", creationflags=NO_WINDOW)
        observed = queue.Queue()
        def read():
            for line in process.stdout:
                observed.put(line.strip())
        threading.Thread(target=read, daemon=True).start()
        def cleanup():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()
            process.stderr.close()
        self.addCleanup(cleanup)
        return process, observed

    def test_same_output_waits_and_notifies_once_until_owner_releases(self):
        with OutputLock(self.output, directory=self.directory):
            process, observed = self.child(action="reuse")
            self.assertEqual(observed.get(timeout=5), "waiting")
            self.assertIsNone(process.poll())
            with self.assertRaises(queue.Empty):
                observed.get(timeout=0.25)
        self.assertEqual(observed.get(timeout=5), "locked")
        self.assertEqual(observed.get(timeout=5), "created")
        self.assertEqual(process.wait(timeout=5), 0, process.stderr.read())

    def test_distinct_outputs_can_be_locked_concurrently(self):
        with OutputLock(self.output, directory=self.directory):
            process, observed = self.child(self.root / "another.mp4", action="reuse")
            self.assertEqual(observed.get(timeout=5), "locked")
            self.assertEqual(observed.get(timeout=5), "created")
            self.assertEqual(process.wait(timeout=5), 0, process.stderr.read())

    def test_killed_owner_does_not_leave_stale_lock(self):
        process, observed = self.child()
        self.assertEqual(observed.get(timeout=5), "locked")
        process.kill()
        process.wait(timeout=5)
        with OutputLock(self.output, directory=self.directory, timeout=2):
            self.output.write_bytes(b"retry-after-crash")
        self.assertEqual(self.output.read_bytes(), b"retry-after-crash")

    def test_exception_releases_owner_and_waiting_process_reuses_completed_file(self):
        with self.assertRaisesRegex(ValueError, "synthetic failure"):
            with OutputLock(self.output, directory=self.directory):
                self.output.write_text("complete-media", encoding="utf-8")
                raise ValueError("synthetic failure")
        process, observed = self.child(action="reuse")
        self.assertEqual(observed.get(timeout=5), "locked")
        self.assertEqual(observed.get(timeout=5), "reused")
        self.assertEqual(process.wait(timeout=5), 0, process.stderr.read())
        self.assertEqual(self.output.read_text(encoding="utf-8"), "complete-media")

    def test_path_aliases_share_private_hashed_lock_name(self):
        alias = self.root / "subfolder" / ".." / "video.mp4"
        self.assertEqual(OutputLock(alias, directory=self.directory).key,
                         OutputLock(self.output, directory=self.directory).key)
        if os.name == "nt":
            self.assertEqual(OutputLock(str(self.output).upper(), directory=self.directory).key,
                             OutputLock(self.output, directory=self.directory).key)
        with OutputLock(self.output, directory=self.directory):
            self.assertEqual(len(list(self.directory.iterdir())), 1)
            filename = next(self.directory.iterdir()).name
            self.assertEqual(len(filename), 69)
            self.assertNotIn("video", filename)


MEDIA_CHILD = """
import json
from pathlib import Path
import sys
import time
import core
request = json.loads(sys.argv[1])
gate = Path(sys.argv[2])
hold = sys.argv[3] == 'hold'
def extract(ydl, req, *, download):
    return ydl.process_ie_result({'id': 'same-media', 'title': 'Same media through aliases',
        'url': req['url'], 'duration': 1.5, 'ext': 'mp4'}, download=download)
core.extract_media = extract
if hold:
    original = core.keep_track
    def keep_track(path, mode):
        result = original(path, mode)
        core.emit('test_ready')
        deadline = time.monotonic() + 15
        while not gate.exists():
            if time.monotonic() > deadline:
                raise TimeoutError('synthetic gate timed out')
            time.sleep(0.05)
        return result
    core.keep_track = keep_track
core.download(request)
"""


class ParallelMediaOutputTests(TestCase):
    @classmethod
    def setUpClass(cls):
        import test_media
        test_media.MediaTests.setUpClass()
        cls.fixtures = test_media.MediaTests

    @classmethod
    def tearDownClass(cls):
        cls.fixtures.tearDownClass()

    def launch_download(self, request, gate, hold):
        environment = dict(os.environ, NO_PROXY="127.0.0.1,localhost")
        process = subprocess.Popen([sys.executable, "-X", "utf8", "-u", "-c", MEDIA_CHILD,
                                    json.dumps(request), str(gate), "hold" if hold else "finish"],
                                   cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, encoding="utf-8", creationflags=NO_WINDOW, env=environment)
        events = queue.Queue()
        def read():
            for line in process.stdout:
                if line.startswith("{"):
                    events.put(json.loads(line))
        threading.Thread(target=read, daemon=True).start()
        def cleanup():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()
        self.addCleanup(cleanup)
        return process, events

    def until(self, events, predicate):
        deadline = time.monotonic() + 15
        observed = []
        while time.monotonic() < deadline:
            event = events.get(timeout=max(0.01, deadline - time.monotonic()))
            observed.append(event)
            if predicate(event):
                return event
        self.fail(str(observed))

    def test_parallel_aliases_wait_then_reuse_one_complete_media_file(self):
        output = self.fixtures.root / "parallel-alias-output"
        gate = self.fixtures.root / "release-alias-owner"
        request = {"url": self.fixtures.base + "/sample.mp4?alias=first", "mode": "full", "output": str(output)}
        first, first_events = self.launch_download(request, gate, True)
        self.until(first_events, lambda event: event["kind"] == "test_ready")
        second_request = {**request, "url": self.fixtures.base + "/sample.mp4?alias=second"}
        second, second_events = self.launch_download(second_request, gate, False)
        self.until(second_events, lambda event: event["kind"] == "status" and "等待" in event["text"])
        self.assertIsNone(first.poll())
        self.assertIsNone(second.poll())
        gate.write_text("release", encoding="utf-8")
        first_done = self.until(first_events, lambda event: event["kind"] == "done")
        second_done = self.until(second_events, lambda event: event["kind"] == "done")
        self.assertEqual(first.wait(timeout=5), 0, first.stderr.read())
        self.assertEqual(second.wait(timeout=5), 0, second.stderr.read())
        self.assertEqual(first_done["files"], second_done["files"])
        self.assertEqual(len(first_done["files"]), 1)
        self.assertEqual(Path(first_done["files"][0]).read_bytes(),
                         (self.fixtures.root / "sample.mp4").read_bytes())


if __name__ == "__main__":
    main(verbosity=2)
