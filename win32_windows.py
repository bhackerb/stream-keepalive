"""Windows monitor probing and Firefox/Chrome window placement via Win32 ctypes."""
import asyncio
import ctypes
import sys
import uuid
from ctypes import wintypes

_SAVED_STYLES = {}

GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
WS_SYSMENU = 0x00080000
WS_BORDER = 0x00800000
WS_DLGFRAME = 0x00400000
WS_POPUP = 0x80000000
WS_VISIBLE = 0x10000000
WS_CLIPSIBLINGS = 0x04000000

BORDER_MASK = WS_CAPTION | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_SYSMENU | WS_BORDER | WS_DLGFRAME

SW_RESTORE = 9
HWND_TOP = 0
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
MONITORINFOF_PRIMARY = 1
DWMWA_EXTENDED_FRAME_BOUNDS = 9
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

_DPI_INITIALIZED = False
_WAKE_LOCK_ACTIVE = False


def set_wake_lock(active: bool) -> bool:
    """Prevent Windows display sleep/lock while streams are actively watching."""
    global _WAKE_LOCK_ACTIVE
    active = bool(active)
    if sys.platform != "win32" or active == _WAKE_LOCK_ACTIVE:
        return False
    flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED if active else ES_CONTINUOUS
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(wintypes.DWORD(flags))
        _WAKE_LOCK_ACTIVE = active
        return True
    except Exception:
        return False


def _ensure_dpi_aware():
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or sys.platform != "win32":
        return
    _DPI_INITIALIZED = True
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


def probe_monitors(use_work_area=False):
    """Return active Windows displays in physical pixel coordinates."""
    if sys.platform != "win32":
        raise ValueError("Win32 monitor probing is only available on Windows")
    _ensure_dpi_aware()
    user32 = ctypes.windll.user32
    outputs = []
    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
    )

    def callback(hmon, _hdc, _lprc, _data):
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            rect = info.rcWork if use_work_area else info.rcMonitor
            width = rect.right - rect.left
            height = rect.bottom - rect.top
            if width > 0 and height > 0:
                outputs.append({
                    "name": info.szDevice,
                    "connected": True,
                    "enabled": True,
                    "primary": bool(info.dwFlags & MONITORINFOF_PRIMARY),
                    "x": int(rect.left),
                    "y": int(rect.top),
                    "width": int(width),
                    "height": int(height),
                })
        return True

    if not user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(callback), 0):
        raise ValueError("Win32 EnumDisplayMonitors failed")
    if not outputs:
        raise ValueError("No active Windows displays detected")
    return outputs


def _enum_visible_windows():
    _ensure_dpi_aware()
    user32 = ctypes.windll.user32
    found = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                found.append((int(hwnd), buf.value))
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return found


def find_windows_by_markers(markers):
    """Return a dict mapping marker -> unique HWND, or None when ambiguous/missing."""
    windows = _enum_visible_windows()
    matched = {}
    for marker in markers:
        hits = [hwnd for hwnd, title in windows if marker in title]
        if len(hits) != 1:
            return None
        matched[marker] = hits[0]
    if len(set(matched.values())) != len(matched):
        return None
    return matched


def get_window_rect(hwnd):
    """Return visible (x, y, width, height) for a window."""
    _ensure_dpi_aware()
    rect = wintypes.RECT()
    try:
        dwmapi = ctypes.windll.dwmapi
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            wintypes.DWORD(DWMWA_EXTENDED_FRAME_BOUNDS),
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
            return (int(rect.left), int(rect.top), int(rect.right - rect.left), int(rect.bottom - rect.top))
    except Exception:
        pass
    ctypes.windll.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect))
    return (int(rect.left), int(rect.top), int(rect.right - rect.left), int(rect.bottom - rect.top))


def _get_window_long(hwnd, index):
    user32 = ctypes.windll.user32
    fn = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
    fn.restype = ctypes.c_longlong if fn is getattr(user32, "GetWindowLongPtrW", None) else ctypes.c_long
    return int(fn(wintypes.HWND(hwnd), index))


def _set_window_long(hwnd, index, value):
    user32 = ctypes.windll.user32
    fn = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
    if fn is getattr(user32, "SetWindowLongPtrW", None):
        fn.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_longlong]
    else:
        fn.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    return fn(wintypes.HWND(hwnd), index, value)


