"""Windows capture and half-open crop geometry in physical pixel coordinates."""
import ctypes as c
from ctypes import wintypes as w

import cv2
import numpy as np
import win32gui

from selector import virtual_screen

user = c.WinDLL('user32', use_last_error=True)
gdi = c.WinDLL('gdi32', use_last_error=True)


def declare(fn, result, *args):
    fn.argtypes = args
    fn.restype = result


declare(user.PrintWindow, w.BOOL, w.HWND, w.HDC, w.UINT)
declare(user.GetDC, w.HDC, w.HWND)
declare(user.ReleaseDC, c.c_int, w.HWND, w.HDC)
declare(gdi.CreateCompatibleDC, w.HDC, w.HDC)
declare(gdi.CreateDIBSection, w.HBITMAP, w.HDC, c.c_void_p, w.UINT, c.POINTER(c.c_void_p), w.HANDLE, w.DWORD)
declare(gdi.SelectObject, w.HGDIOBJ, w.HDC, w.HGDIOBJ)
declare(gdi.DeleteObject, w.BOOL, w.HGDIOBJ)
declare(gdi.DeleteDC, w.BOOL, w.HDC)
declare(gdi.BitBlt, w.BOOL, w.HDC, c.c_int, c.c_int, c.c_int, c.c_int, w.HDC, c.c_int, c.c_int, w.DWORD)
declare(gdi.GdiFlush, w.BOOL)


def enable_dpi_awareness():
    try:
        if user.SetProcessDpiAwarenessContext(c.c_void_p(-4)):  # per monitor V2
            return
    except AttributeError:
        pass
    try:
        c.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        user.SetProcessDPIAware()


def client_box(hwnd):
    x, y = win32gui.ClientToScreen(hwnd, (0, 0))
    width, height = win32gui.GetClientRect(hwnd)[2:]
    return x, y, x + width, y + height


def relative_region(rect, client):
    x, y, r, b = client
    return tuple((p - start) / length for p, start, length in zip(
        rect, (x, y, x, y), (r - x, b - y, r - x, b - y)))


def scan_region(client, mode, region):
    """Return a client-local crop, never silently fall back to the full window."""
    x, y, right, bottom = client
    width, height = right - x, bottom - y
    if mode == 'full':
        return (0, 0, width, height)
    if not region:
        return None
    if mode == 'screen':
        l, t, r, b = virtual_screen()
        a, d, u, v = region
        rect = max(x, l, a) - x, max(y, t, d) - y, min(right, r, u) - x, min(bottom, b, v) - y
    elif mode == 'relative':
        rect = tuple(round(p * dim) for p, dim in zip(region, (width, height, width, height)))
    else:
        return None
    a, d, u, v = rect
    if not (0 <= a < u <= width and 0 <= d < v <= height):
        return None
    return rect


def visible_point(hwnd, point):
    hit = win32gui.WindowFromPoint(point)
    return bool(hit and (hit == hwnd or win32gui.IsChild(hwnd, hit)))


def _grab(width, height, source, crop, hwnd=None):
    if width <= 0 or height <= 0 or width * height > 64 * 1024 * 1024:
        return None
    # Top-down 32-bit DIB, no second full-size GetBitmapBits copy.
    header = (w.DWORD * 10)(40, width, -height, 1 | (32 << 16))
    bits = c.c_void_p()
    screen = user.GetDC(None)
    mem = bmp = old = None
    try:
        if not screen:
            raise c.WinError(c.get_last_error())
        mem = gdi.CreateCompatibleDC(screen)
        bmp = gdi.CreateDIBSection(screen, header, 0, c.byref(bits), None, 0)
        if not mem or not bmp or not bits.value:
            raise c.WinError(c.get_last_error())
        old = gdi.SelectObject(mem, bmp)
        if not old:
            raise c.WinError(c.get_last_error())
        if hwnd is None:
            ok = gdi.BitBlt(mem, 0, 0, width, height, screen, *source, 0x00CC0020)
        else:
            ok = user.PrintWindow(hwnd, mem, 2) or user.PrintWindow(hwnd, mem, 0)
        if not ok:
            return None
        gdi.GdiFlush()
        raw = (c.c_ubyte * (width * height * 4)).from_address(bits.value)
        array = np.ctypeslib.as_array(raw).reshape(height, width, 4)
        x, y, r, b = crop
        if not (0 <= x < r <= width and 0 <= y < b <= height):
            return None
        return cv2.cvtColor(array[y:b, x:r], cv2.COLOR_BGRA2BGR)
    finally:
        if old:
            gdi.SelectObject(mem, old)
        if mem:
            gdi.DeleteDC(mem)
        if bmp:
            gdi.DeleteObject(bmp)
        if screen:
            user.ReleaseDC(None, screen)


def capture_screen(rect):
    x, y, r, b = rect
    return _grab(r-x, b-y, (x, y), (0, 0, r-x, b-y))


def capture_client(hwnd, crop=None):
    """Use the original PrintWindow path; only convert pixels inside the ROI."""
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    x, y = win32gui.ClientToScreen(hwnd, (0, 0))
    l, t, r, b = crop if crop is not None else win32gui.GetClientRect(hwnd)
    rect = (x-left+l, y-top+t, x-left+r, y-top+b)
    return _grab(right-left, bottom-top, None, rect, hwnd)

