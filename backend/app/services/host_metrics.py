"""Windows host counters. CPU requires two actual observations."""

import ctypes
from ctypes import wintypes
import os
from threading import Lock

_previous = None
_lock = Lock()


class MemoryStatus(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
        (name, ctypes.c_ulonglong) for name in ("total", "available", "page_total", "page_available",
                                               "virtual_total", "virtual_available", "extended_available")]


def windows_metrics():
    global _previous
    result = dict.fromkeys(("cpu_percent", "memory_total_bytes", "memory_available_bytes", "memory_percent"))
    if os.name != "nt":
        return result
    memory = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
        result.update(memory_total_bytes=memory.total, memory_available_bytes=memory.available,
                      memory_percent=100 * (memory.total - memory.available) / memory.total if memory.total else None)
    values = [wintypes.FILETIME() for _ in range(3)]
    with _lock:
        if ctypes.windll.kernel32.GetSystemTimes(*(ctypes.byref(value) for value in values)):
            current = tuple(value.dwHighDateTime << 32 | value.dwLowDateTime for value in values)
            if _previous:
                idle, kernel, user = (now - then for now, then in zip(current, _previous))
                total = kernel + user
                if total > 0:
                    result["cpu_percent"] = round(100 * (total - idle) / total, 2)
            _previous = current
    return result
