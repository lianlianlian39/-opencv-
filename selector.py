"""Modal screen picker. All rectangles use absolute physical pixels, [L,R) × [T,B)."""
import ctypes
from ctypes import wintypes
import tkinter as tk


_USER32 = ctypes.WinDLL('user32', use_last_error=True)
_USER32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
_USER32.GetAncestor.restype = wintypes.HWND
_USER32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
_USER32.SetWindowPos.restype = wintypes.BOOL
MIN_SIZE = 8


def virtual_screen():
    """Return the bounding rectangle of all displays, including negative origins."""
    x, y, w, h = (_USER32.GetSystemMetrics(i) for i in (76, 77, 78, 79))
    return x, y, x + w, y + h


def _clip(rect, bounds):
    return (max(rect[0], bounds[0]), max(rect[1], bounds[1]),
            min(rect[2], bounds[2]), min(rect[3], bounds[3]))


def _large_enough(rect):
    return rect[2] - rect[0] >= MIN_SIZE and rect[3] - rect[1] >= MIN_SIZE


def _place(overlay, screen):
    # Tk interprets negative geometry offsets relative to the opposite edge.
    # Move the native wrapper by physical coordinates instead.
    x, y, right, bottom = screen
    w, h = right - x, bottom - y
    overlay.maxsize(w, h)
    overlay.geometry(f'{w}x{h}+0+0')
    overlay.attributes('-topmost', True, '-alpha', 0.0)
    overlay.deiconify()
    overlay.update_idletasks()
    hwnd = _USER32.GetAncestor(overlay.winfo_id(), 2)  # GA_ROOT
    if not hwnd or not _USER32.SetWindowPos(hwnd, -1, x, y, w, h, 0x0040):
        raise ctypes.WinError(ctypes.get_last_error())
    overlay.attributes('-alpha', 0.43)
    overlay.update_idletasks()
    overlay.focus_force()
    overlay.grab_set()


def select_rect(root, bounds=None):
    """Drag within bounds or the virtual desktop. Esc/right-click returns None.

    The caller sets DPI awareness before Tk starts and hides/restores its main
    window. No mouse messages are sent to the selected window during picking.
    """
    screen = virtual_screen()
    area = screen if bounds is None else _clip(bounds, screen)
    if not _large_enough(area):
        return None
    sx, sy, right, bottom = screen
    start = result = None
    overlay = tk.Toplevel(root)
    overlay.withdraw()
    overlay.overrideredirect(True)
    canvas = tk.Canvas(overlay, cursor='crosshair', bg='#051326',
                       highlightthickness=0, bd=0)
    canvas.pack(fill=tk.BOTH, expand=True)

    def box(rect, color, tag):
        l, t, r, b = rect
        canvas.create_rectangle(l - sx, t - sy, r - sx - 1, b - sy - 1,
                                width=3, outline=color, tags=tag)

    def hint(message):
        canvas.delete('hint')
        # The primary display starts at (0, 0), unlike the virtual desktop.
        x, y = _USER32.GetSystemMetrics(0) // 2, 24
        if bounds is not None:
            x = min(max((area[0] + area[2]) // 2, sx + 220), right - 220)
            y = max(sy + 8, area[1] - 40)
        canvas.create_text(x - sx, y - sy, anchor='n', fill='white', tags='hint',
                           text=message, font=('Microsoft YaHei UI', 12, 'bold'))

    def begin(event):
        nonlocal start
        x, y = event.x_root, event.y_root
        if area[0] <= x < area[2] and area[1] <= y < area[3]:
            start = x, y
            canvas.delete('hint')
        else:
            hint('请在蓝框内拖动  ·  右键或 Esc 取消')

    def drag(event):
        if start is None:
            return None
        x, y = start
        a, b = event.x_root, event.y_root
        # At the desktop edge the pointer cannot reach the exclusive endpoint.
        x2, y2 = max(x, a), max(y, b)
        rect = _clip((min(x, a), min(y, b),
                      right if x2 == right - 1 else x2,
                      bottom if y2 == bottom - 1 else y2), area)
        l, t, r, d = rect
        canvas.delete('drag')
        box(rect, '#ffed58', 'drag')
        tx = min(max(a + 15, sx + 8), right - 155)
        ty = min(max(b + 15, sy + 8), bottom - 32)
        canvas.create_text(tx - sx, ty - sy, anchor='nw', fill='#ffed58', tags='drag',
                           text=f'{r - l} × {d - t}', font=('Segoe UI', 12, 'bold'))
        return rect

    def finish(event):
        nonlocal start, result
        rect = drag(event)
        start = None
        if rect is None:
            return
        if not _large_enough(rect):
            canvas.delete('drag')
            hint(f'至少 {MIN_SIZE} × {MIN_SIZE} 像素，请重新拖动  ·  右键或 Esc 取消')
            return
        result = rect
        overlay.destroy()

    try:
        if bounds is not None:
            box(area, '#33dfff', 'bounds')
        hint(('蓝框内拖动' if bounds is not None else '拖动框选屏幕区域')
             + '  ·  松开确认  ·  右键或 Esc 取消')
        canvas.bind('<ButtonPress-1>', begin)
        canvas.bind('<B1-Motion>', drag)
        canvas.bind('<ButtonRelease-1>', finish)
        overlay.bind('<Escape>', lambda _: overlay.destroy())
        overlay.bind('<Button-3>', lambda _: overlay.destroy())
        _place(overlay, screen)
        root.wait_window(overlay)
    finally:
        # Destruction also releases Tk's local grab, including on cancellation.
        if overlay.winfo_exists():
            overlay.destroy()
    return result
