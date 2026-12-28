"""Read-only focus monitor for the Windows probe. Does not capture desktop pixels."""

import ctypes as ct
import threading
import time
from ctypes import wintypes as w

u = ct.WinDLL("user32", use_last_error=True)
kernel = ct.WinDLL("kernel32", use_last_error=True)
kernel.OpenProcess.restype = w.HANDLE
u.GetForegroundWindow.restype = w.HWND
u.SetWinEventHook.restype = w.HANDLE
u.UnhookWinEvent.argtypes = [w.HANDLE]
WIN = ct.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
EVENT = ct.WINFUNCTYPE(
    None, w.HANDLE, w.DWORD, w.HWND, w.LONG, w.LONG, w.DWORD, w.DWORD
)


def is_ego(hwnd):
    pid = w.DWORD()
    u.GetWindowThreadProcessId(hwnd, ct.byref(pid))
    h = kernel.OpenProcess(0x1000, False, pid)
    if not h:
        return False
    try:
        buf = ct.create_unicode_buffer(1024)
        size = w.DWORD(len(buf))
        return bool(
            kernel.QueryFullProcessImageNameW(w.HANDLE(h), 0, buf, ct.byref(size))
        ) and buf.value.lower().endswith(r"\citro labs\ego lite\application\ego.exe")
    finally:
        kernel.CloseHandle(w.HANDLE(h))


def windows():
    result = {}

    @WIN
    def cb(h, unused):
        if u.IsWindowVisible(h) and is_ego(h):
            name = ct.create_unicode_buffer(80)
            u.GetClassNameW(h, name, len(name))
            if name.value.startswith("Chrome_WidgetWin_"):
                result[str(h)] = {
                    "minimized": bool(u.IsIconic(h)),
                    "active": h == u.GetForegroundWindow(),
                }
        return True

    u.EnumWindows(cb, 0)
    return result


class Watch:
    def __enter__(self):
        self.events = []
        self.ready = threading.Event()
        self.done = threading.Event()
        self.t = threading.Thread(target=self.watch, daemon=True)
        self.t.start()
        if not self.ready.wait(2) or not self.handle:
            self.done.set()
            raise RuntimeError("foreground monitor unavailable")
        return self

    def watch(self):
        @EVENT
        def cb(_, event, hwnd, obj, child, thread, ts):
            if hwnd and is_ego(hwnd):
                self.events.append(
                    {"at": time.time(), "hwnd": str(hwnd), "event": event}
                )

        self.handle = u.SetWinEventHook(3, 3, 0, cb, 0, 0, 0)
        self.ready.set()
        msg = w.MSG()
        try:
            while not self.done.wait(0.01):
                while u.PeekMessageW(ct.byref(msg), None, 0, 0, 1):
                    u.TranslateMessage(ct.byref(msg))
                    u.DispatchMessageW(ct.byref(msg))
        finally:
            u.UnhookWinEvent(self.handle)

    def __exit__(self, *args):
        self.done.set()
        self.t.join(2)
