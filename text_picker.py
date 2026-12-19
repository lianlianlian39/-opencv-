"""Edit a text trigger and an independent click location on a frozen BGR frame."""
import queue
import threading
import tkinter as tk
from tkinter import ttk

import cv2
import numpy as np


def _read(preview, crop, results):
    # Keep Tk objects out of the worker, including if the user cancels early.
    try:
        text, score = preview(crop)
        text = ' '.join(text.split())
        results.put(f'试读 {score:.1%}  ·  {text}' if text else '没读到文字，请调整 A 框。')
    except Exception as exc:
        results.put('试读失败：' + ' '.join(str(exc).split()))


def _initial(rule, key, count):
    try:
        data = tuple(map(float, rule[key]))
        if len(data) == count and all(0 <= value <= 1 for value in data):
            if count == 2 and max(data) < 1:
                return data
            if count == 4 and data[0] < data[2] and data[1] < data[3]:
                return data
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return None


def pick_text_rule(root, frame, title, initial=None, *, preview=None):
    """Return {text, region, point, contains} with normalized coordinates, or None.

    The region is half-open. Convert the point with round(value * dimension)
    and clamp it to the last pixel when the frame has changed size.
    """
    if (not isinstance(frame, np.ndarray) or frame.dtype != np.uint8 or frame.ndim != 3
            or frame.shape[2] != 3 or min(frame.shape[:2]) < 8):
        raise ValueError('截图无效，无法设置文字规则。')
    height, width = frame.shape[:2]
    initial = initial or {}
    region = _initial(initial, 'region', 4)
    point = _initial(initial, 'point', 2)
    view = photo = anchor = result = timer = None
    reading = dragging = False
    results = queue.SimpleQueue()

    win = tk.Toplevel(root)
    win.withdraw()
    if root.winfo_viewable():
        win.transient(root)
    win.title(f'文字识别规则  ·  {title}')
    target = tk.StringVar(win, value=initial.get('text', ''))
    contains = tk.BooleanVar(win, value=initial.get('contains') is True)
    feedback = tk.StringVar(win)
    head = ttk.Frame(win, padding=(12, 10, 12, 7))
    head.pack(fill=tk.X)
    row = ttk.Frame(head)
    row.pack(fill=tk.X)
    ttk.Label(row, text='目标文字', style='Accent.TLabel').pack(side=tk.LEFT)
    entry = ttk.Entry(row, textvariable=target, width=16)
    entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=9)
    for label, flag in (('完全匹配', False), ('包含', True)):
        ttk.Radiobutton(row, text=label, variable=contains, value=flag).pack(side=tk.LEFT, padx=4)
    tips = ttk.Frame(head)
    tips.pack(fill=tk.X, pady=(7, 0))
    ttk.Label(tips, text='A  拖框选一行固定文字', foreground='#006c68').pack(side=tk.LEFT)
    ttk.Label(tips, text='B  单击标记点击位置', foreground='#a44215').pack(side=tk.LEFT, padx=16)
    ttk.Label(tips, text=f'{width} × {height}', style='Muted.TLabel').pack(side=tk.RIGHT)

    foot = ttk.Frame(win, padding=(12, 6, 12, 10))
    foot.pack(side=tk.BOTTOM, fill=tk.X)
    detail = ttk.Label(foot, anchor='w', style='Muted.TLabel', width=1)
    detail.pack(fill=tk.X, pady=(0, 6))
    canvas = tk.Canvas(win, bd=0, highlightthickness=0, width=1, height=1,
                       bg='#203641', cursor='crosshair')
    canvas.pack(fill=tk.BOTH, expand=True)

    def pixels():
        if region is not None:
            return tuple(round(p * n) for p, n in zip(region, (width, height, width, height)))

    def valid_area():
        if not region or anchor is not None:
            return False
        l, t, r, b = pixels()
        return min(r-l, b-t) >= 8

    def refresh(*_):
        text = target.get().strip()
        valid = valid_area()
        if not text:
            action = '请输入目标文字'
        elif len(text) > 64 or len(text.splitlines()) != 1 or any(ord(c) < 32 for c in text):
            action = '限单行、最多 64 字'
        elif not valid:
            action = '请拖框选择 A' if region is None else 'A 框至少 8 × 8 像素'
        elif point is None:
            action = '请单击标记 B'
        else:
            action = ''
        apply_button.state(['disabled' if action or reading else '!disabled'])
        if preview is not None:
            read_button.state(['!disabled' if valid and not reading else 'disabled'])
        if reading:
            action = '试读中…'
        detail.configure(text='    ·    '.join([*coords(), action or '可重选，预览时不会点击']))

    def coords():
        if region is not None:
            l, t, r, b = pixels()
            yield f'A  ({l}, {t})  {r-l} × {b-t}'
        if point is not None:
            px, py = min(width-1, round(point[0]*width)), min(height-1, round(point[1]*height))
            yield f'B  ({px}, {py})'

    def draw():
        canvas.delete('mark')
        x, y, w, h = view
        if region is not None:
            a, b, u, v = region
            bounds = x+round(a*w), y+round(b*h), x+round(u*w)-1, y+round(v*h)-1
            for size, color in ((4, '#10282c'), (2, '#53ffdb')):
                canvas.create_rectangle(*bounds, outline=color, width=size, tags=('mark', 'box'))
        if point is not None:
            cx = x + min(w-1, round(point[0]*w))
            cy = y + min(h-1, round(point[1]*h))
            for size, color in ((4, '#301b13'), (2, '#ffab54')):
                canvas.create_oval(cx-8, cy-8, cx+8, cy+8, width=size,
                                   outline=color, tags=('mark', 'point'))
                for ends in ((cx-13, cy, cx+13, cy), (cx, cy-13, cx, cy+13)):
                    canvas.create_line(*ends, fill=color, width=size, tags=('mark', 'point'))
        refresh()

    def resize(event):
        nonlocal view, photo
        scale = min(event.width / width, event.height / height)
        w, h = max(1, round(width*scale)), max(1, round(height*scale))
        x, y = (event.width-w)//2, (event.height-h)//2
        view = x, y, w, h
        if photo is None or (photo.width(), photo.height()) != (w, h):
            method = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
            image = cv2.resize(frame, (w, h), interpolation=method)
            data = b'P6\n%d %d\n255\n' % (w, h) + cv2.cvtColor(image, cv2.COLOR_BGR2RGB).tobytes()
            photo = tk.PhotoImage(master=canvas, data=data, format='PPM')
        canvas.delete('frame')
        canvas.create_image(x, y, anchor='nw', image=photo, tags='frame')
        draw()

    def begin(event):
        nonlocal anchor, dragging
        if reading or not view:
            return
        x, y, w, h = view
        if x <= event.x < x+w and y <= event.y < y+h:
            anchor = event.x, event.y
            dragging = False

    def update(event, end=False):
        nonlocal anchor, dragging, region, point
        if anchor is None:
            return
        x, y, w, h = view
        a, b = anchor
        u, v = event.x, event.y
        dragging = dragging or max(abs(a-u), abs(b-v)) >= 3
        if dragging:
            # Clamp to image edges, never the canvas's empty letterbox bars.
            def edge(offset, length, size):
                if offset >= length-1:
                    return 1.0
                return round(max(0, offset)*size/length) / size
            region = (edge(min(a, u)-x, w, width), edge(min(b, v)-y, h, height),
                      edge(max(a, u)-x, w, width), edge(max(b, v)-y, h, height))
            feedback.set('')
        elif end and x <= u < x+w and y <= v < y+h:
            # Unlike the ROI's right/bottom edge, a point must be inside.
            px = width-1 if u == x+w-1 else min(width-1, round((u-x)*width/w))
            py = height-1 if v == y+h-1 else min(height-1, round((v-y)*height/h))
            point = px/width, py/height
        if end:
            anchor = None
        draw()

    def poll():
        nonlocal reading, timer
        try:
            feedback.set(results.get_nowait())
        except queue.Empty:
            timer = win.after(50, poll)
            return
        timer = None
        reading = False
        readout.xview_moveto(0)
        refresh()

    def try_read():
        nonlocal reading, timer
        if reading or not valid_area():
            return
        l, t, r, b = pixels()
        crop = frame[t:b, l:r].copy()
        reading = True
        feedback.set('正在读取原图选区…')
        refresh()
        threading.Thread(target=_read, args=(preview, crop, results), daemon=True).start()
        timer = win.after(50, poll)

    def apply():
        nonlocal result
        if apply_button.instate(['!disabled']):
            result = dict(text=target.get().strip(), region=region, point=point, contains=contains.get())
            win.destroy()

    apply_button = ttk.Button(foot, text='应用规则', style='Go.TButton', command=apply)
    apply_button.pack(side=tk.RIGHT)
    ttk.Button(foot, text='取消', command=win.destroy).pack(side=tk.RIGHT, padx=6)
    if preview is not None:
        read_button = ttk.Button(foot, text='试读选区', command=try_read)
        read_button.pack(side=tk.LEFT)
        readout = ttk.Entry(foot, textvariable=feedback, width=12, state='readonly')
        readout.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))
    canvas.bind('<Configure>', resize)
    canvas.bind('<ButtonPress-1>', begin)
    canvas.bind('<B1-Motion>', update)
    canvas.bind('<ButtonRelease-1>', lambda e: update(e, True))
    win.bind('<Escape>', lambda _: win.destroy())
    watch = target.trace_add('write', refresh)
    refresh()
    try:
        win.update_idletasks()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        extra = head.winfo_reqheight() + foot.winfo_reqheight()
        mw, mh = int(.94*sw), int(.85*sh)
        scale = min(mw / width, max(1, mh-extra) / height)
        ww = min(mw, max(600, win.winfo_reqwidth(), round(width*scale)))
        wh = extra + round(height*scale)
        win.minsize(min(ww, 460), min(wh, extra+120))
        win.geometry(f'{ww}x{wh}+{(sw-ww)//2}+{(sh-wh)//2}')
        win.deiconify()
        win.update_idletasks()
        win.grab_set()
        entry.focus_set()
        root.wait_window(win)
    finally:
        if timer is not None:
            root.after_cancel(timer)
        target.trace_remove('write', watch)
        if win.winfo_exists():
            win.destroy()
    return result