def move_window(hwnd, bounds, borderless=True):
    """Position and optionally strip chrome from a single Win32 window."""
    _ensure_dpi_aware()
    user32 = ctypes.windll.user32
    h = wintypes.HWND(hwnd)
    if user32.IsIconic(h) or user32.IsZoomed(h):
        user32.ShowWindow(h, SW_RESTORE)
    style = _get_window_long(hwnd, GWL_STYLE)
    if borderless:
        if hwnd not in _SAVED_STYLES:
            _SAVED_STYLES[hwnd] = style
        desired = (style & ~BORDER_MASK) | WS_POPUP | WS_VISIBLE | WS_CLIPSIBLINGS
        if desired != style:
            _set_window_long(hwnd, GWL_STYLE, desired)
    elif hwnd in _SAVED_STYLES:
        _set_window_long(hwnd, GWL_STYLE, _SAVED_STYLES.pop(hwnd))

    x, y, width, height = int(bounds["x"]), int(bounds["y"]), int(bounds["width"]), int(bounds["height"])
    flags = SWP_FRAMECHANGED | SWP_NOACTIVATE | SWP_NOZORDER
    user32.SetWindowPos(h, HWND_TOP, x, y, width, height, flags)
    # Second pass compensates for invisible DWM drop-shadow margins when bordered or CSD-decorated.
    actual = get_window_rect(hwnd)
    if not borderless:
        win_rect = wintypes.RECT()
        user32.GetWindowRect(h, ctypes.byref(win_rect))
        left_pad = actual[0] - int(win_rect.left)
        top_pad = actual[1] - int(win_rect.top)
        right_pad = int(win_rect.right) - (actual[0] + actual[2])
        bottom_pad = int(win_rect.bottom) - (actual[1] + actual[3])
        if any((left_pad, top_pad, right_pad, bottom_pad)):
            user32.SetWindowPos(
                h, HWND_TOP,
                x - left_pad, y - top_pad,
                width + left_pad + right_pad, height + top_pad + bottom_pad,
                flags,
            )


async def arrange_windows(streams, placements, borderless=True):
    """Tag, locate, place, and verify owned browser windows on Windows."""
    tagged = []
    try:
        plans = []
        failures = {}
        pending = []
        for placement in placements:
            page = streams[placement["stream_id"]].page
            sid = placement["stream_id"]
            try:
                title = await page.title()
                marker = "streamkeeper-" + uuid.uuid4().hex
                tagged.append((page, title))
                await page.evaluate("marker => document.title = marker", marker)
            except (ValueError, TimeoutError) as exc:
                if len(placements) == 1:
                    raise
                failures[sid] = str(exc) or type(exc).__name__
                if getattr(exc, "stream_id", None) == sid:
                    pending.append(sid)
                continue
            plans.append({**placement, "marker": marker})
        partial = {
            "success": False,
            "pending": bool(pending),
            "pending_stream_ids": pending,
            "failed_streams": failures,
            "confirmed_placements": [],
            "message": "Window identification failed: " + ", ".join(failures),
        }
        if failures and not plans:
            return partial

        markers = [p["marker"] for p in plans]
        matched = None
        for _ in range(40):
            matched = await asyncio.to_thread(find_windows_by_markers, markers)
            if matched is not None:
                break
            await asyncio.sleep(0.05)
        if matched is None:
            return {"success": False, "message": "Streams must occupy distinct identifiable windows"}

        for plan in plans:
            hwnd = matched[plan["marker"]]
            await asyncio.to_thread(move_window, hwnd, plan, borderless=borderless)
        await asyncio.sleep(0.15)

        measured = []
        matches = True
        for plan in plans:
            hwnd = matched[plan["marker"]]
            rx, ry, rw, rh = await asyncio.to_thread(get_window_rect, hwnd)
            measured.append({
                "marker": plan["marker"],
                "borderless": bool(borderless),
                "geometry": {"x": rx, "y": ry, "width": rw, "height": rh},
            })
            if any(abs(a - b) > 8 for a, b in zip((rx, ry, rw, rh), (plan["x"], plan["y"], plan["width"], plan["height"]))):
                matches = False

        if matches and failures:
            ready = {p["stream_id"] for p in plans}
            return {
                **partial,
                "confirmed_placements": [p for p in placements if p["stream_id"] in ready],
                "windows": measured,
            }
        return {
            "success": matches,
            "message": "Win32 placement verified" if matches else "Win32 constrained one or more windows; requested layout was not achieved",
            "windows": measured,
        }
    finally:
        for page, title in tagged:
            try:
                await page.evaluate("title => document.title = title", title)
            except Exception:
                pass
