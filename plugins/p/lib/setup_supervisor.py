"""Bounded native hook supervision without hook-time executable discovery."""

import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time


def job_for_process_tree():
    """Attach this supervisor before spawning so descendants die on handle close."""
    from ctypes import wintypes as w
    class Basic(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
            ("flags", w.DWORD), ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t),
            ("active", w.DWORD), ("affinity", ctypes.c_size_t),
            ("priority", w.DWORD), ("scheduling", w.DWORD),
        ]
    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6),
                    ("limits", ctypes.c_size_t * 4)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [w.LPVOID, w.LPCWSTR]
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    info = Extended()
    info.basic.flags = 0x2000
    if not job or not kernel.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        raise OSError("could not establish hook process bounds")
    if not kernel.AssignProcessToJobObject(job, w.HANDLE(-1)):
        raise OSError("could not bind hook process tree")
    # The OS closes this noninherited handle when the supervisor exits.


def supervise(args):
    deadline = time.monotonic() + 1.25
    if os.name == "nt":
        job_for_process_tree()
    proc = subprocess.Popen([sys.executable, "-I", "-S", "-B", sys.argv[0], *args],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    data = []
    def read():
        try:
            data.append(proc.stdout.read(4097))
        except OSError:
            pass
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        reader.join(max(0, deadline - time.monotonic()))
        if reader.is_alive() or not data or len(data[0]) > 4096:
            return 1
        if proc.wait(timeout=max(0, deadline - time.monotonic())) != 0:
            return 1
        if data[0] and not isinstance(json.loads(data[0].decode("utf-8")), dict):
            return 1
        if args[1] == "antigravity" and not data[0]:
            return 1
        sys.stdout.buffer.write(data[0])
        return 0
    finally:
        if proc.poll() is None:
            proc.kill()
