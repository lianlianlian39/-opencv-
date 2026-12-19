"""Pick a region on a single in-memory Android screenshot, not on the desktop."""
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import cv2
import numpy as np


def _fit(width, height, cw, ch):
    """Return the exact origin and dimensions of the scaled preview."""
    ratio = min(cw / width, ch / height)
    w, h = max(1, round(width * ratio)), max(1, round(height * ratio))
    return (cw - w) // 2, (ch - h) // 2, w, h


def _point(x, y, view, width, height):
    """Clamp a drag endpoint to the captured image, not the letterbox."""
    left, top, w, h = view
    x = min(max(0, x - left), w - 1)
    y = min(max(0, y - top), h - 1)
    return (width if x == w - 1 else round(x * width / w),
            height if y == h - 1 else round(y * height / h))


def pick_phone_region(root, frame, title, initial=None, *, folder=None, on_saved=None):
    """Return normalized, half-open (left, top, right, bottom) or None on cancel."""
    if (not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] != 3
            or frame.dtype != np.uint8 or min(frame.shape[:2]) < 8):
        raise ValueError('手机截图无效，无法框选。')
    height, width = frame.shape[:2]
    dims = (width, height, width, height)
    rect = anchor = result = view = photo = None
    if initial is not None:
        l, t, r, b = initial
        if 0 <= l < r <= 1 and 0 <= t < b <= 1:
            rect = tuple(round(p * d) for p, d in zip(initial, dims))

    win = tk.Toplevel(root)
    win.withdraw()
    if root.winfo_viewable():
        win.transient(root)
    win.title(f'框选手机画面  ·  {title}')
    head = ttk.Frame(win, padding=(12, 8))
    head.pack(fill=tk.X)
    ttk.Label(head, text=f'{width} × {height}', style='Accent.TLabel').pack(side=tk.RIGHT)
    ttk.Label(head, text='拖动框选，可重新拖动  ·  右键或 Esc 取消', style='Muted.TLabel').pack(side=tk.LEFT)
    foot = ttk.Frame(win, padding=(12, 8, 12, 12))
    foot.pack(side=tk.BOTTOM, fill=tk.X)
    status = ttk.Label(foot, style='Accent.TLabel', anchor='w')
    status.pack(fill=tk.X, pady=(0, 6))
    canvas = tk.Canvas(win, bg='#203641', width=1, height=1, bd=0, highlightthickness=0,
                       cursor='crosshair')
    canvas.pack(fill=tk.BOTH, expand=True)

    def draw():
        canvas.delete('box')
        valid = False
        text = '请在截图中拖动鼠标，选中需要识别的范围。'
        if rect is not None and view:
            x, y, w, h = view
            l, t, r, b = rect
            valid = r - l >= 8 and b - t >= 8
            text = (f'左上角 ({l}, {t})    宽 {r-l} × 高 {b-t} 像素' if valid
                    else '选区太小，请至少选择 8 × 8 个原图像素。')
            bounds = (x + round(l*w/width), y + round(t*h/height),
                      x + round(r*w/width) - 1, y + round(b*h/height) - 1)
            for thickness, color in ((4, '#163040'), (2, '#ffed58' if valid else '#ff8171')):
                canvas.create_rectangle(*bounds, width=thickness, outline=color, tags='box')
        status.configure(text=text)
        for button in (apply_button, save_button):
            button.state(['!disabled' if valid and anchor is None else 'disabled'])

    def resize(event):
        nonlocal view, photo
        view = _fit(width, height, event.width, event.height)
        x, y, w, h = view
        if photo is None or (photo.width(), photo.height()) != (w, h):
            interp = cv2.INTER_AREA if w < width else cv2.INTER_LINEAR
            scaled = cv2.resize(frame, (w, h), interpolation=interp)
            data = b'P6\n%d %d\n255\n' % (w, h) + cv2.cvtColor(scaled, cv2.COLOR_BGR2RGB).tobytes()
            photo = tk.PhotoImage(master=canvas, data=data, format='PPM')
        canvas.delete('frame')
        canvas.create_image(x, y, anchor='nw', image=photo, tags='frame')
        draw()

    def begin(event):
        nonlocal anchor, rect
        if view:
            x, y, w, h = view
            if x <= event.x < x+w and y <= event.y < y+h:
                anchor = _point(event.x, event.y, view, width, height)
                rect = None
                draw()

    def drag(event, end=False):
        nonlocal rect, anchor
        if anchor is not None:
            u, v = _point(event.x, event.y, view, width, height)
            x, y = anchor
            rect = min(x, u), min(y, v), max(x, u), max(y, v)
            if end:
                anchor = None
            draw()

    def accept():
        nonlocal result
        if apply_button.instate(['!disabled']):
            result = tuple(p / d for p, d in zip(rect, dims))
            win.destroy()

    def save_crop():
        l, t, r, b = rect
        crop = frame[t:b, l:r]
        if cv2.meanStdDev(crop)[1].max() < 1:
            messagebox.showinfo('另存模板', '纯色区域无法定位，请框选有图案的部分。', parent=win)
            return
        path = filedialog.asksaveasfilename(parent=win, title='另存选区为安卓模板',
                                            initialdir=str(folder) if folder else '',
                                            defaultextension='.png', filetypes=[('PNG 图片', '*.png')])
        if not path:
            return
        try:
            if Path(path).suffix.lower() != '.png':
                raise ValueError('请使用 .png 文件名。')
            if folder and Path(path).resolve().parent != folder.resolve():
                raise ValueError('请保存在专用 templates_android 文件夹中，避免覆盖电脑模板。')
            ok, encoded = cv2.imencode('.png', crop)
            if not ok:
                raise ValueError('截图编码失败。')
            Path(path).write_bytes(encoded.tobytes())
            if on_saved:
                on_saved(path)
                status.configure(text='已添加安卓模板。可重画更大识别范围，或取消以保留原范围。')
            else:
                status.configure(text='模板已保存。请在主界面用「添加图片」导入；可重新框选识别范围。')
        except (OSError, ValueError, cv2.error) as exc:
            messagebox.showerror('另存模板失败', str(exc), parent=win)

    apply_button = ttk.Button(foot, text='应用选区', style='Go.TButton', command=accept)
    apply_button.pack(side=tk.RIGHT)
    ttk.Button(foot, text='取消', command=win.destroy).pack(side=tk.RIGHT, padx=8)
    save_button = ttk.Button(foot, text='另存选区为模板…', command=save_crop)
    save_button.pack(side=tk.LEFT)
    canvas.bind('<Configure>', resize)
    canvas.bind('<ButtonPress-1>', begin)
    canvas.bind('<B1-Motion>', drag)
    canvas.bind('<ButtonRelease-1>', lambda event: drag(event, True))
    win.bind('<Escape>', lambda _: win.destroy())
    win.bind('<Button-3>', lambda _: win.destroy())
    win.bind('<Return>', lambda _: accept())
    draw()
    try:
        win.update_idletasks()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        mw, mh = int(sw * .92), int(sh * .82)
        extra = head.winfo_reqheight() + foot.winfo_reqheight()
        _, _, w, h = _fit(width, height, mw, max(1, mh - extra))
        ww, wh = min(mw, max(w, win.winfo_reqwidth(), 570)), h + extra
        win.minsize(min(ww, 480), min(wh, extra + 150))
        win.geometry(f'{ww}x{wh}+{(sw-ww)//2}+{(sh-wh)//2}')
        win.deiconify()
        win.update_idletasks()
        win.grab_set()
        canvas.focus_set()
        root.wait_window(win)
    finally:
        if win.winfo_exists():
            win.destroy()
    return result
