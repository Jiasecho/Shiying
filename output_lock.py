"""Serialize writers to the same output across independent download processes."""
from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path
import tempfile
import time


class OutputLock:
    def __init__(self, output, *, directory=None, on_wait=None, timeout=None):
        path = os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(output))))
        self.key = hashlib.sha256(path.encode("utf-8")).hexdigest()
        self.directory = Path(directory) if directory is not None else Path(tempfile.gettempdir()) / "shiying-output-locks"
        self.path = self.directory / (self.key + ".lock")
        self.on_wait = on_wait
        self.timeout = timeout
        self._handle = None

    @staticmethod
    def _try_lock(handle):
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    @staticmethod
    def _unlock(handle):
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def acquire(self):
        if self._handle is not None:
            return self
        self.directory.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b"\0")
                handle.flush()
            started = time.monotonic()
            notified = False
            while True:
                try:
                    self._try_lock(handle)
                    self._handle = handle
                    return self
                except OSError as error:
                    if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                        raise
                if not notified and self.on_wait is not None:
                    self.on_wait()
                    notified = True
                if self.timeout is not None and time.monotonic() - started >= self.timeout:
                    raise TimeoutError("等待同一文件的下载任务结束超时。")
                time.sleep(0.1)
        except BaseException:
            handle.close()
            raise

    def release(self):
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                self._unlock(handle)
            finally:
                handle.close()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exception):
        self.release()
