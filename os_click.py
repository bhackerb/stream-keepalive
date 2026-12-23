"""Trusted OS pointer click for autoplay steps that page scripts cannot perform.

Synthetic DOM clicks are not user gestures, and cross-origin embeds cannot be reached
from the companion. On Linux, sends one XTEST press/release; on Windows, sends one
Win32 SendInput click and restores the cursor position.
"""
import ctypes
import os
import sys
import time


def _click_win32(x, y):
    user32 = ctypes.windll.user32
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_uint32),
            ("dwFlags", ctypes.c_uint32),
            ("time", ctypes.c_uint32),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_uint32), ("union", _INPUT_UNION)]

    INPUT_MOUSE = 0
    MOUSEEVENTF_MOVE = 0x0001
    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_LEFTUP = 0x0004
    MOUSEEVENTF_VIRTUALDESK = 0x4000
    MOUSEEVENTF_ABSOLUTE = 0x8000

    vx = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
    vy = user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
    vw = max(1, user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
    vh = max(1, user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN

    saved = POINT()
    has_saved = bool(user32.GetCursorPos(ctypes.byref(saved)))

    def norm(px, py):
        nx = int(round((int(px) - vx) * 65535 / max(1, vw - 1)))
        ny = int(round((int(py) - vy) * 65535 / max(1, vh - 1)))
        return max(0, min(65535, nx)), max(0, min(65535, ny))

    def send(flags, px=0, py=0):
        inp = INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dx=px, dy=py, mouseData=0, dwFlags=flags, time=0, dwExtraInfo=0)))
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    nx, ny = norm(x, y)
    try:
        send(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)
        time.sleep(0.08)
        send(MOUSEEVENTF_LEFTDOWN | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)
        time.sleep(0.06)
        send(MOUSEEVENTF_LEFTUP | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)
    finally:
        if has_saved:
            sx, sy = norm(saved.x, saved.y)
            send(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, sx, sy)


def click_point(x, y):
    if sys.platform == "win32":
        _click_win32(x, y)
        return
    from Xlib import X, display
    from Xlib.ext import xtest
    d = display.Display(os.environ.get('DISPLAY') or ':0')
    try:
        xtest.fake_input(d, X.MotionNotify, x=int(x), y=int(y))
        d.sync()
        time.sleep(.3)
        xtest.fake_input(d, X.ButtonPress, 1)
        d.sync()
        time.sleep(.08)
        xtest.fake_input(d, X.ButtonRelease, 1)
        d.sync()
    finally:
        d.close()
