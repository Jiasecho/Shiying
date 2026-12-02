from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from core import ROOT, NO_WINDOW, extract_url, brief_error, worker_main

if __name__ == "__main__" and "--worker" in sys.argv:
    # PyInstaller's windowed executable hides console streams. Reconnect only
    # the inherited pipes used by our own worker subprocess.
    if sys.stdin is None or sys.stdout is None:
        import ctypes
        import msvcrt
        get_handle = ctypes.windll.kernel32.GetStdHandle
        get_handle.argtypes = [ctypes.c_ulong]
        get_handle.restype = ctypes.c_void_p
        if sys.stdin is None:
            sys.stdin = os.fdopen(msvcrt.open_osfhandle(get_handle(-10), os.O_RDONLY), "r", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = os.fdopen(msvcrt.open_osfhandle(get_handle(-11), os.O_WRONLY), "w", encoding="utf-8")
        if sys.stderr is None:
            sys.stderr = open(os.devnull, "w")
    if sys.stdin:
        sys.stdin.reconfigure(encoding="utf-8")
    if sys.stdout:
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(worker_main())


import customtkinter as ctk
from workbench import Workbench as App, APP_VERSION


if __name__ == "__main__":
    ctk.set_appearance_mode("light")
    ctk.set_default_color_theme("blue")
    App().mainloop()
