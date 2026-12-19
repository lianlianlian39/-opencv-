import ctypes
from ctypes import wintypes
import json
import math
import os
import queue
import random
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk, filedialog, messagebox

import cv2
import win32api
import win32con
import win32gui
import win32process

from capture import (capture_client, capture_screen, client_box, enable_dpi_awareness,
                     relative_region, scan_region, visible_point)
from matching import Matcher, REFERENCE, dimensions, load_image, overlapping
from buttons import gold_mask
from learned import LearnedTemplates, edit_library, MODES, folder as learned_folder
from phone_runner import run_phones, preview_frame
from adb_bridge import Bridge
from vision_ui import Connections
from vision import Advisor, cap_label
from region_ai import RegionFinder, unchanged
from small_guard import (SmallGuard, risky, DEFAULT_SMALL_THRESHOLD, MIN_SMALL_THRESHOLD,
                         MAX_SMALL_THRESHOLD, parse_small_threshold, small_required)
import text_ocr
from text_picker import pick_text_rule
from text_rules import TextScanner, validated, MAX_RULES
from phone_ui import PhonePanel
from selector import select_rect

APP_DIR = (os.path.dirname(sys.executable) if getattr(sys, 'frozen', False)
           else os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(APP_DIR, 'window_image_clicker.json')
TEMPLATE_DIR = Path(APP_DIR) / 'templates'
PHONE_DIR = Path(APP_DIR) / 'templates_android'
PHONE_CONFIG = os.path.join(APP_DIR, 'android_image_clicker.json')


def template_item(item):
    path = item.get('path')
    if isinstance(path, str) and path:
        file = Path(APP_DIR) / path
        if file.is_file():
            return {'path': str(file)}
    return None


def portable_item(item):
    file = Path(item['path'])
    if file.is_relative_to(APP_DIR):
        return {'path': file.relative_to(APP_DIR).as_posix()}
    return {'path': str(file)}


USER32 = ctypes.WinDLL('user32', use_last_error=True)
USER32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
USER32.PostMessageW.restype = wintypes.BOOL
USER32.SendMessageTimeoutW.argtypes = [
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
    wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
]
USER32.SendMessageTimeoutW.restype = wintypes.LPARAM

SMTO_BLOCK = 0x0001
SMTO_ABORTIFHUNG = 0x0002
CWP_SKIPINVISIBLE = 0x0001
CWP_SKIPDISABLED = 0x0002
CWP_SKIPTRANSPARENT = 0x0004
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202


def _clamp(value, low, high):
    return max(low, min(high, value))


def _ease_in_out(value):
    return value * value * (3.0 - 2.0 * value)


def sample_offset(radius, humanize, rng):
    radius = max(0, int(radius))
    if not radius:
        return 0, 0
    if humanize:
        sigma = radius / 2.6
        return (
            _clamp(int(round(rng.gauss(0.0, sigma))), -radius, radius),
            _clamp(int(round(rng.gauss(0.0, sigma))), -radius, radius),
        )
    return rng.randint(-radius, radius), rng.randint(-radius, radius)


def sample_cooldown(base_seconds, humanize, rng):
    if not humanize:
        return max(0.1, base_seconds)
    cooldown = base_seconds * rng.uniform(0.82, 1.25)
    if rng.random() < 0.08:
        cooldown += base_seconds * rng.uniform(0.35, 1.0)
    return max(0.1, cooldown)


def sample_scan_interval(base_seconds, humanize, rng):
    if not humanize:
        return base_seconds
    return base_seconds * rng.uniform(0.85, 1.18)


def _descend_to_child(hwnd, x, y):
    try:
        child = win32gui.ChildWindowFromPointEx(
            hwnd, (int(x), int(y)),
            CWP_SKIPINVISIBLE | CWP_SKIPDISABLED | CWP_SKIPTRANSPARENT,
        )
    except Exception:
        return hwnd, int(x), int(y)
    if not child or child == hwnd:
        return hwnd, int(x), int(y)
    try:
        screen_x, screen_y = win32gui.ClientToScreen(hwnd, (int(x), int(y)))
        child_x, child_y = win32gui.ScreenToClient(child, (screen_x, screen_y))
    except Exception:
        return hwnd, int(x), int(y)
    return _descend_to_child(child, child_x, child_y)


def resolve_click_target(hwnd, x, y):
    """Translate bound-window client coordinates to the deepest child at that point.

    Games and emulators often have a top-level frame plus a render child window.
    Posting to the frame alone is ignored by many of them, so resolve the actual
    child under the click point inside the bound window tree and convert the
    coordinates to that child's client space. This deliberately ignores other
    applications' z-order, so a window covering the game cannot redirect clicks.
    """
    try:
        return _descend_to_child(hwnd, int(x), int(y))
    except Exception:
        return hwnd, int(x), int(y)


def _mouse_lparam(x, y):
    return win32api.MAKELONG(int(x) & 0xFFFF, int(y) & 0xFFFF)


def _post_mouse_message(hwnd, message, wparam, x, y):
    return bool(USER32.PostMessageW(hwnd, message, wparam, _mouse_lparam(x, y)))


def _send_mouse_button(hwnd, message, wparam, x, y):
    """Try a synchronous send first; fall back to a non-blocking post."""
    result = ctypes.c_size_t()
    ok = USER32.SendMessageTimeoutW(
        hwnd, message, wparam, _mouse_lparam(x, y),
        SMTO_BLOCK | SMTO_ABORTIFHUNG, 60, ctypes.byref(result),
    )
    if ok:
        return True, 'SendMessageTimeout'
    return _post_mouse_message(hwnd, message, wparam, x, y), 'PostMessage'


def click_background(hwnd, x, y, humanize=True, rng=None, guard=None, origin=None,
                     bounds=None, stop_event=None):
    """Move within one bound client, settle, then send one paired down/up."""
    rng = rng or random
    target, target_x, target_y = resolve_click_target(hwnd, x, y)
    _, _, width, height = win32gui.GetClientRect(target)
    if not (0 <= target_x < width and 0 <= target_y < height):
        return None

    def pause(seconds):
        if stop_event is not None:
            return stop_event.wait(seconds)
        time.sleep(seconds)
        return False

    delivered = True
    if humanize:
        # Keep a continuous virtual pointer per bound window. Map both path
        # ends into the current child, with movement clipped to its ROI.
        dx, dy = x-target_x, y-target_y
        l, t, r, b = bounds or win32gui.GetClientRect(hwnd)
        if not (l <= x < r and t <= y < b):
            return None
        ax, ay = origin or ((l+r)//2, (t+b)//2)
        ax = _clamp(ax-dx, max(0, l-dx), min(width, r-dx)-1)
        ay = _clamp(ay-dy, max(0, t-dy), min(height, b-dy)-1)
        distance = math.hypot(target_x-ax, target_y-ay)
        if distance > 2:
            duration = min(0.28, 0.05 + 0.008 * math.sqrt(distance))
            steps = max(4, round(duration / 0.014))
            previous = None
            for step in range(steps):
                if not win32gui.IsWindow(target) or (stop_event and stop_event.is_set()):
                    return None
                u = _ease_in_out(step / steps)
                point = round(ax+(target_x-ax)*u), round(ay+(target_y-ay)*u)
                if point != previous:
                    delivered = _post_mouse_message(target, WM_MOUSEMOVE, 0, *point) and delivered
                previous = point
                if pause(duration / steps):
                    return None
    delivered = _post_mouse_message(target, WM_MOUSEMOVE, 0, target_x, target_y) and delivered
    if humanize and pause(0.045):
        return None
    if guard and (not guard() or resolve_click_target(hwnd, x, y) != (target, target_x, target_y)):
        return None
    if stop_event and stop_event.is_set():
        return None
    hold_ms = rng.randint(45, 105) if humanize else rng.randint(20, 45)
    down_ok, method = _send_mouse_button(
        target, WM_LBUTTONDOWN, win32con.MK_LBUTTON, target_x, target_y,
    )
    try:
        time.sleep(hold_ms / 1000.0)
    finally:
        # Even a stop request must never leave a pressed button behind.
        up_ok, _ = _send_mouse_button(target, WM_LBUTTONUP, 0, target_x, target_y)
    return {
        'target': target, 'x': target_x, 'y': target_y, 'method': method,
        'hold_ms': hold_ms, 'delivered': bool(down_ok and up_ok and delivered),
    }


class ScanSession:
    """All Tk access stays on the GUI thread; the worker only owns this snapshot."""

    def __init__(self, config, stop, log):
        self.c = config
        self.stop = stop
        self.log = log
        self.rng = random.Random()
        self.cooldown = {}
        self.recent = {}
        self.last_click = {}
        self.pointer = {}
        self.last_size = {}
        self.latched = {}
        self.held_ai = {}
        self.safety = SmallGuard()
        self.small_threshold = parse_small_threshold(config.get('small_threshold', DEFAULT_SMALL_THRESHOLD))
        self.warned = {}
        self.matchers = {}
        self.images = {}
        self.match_slots = None
        self.is_text = config.get('kind','image') == 'text'
        self.text_scanners = {}

    def warn(self, key, text):
        now = time.monotonic()
        if now >= self.warned.get(key, 0):
            self.warned[key] = now + 10
            self.log(text)

    def load_templates(self):
        if self.is_text:
            TextScanner(self.c)  # Validate before opening any target.
            text_ocr.engine()
            return True
        for item in self.c['templates']:
            if self.stop.is_set():
                return False
            path = item['path']
            try:
                self.images[path] = load_image(path)
            except Exception as exc:
                self.log(f'跳过 {os.path.basename(path)}：{exc}')
        if not self.images:
            self.log('没有可用的图片模板。')
        elif self.c.get('library') is not None:
            self.c['library'].bind(self.images)
        return bool(self.images)

    def run(self):
        if not self.load_templates():
            return
        c = self.c
        alive = dict(c['windows'])
        for hwnd in (() if self.is_text else alive):
            self.matchers[hwnd] = Matcher(self.images, c['reference'], c['adaptive'], c['economy'],
                                          c.get('precise', True), correct=c.get('correct',False),
                                          advisor=c.get('advisor'),target=hwnd)
        while alive and not self.stop.is_set():
            started = time.monotonic()
            for hwnd, title in list(alive.items()):
                if self.stop.is_set():
                    return
                try:
                    if not self.valid(hwnd):
                        self.log(f'[{title}] 窗口已关闭或身份改变，停止对它的操作。')
                        del alive[hwnd]
                        self.matchers.pop(hwnd, None)
                        self.text_scanners.pop(hwnd, None)
                        continue
                    self.scan(hwnd, title)
                except Exception as exc:
                    self.warn((hwnd, 'error'), f'[{title}] 处理失败：{exc}')
            elapsed = time.monotonic() - started
            period = sample_scan_interval(c['scan_interval'], c['humanize'], self.rng)
            # Leave CPU headroom even if a large set of templates costs more
            # than the requested interval. Waiting is interruptible.
            self.stop.wait(max(0.05, period - elapsed, elapsed * 0.55 if c['economy'] else 0))

    def valid(self, hwnd):
        return (win32gui.IsWindow(hwnd)
                and self.c['identities'][hwnd][1] != os.getpid()
                and win32process.GetWindowThreadProcessId(hwnd) == self.c['identities'][hwnd]
                and '明日之后' in win32gui.GetWindowText(hwnd))

    def due_paths(self, hwnd, now):
        if self.is_text:
            return self.c['rules']
        return [key for key in self.images if self.c['once'] or now >= self.cooldown.get((hwnd, key), 0)]

    def scan(self, hwnd, title):
        c = self.c
        now = time.monotonic()
        paths = self.due_paths(hwnd, now)
        if not paths:
            return
        if win32gui.IsIconic(hwnd) or not win32gui.IsWindowVisible(hwnd):
            self.warn((hwnd, 'min'), f'[{title}] 已最小化或隐藏，等待还原。')
            return
        client = client_box(hwnd)
        sx, sy, right, bottom = client
        size = right - sx, bottom - sy
        rect = ((0, 0, *size) if self.is_text else scan_region(client, c['mode'], c['region']))
        if not rect or min(size) < 1:
            self.warn((hwnd, 'area'), f'[{title}] 与选区没有交集，暂不扫描。')
            return
        x0, y0, x1, y1 = rect
        screen = not self.is_text and c['mode'] == 'screen'
        # After a resize, Windows can report the new rectangle before the
        # first frame in that resolution has reached the compositor.
        if self.last_size.get(hwnd) != size:
            if not screen:
                # On some surfaces even a delayed first PrintWindow after
                # a resize contains stale borders. Discard that one capture.
                capture_client(hwnd, (x0, y0, x0+1, y0+1))
            if self.stop.wait(0.045) or client_box(hwnd) != client:
                return
            self.last_size[hwnd] = size
            if not self.is_text and c.get('adaptive',False) and c.get('reference'):
                rw,rh=c['reference']
                self.log(f'[{title}] 客户区 {size[0]}×{size[1]}，参考 {rw}×{rh}，'
                         f'横纵比例 {size[0]/rw:.3f} × {size[1]/rh:.3f}。')
        if screen:
            frame = capture_screen((sx+x0, sy+y0, sx+x1, sy+y1))
        else:
            frame = capture_client(hwnd, rect)
        if frame is None or not frame.size or client_box(hwnd) != client:
            self.warn((hwnd, 'frame'), f'[{title}] 截图失败或窗口正在变化，跳过本帧。')
            return
        if cv2.norm(frame, cv2.NORM_INF) < 2:
            self.warn((hwnd, 'black'), f'[{title}] 截图为黑屏，请保持游戏可见并试用「框选屏幕」。')
            return

        def send(px, py, box, verify, points, *, check_only=False):
            def still_valid():
                if (self.stop.is_set() or not self.valid(hwnd) or win32gui.IsIconic(hwnd)
                        or not win32gui.IsWindowVisible(hwnd) or client_box(hwnd) != client):
                    return False
                return not screen or all(visible_point(hwnd, (sx+a, sy+b))
                                         for a, b in points)

            def guard():
                # Confirm the actual pixels just before button-down, after
                # delays and mouse-move messages. Do not click stale dialogs.
                if not still_valid():
                    return False
                a, b, u, v = box
                if screen:
                    crop = capture_screen((sx+a, sy+b, sx+a+u, sy+b+v))
                else:
                    crop = capture_client(hwnd, (a, b, a+u, b+v))
                return verify(crop) and still_valid()

            if not still_valid():
                return None
            if check_only:
                return guard()
            old_size, origin = self.pointer.get(hwnd, (None, None))
            result = click_background(hwnd, px, py, humanize=c['humanize'], rng=self.rng,
                                      guard=guard, origin=origin if old_size == size else None,
                                      bounds=rect, stop_event=self.stop)
            if result:
                self.pointer[hwnd] = size, (px, py)
                result['message'] = (f'后台点击 ({px},{py}) → {result["target"]:#x}'
                                     f' ({result["x"]},{result["y"]})，按住 {result["hold_ms"]} 毫秒，{result["method"]}。')
            return result

        self.process(hwnd, title, frame, size, rect, paths, now, send=send,
                     recheck=lambda *args:send(*args,check_only=True))

    def process(self, hwnd, title, frame, size, rect, paths, now, send, recheck=None):
        """Shared match/confirm/cooldown logic. 'hwnd' is a serial for Android."""
        c = self.c
        if self.is_text:
            if hwnd not in self.text_scanners:
                self.text_scanners[hwnd] = TextScanner(c)
            return self.text_scanners[hwnd].scan(self, hwnd, title, frame, size, send)
        x0, y0, x1, y1 = rect
        start = time.monotonic()
        matcher = self.matchers[hwnd]
        finder = c.get('finder')
        if matcher.advisor:
            matcher.advisor.names[hwnd]=title
        if self.match_slots is not None:
            while not self.match_slots.acquire(timeout=.1):
                if self.stop.is_set():
                    return
        try:
            bank=c.get('library')
            hits = matcher.search(frame, size, paths, c['threshold'], self.stop.is_set,library=bank)
        finally:
            if self.match_slots is not None:
                self.match_slots.release()
        if self.stop.is_set():
            return
        direct=None
        if finder:
            # Never treat ordinary template misses as the disappearance of
            # an AI-only target. Check its original pixels until it goes away.
            held=set()
            for entry,(at,patch) in list(self.held_ai.items()):
                if entry[0]!=hwnd:
                    continue
                if entry not in self.latched:
                    self.held_ai.pop(entry,None)
                    continue
                a,b,w,h=at
                if unchanged(patch,frame[b:b+h,a:a+w]):
                    held.add(entry[1])
            ready=[k for k in paths if (hwnd,k) not in self.latched and
                   now>=self.cooldown.get((hwnd,k),0)]
            if c.get('mode') in ('relative','screen') and c.get('region'):
                direct=finder.scan(hwnd,title,frame,size,rect,self.images,ready,bool(hits))
            if direct:
                a,b,w,h=direct.box
                oh,ow=self.images[direct.key].shape[:2]
                hits[direct.key]=(a+w//2,b+h//2,direct.visual,(w/ow,h/oh))
        if matcher.advisor and hits and not matcher.hinted:
            matcher.advisor.notice(hwnd,'本地命中，本轮无需 AI。')
        if c['preview'] and not hits:
            self.warn((hwnd, 'preview'), f'[{title}] 只识别：{x1-x0} × {y1-y0} 范围内本轮未命中，'
                      f'匹配耗时 {(time.monotonic()-start)*1000:.0f} 毫秒。')
        # With one-shot enabled, require two complete scans without the
        # target before treating it as a new appearance at the same spot.
        if c['once']:
            for entry, (dim, area, misses) in list(self.latched.items()):
                if entry[0] != hwnd:
                    continue
                present=entry[1] in hits or (finder and entry[1] in held)
                if dim != size or (not present and misses >= 1):
                    del self.latched[entry]
                    self.held_ai.pop(entry,None)
                else:
                    self.latched[entry] = (dim, area, 0 if present else misses + 1)
        self.safety.begin(hwnd,hits)
        pending = sorted(hits, key=lambda p: self.last_click.get((hwnd, p), 0))
        for path in pending:
            x, y, score, scale = hits[path]
            tx, ty = x0+x, y0+y
            w, h = dimensions(self.images[path], scale)
            label = tx-w//2, ty-h//2, w, h
            card=matcher.library_hits.get(path)
            panel = None if direct or (card and card.entry.kind!='panel') else matcher.button(path, hits[path])
            if panel:
                l, t, r, b = panel
                box = x0+l, y0+t, r-l, b-t
            else:
                box = label
            cx, cy = box[0]+box[2]//2, box[1]+box[3]//2
            if isinstance(scale, tuple):
                ratio = f'{scale[0]:.2f} × {scale[1]:.2f}'
            else:
                ratio = f'{scale:.3g}'
            info = (f'[{title}] 匹配 {os.path.basename(path)}，相似度 {score:.3f}，'
                    f'{w}×{h} 像素，缩放 {ratio} 倍，图心 ({tx},{ty})')
            if direct:
                info=(f'[AI #{direct.number}][自主找图][{title}] {os.path.basename(path)}，'
                      f'置信度 {direct.confidence:.1%}，新帧通过，目标框中心映射至 ({cx},{cy})')
            elif card:
                origin='同尺寸优先命中' if card.exact else ('本地跨尺寸缩放 %d×%d → %d×%d 命中'%(*card.entry.size,*size))
                info += f' · [AI 学习库] {origin}，无需调用 AI'
            elif path in matcher.hinted:
                info += f' · AI 尺寸已通过本地匹配 [AI #{matcher.sources[path]}]'
            else:
                info += ' · 本地识别'
            if panel:
                info += f' → 按钮中心 ({cx},{cy})'
            small=bool(risky(size,c.get('reference'),w,h))
            guarded=bool(card or small)
            if guarded:
                if c['once'] and not c['preview'] and (hwnd,path) in self.latched:
                    continue
                variant=(card.color,) if card else (None if direct else matcher._variant(path,w,h))
                problem=self.safety.check(hwnd,path,frame,size,rect,(x,y),(w,h),(cx,cy),score,
                    c['threshold'],variant[0] if variant else None,panel,direct,c.get('scan_interval',1.),
                    matcher.buttons or (),large=bool(card and not small),
                    small_threshold=self.small_threshold if small else DEFAULT_SMALL_THRESHOLD)
                if problem:
                    self.warn((hwnd,path,'guard',problem.split('（')[0]),'[防误点] '+info+'；'+problem)
                    continue
                info+=(' · 样本双帧通过' if card else ' · 小目标双帧通过')

            # Admission to the persistent library has its own quality floor.
            scaled=(path in matcher.hinted and score>=.91 and
                    time.monotonic()-matcher.hint_at.get(path,-1e9)<45)
            training=(not card and (direct is not None or scaled)
                      and bank is not None and bank.wants(path,size))
            proof=None
            def verify(crop):
                nonlocal proof
                proof=None
                a,b,u,v=box
                if crop is None or crop.shape[:2]!=(v,u):
                    return False
                if panel and cv2.countNonZero(gold_mask(crop)) < u*v*(.95 if min(w,h)<6 or w*h<64 else .78):
                    return False
                # Only the stable icon/label, never the surrounding button, timer or ROI.
                i,j=label[0]-a,label[1]-b
                fresh=crop[j:j+h,i:i+w]
                if direct:
                    ok=direct.valid(fresh)
                else:
                    if guarded and not unchanged(frame[y-h//2:y-h//2+h,x-w//2:x-w//2+w],fresh):
                        return False
                    ok=card.confirm(fresh,c['threshold']) if card else matcher.confirm(fresh,path,scale,c['threshold'])
                if ok and training:
                    proof=fresh.copy()
                return ok

            def remember():
                if training and proof is not None:
                    initial=frame[y-h//2:y-h//2+h,x-w//2:x-w//2+w]
                    kind='find' if direct else ('panel' if panel else 'scale')
                    try:
                        if bank.learn(path,self.images[path],size,kind,frame,(x,y),initial,proof,
                                      direct.confidence if direct else None):
                            self.safety.last.pop((hwnd,path),None)
                    except Exception as exc:
                        self.warn((hwnd,path,'library'),f'[AI 学习库] 无法保存，保留原模板：{exc}')

            if c['preview']:
                # A second capture without even a mouse-move message or an ADB tap.
                if training and recheck is not None and not self.stop.is_set():
                    if recheck(cx,cy,box,verify,((cx,cy),(tx,ty))) and not self.stop.is_set():
                        remember()
                    else:
                        self.log('[AI 学习库] 预览复核失败，未保存。')
                self.log(info + '，只识别，不点击。')
                continue
            if any(dim == size and until > now and overlapping(box, other)
                   for dim, other, until in self.recent.get(hwnd, {}).values()):
                if direct:
                    self.log(info+'，与冷却区域重叠，不重复点击。')
                continue
            if c['once']:
                if now < self.cooldown.get((hwnd, path), 0):
                    continue
                if any(win == hwnd and overlapping(box, other)
                       for (win, _), (_, other, _) in self.latched.items()):
                    if direct:
                        self.log(info+'，与单次锁定区域重叠，跳过。')
                    continue
            radius = min(c['offset'], w//4, h//4) if c['humanize'] else c['offset']
            if c.get('correct',False) and c.get('adaptive',False):
                # A ±6px random offset can move a cursor clear of a tiny caption.
                radius = min(radius, max(0, (min(w,h)-8)//9))
            if direct or guarded:
                radius=0
            dx, dy = sample_offset(radius, c['humanize'], self.rng)
            # Restrict jitter to the button interior and the selected ROI.
            bw, bh = box[2:]
            mx, my = (bw//4, bh//4) if panel else (0,0)
            px = _clamp(cx+dx, max(x0, box[0]+mx), min(x1-1, box[0]+bw-1-mx))
            py = _clamp(cy+dy, max(y0, box[1]+my), min(y1-1, box[1]+bh-1-my))
            delay = self.rng.randint(c['delay_min'], c['delay_max'])
            if self.stop.wait(delay / 1000):
                return

            result = send(px, py, box, verify, ((px, py), (cx, cy), (tx, ty)))
            if not result:
                if not self.stop.is_set():
                    self.warn((hwnd,path,'stale'), info + '，按下前画面或窗口变化，已跳过。')
                continue
            if result['delivered']:
                remember()
            if c['once'] and result['delivered']:
                self.latched[hwnd, path] = size, box, 0
                if direct:
                    self.held_ai[hwnd,path]=direct.box,direct.patch
            cooldown = sample_cooldown(c['click_interval'], c['humanize'], self.rng)
            self.safety.last.pop((hwnd,path),None)
            self.last_click[hwnd, path] = time.monotonic()
            until = self.last_click[hwnd, path] + cooldown
            self.cooldown[hwnd, path] = until
            self.recent.setdefault(hwnd, {})[path] = size, box, until
            self.log(info + f'，延迟 {delay} 毫秒；' + result['message'])
            if not result['delivered']:
                self.log(f'[{title}] 警告：目标窗口未确认收到鼠标消息。')
            # The first action may change the scene. Recapture rather than
            # sending other stale clicks from this snapshot.
            return



class App:
    def __init__(self, root):
        self.root = root
        root.title('识别点击器 · 自适应缩放与视觉校准')
        self.kind = tk.StringVar(value='image')
        self.rules = []
        self.text_threshold = tk.DoubleVar(value=.85)
        self.text_once = tk.BooleanVar(value=True)
        self.channel = tk.StringVar(value='pc')
        self.android = False
        self.profiles = {}
        self.completed = None
        self.log_queue = queue.Queue()
        self.stop_event = threading.Event()
        self.worker = None
        self.closing = False
        self.templates = []
        self.available_windows = []
        self.bound_windows = []
        self.saved_windows = {}
        self.interval = tk.IntVar(value=1000)
        self.threshold = tk.DoubleVar(value=0.88)
        self.threshold_text = tk.StringVar(value='0.88')
        self.small_threshold = tk.StringVar(value=f'{DEFAULT_SMALL_THRESHOLD:.2f}')
        self.small_note = tk.StringVar()
        self.click_interval = tk.IntVar(value=1000)
        self.click_interval_text = tk.StringVar(value='1000 毫秒')
        self.random_offset = tk.IntVar(value=2)
        self.delay_min = tk.IntVar(value=0)
        self.delay_max = tk.IntVar(value=0)
        self.humanize = tk.BooleanVar(value=True)
        self.once = tk.BooleanVar(value=False)
        self.adaptive = tk.BooleanVar(value=True)
        self.precise = tk.BooleanVar(value=True)
        self.app_dir=APP_DIR
        self.learning=tk.StringVar(value='auto')
        self.correct = tk.BooleanVar(value=True)
        self.connections = {False: Connections(), True: Connections()}
        self.economy = tk.BooleanVar(value=True)
        self.base_w = tk.StringVar(value=str(REFERENCE[0]))
        self.base_h = tk.StringVar(value=str(REFERENCE[1]))
        self.mode, self.region = 'full', None
        self.region_text = tk.StringVar()
        self.status = tk.StringVar(value='已停止')
        self.summary = tk.StringVar()
        self._build()
        self._load_profile()
        self.refresh_windows()
        self.redraw_kind()
        self._describe_region()
        self._log('建议先用「只识别，不点击」检查范围与坐标。主窗口内按 Esc 可停止。')
        root.after(120, self._drain_logs)
        root.bind('<Escape>', lambda _: self.stop() if self.worker else None)
        root.protocol('WM_DELETE_WINDOW', self.close)

    def _build(self):
        root = self.root
        style = ttk.Style(root)
        if 'clam' in style.theme_names():
            style.theme_use('clam')
        font = ('Microsoft YaHei UI', 9)
        bg, ink, accent, muted = '#f1f5f8', '#1d3544', '#006c68', '#536978'
        root.configure(bg=bg)
        style.configure('.', background=bg, foreground=ink, font=font)
        style.configure('TLabel', background=bg, foreground=ink, font=font)
        style.configure('TFrame', background=bg)
        style.configure('Title.TLabel', font=(font[0], 14, 'bold'))
        style.configure('Muted.TLabel', foreground=muted)
        style.configure('Accent.TLabel', foreground=accent, font=(font[0], 9, 'bold'))
        style.configure('TLabelframe', bordercolor='#cedae2', relief='solid')
        style.configure('TLabelframe.Label', foreground=accent, font=(font[0], 10, 'bold'))
        style.configure('TButton', background='#ffffff', bordercolor='#bdcdd6',
                        padding=(8, 4), relief='flat', width=-4)
        style.map('TButton', background=[('active', '#d9f0ee')])
        style.configure('Go.TButton', background=accent, foreground='white', bordercolor=accent)
        style.map('Go.TButton', background=[('disabled', '#91a8ac'), ('active', '#005653')],
                  foreground=[('disabled', '#f4f8f9')])
        style.configure('TRadiobutton', background=bg, font=(font[0], 10, 'bold'))
        style.map('TRadiobutton', foreground=[('selected', accent)], background=[('active', '#e0eeef')])
        style.configure('TCheckbutton', background=bg)
        style.map('TCheckbutton', background=[('active', '#e0eeef')])
        style.configure('Horizontal.TScale', troughcolor='#d5e2e7', background=accent)

        def row(parent, gap=5):
            f = ttk.Frame(parent)
            f.pack(fill=tk.X, pady=(gap, 0))
            return f

        def button(parent, text, command, primary=False):
            b = ttk.Button(parent, text=text, command=command,
                           style='Go.TButton' if primary else 'TButton')
            b.pack(side=tk.LEFT, padx=(0, 6))
            return b

        def listing(parent, lines):
            holder = ttk.Frame(parent)
            holder.pack(fill=tk.BOTH, expand=True, pady=(4, 0))
            lst = tk.Listbox(holder, selectmode=tk.EXTENDED, exportselection=False,
                             width=28, height=lines, font=font, bd=0, activestyle='none',
                             highlightthickness=1, highlightbackground='#d4dfe7',
                             bg='white', fg=ink, selectbackground='#d0ece8', selectforeground=ink)
            bar = ttk.Scrollbar(holder, command=lst.yview)
            lst.configure(yscrollcommand=bar.set)
            bar.pack(side=tk.RIGHT, fill=tk.Y)
            lst.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            return lst

        def group(parent, caption, expand=False):
            box = ttk.LabelFrame(parent, text=caption, padding=(10, 4, 10, 8))
            box.pack(fill=tk.BOTH if expand else tk.X, expand=expand, pady=(0, 7))
            return box

        top = ttk.Frame(root, padding=(16, 10, 16, 5))
        top.pack(fill=tk.X)
        ttk.Label(top, text='识别点击器', style='Title.TLabel').pack(side=tk.LEFT)
        self.switches = []
        for label, value in [('电脑窗口', 'pc'), ('安卓多机', 'android')]:
            radio = ttk.Radiobutton(top, text=label, variable=self.channel, value=value, command=self.switch)
            radio.pack(side=tk.LEFT, padx=(16, 0))
            self.switches.append(radio)
        ttk.Separator(top, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=(17, 4), pady=4)
        for label, value in [('图片匹配', 'image'), ('文字定点', 'text')]:
            radio = ttk.Radiobutton(top, text=label, variable=self.kind, value=value, command=self.redraw_kind)
            radio.pack(side=tk.LEFT, padx=(12, 0))
            self.switches.append(radio)
        ttk.Label(top, textvariable=self.summary, style='Muted.TLabel').pack(side=tk.LEFT, padx=15)
        ttk.Label(top, textvariable=self.status, style='Accent.TLabel').pack(side=tk.RIGHT)
        foot = ttk.Frame(root, padding=(16, 0, 16, 12))
        foot.pack(side=tk.BOTTOM, fill=tk.X)
        controls = row(foot, 1)
        self.start_button = button(controls, '开始点击', self.start, True)
        self.test_button = button(controls, '只识别，不点击', lambda: self.start(True))
        self.stop_button = button(controls, '停止', self.stop)
        self.stop_button.state(['disabled'])
        self.save_button = button(controls, '保存本模式', self.save_config)
        self.vision_button = button(controls, 'AI 接入 · 关', self.vision_settings)
        self.ai_history=[]
        self.ai_window=None
        self.ai_line=tk.StringVar(value='AI 日志')
        self.trace_button=button(controls,'AI 日志',self.show_trace)
        self.trace_button.configure(textvariable=self.ai_line)
        self.footer_text = tk.StringVar(value='后台消息点击，不移动系统鼠标')
        ttk.Label(controls, textvariable=self.footer_text, style='Muted.TLabel').pack(side=tk.RIGHT)
        self.log = tk.Text(foot, height=4, font=font, wrap='word', state=tk.DISABLED,
                           bg='#203641', fg='#dfefee', bd=0, padx=8, pady=4)
        self.log.pack(fill=tk.X, pady=(8, 0))

        self.body = ttk.Frame(root, padding=(16, 0, 16, 0))
        self.body.pack(fill=tk.BOTH, expand=True)
        left = ttk.Frame(self.body)
        right = ttk.Frame(self.body)
        self.body.columnconfigure(0, weight=5)
        self.body.columnconfigure(1, weight=4)
        self.body.rowconfigure(0, weight=1)
        left.grid(row=0, column=0, sticky='nsew', padx=(0, 12))
        right.grid(row=0, column=1, sticky='nsew')
        windows = group(left, ' 游戏窗口 ', True)
        ttk.Label(windows, text='检测到的「明日之后」窗口，可按 Ctrl 多选', style='Muted.TLabel').pack(anchor='w')
        self.window_list = listing(windows, 3)
        line = row(windows)
        button(line, '刷新窗口', self.refresh_windows)
        button(line, '绑定所选', self.bind_selected, True)
        ttk.Label(windows, text='已绑定窗口', style='Muted.TLabel').pack(anchor='w', pady=(6, 0))
        self.bound_list = listing(windows, 3)
        line = row(windows)
        button(line, '解绑所选', self.unbind_selected)
        self.windows = windows
        self.mobile = group(left, ' 安卓设备  ·  Ctrl 多选 ', True)
        self.phone = PhonePanel(self, self.mobile, APP_DIR, PHONE_DIR, row, button, listing)
        self.mobile.pack_forget()
        pictures = self.pictures = group(left, ' 电脑模板  ·  templates ', True)
        self.image_card = ttk.Frame(pictures)
        self.image_card.pack(fill=tk.BOTH, expand=True)
        self.template_list = listing(self.image_card, 5)
        line = row(self.image_card)
        button(line, '添加图片', self.add_images)
        button(line, '移除所选', self.remove_templates)
        button(line, '读取模板目录', self.load_folder)
        self.library_button=button(line, '学习库', lambda:edit_library(self))
        def show_learning(*args):
            mode={'auto':'自动','read':'只读','off':'关'}[self.learning.get()]
            self.library_button.configure(text='学习库 · '+mode)
        self.learning.trace_add('write',show_learning)
        show_learning()

        self.text_card = ttk.Frame(pictures)
        self.rule_list = listing(self.text_card, 5)
        line = row(self.text_card)
        button(line, '新增规则', self.add_rule, True)
        button(line, '用截图新建', lambda: self.add_rule(from_file=True))
        button(line, '编辑所选', lambda: self.add_rule(edit=True))
        button(line, '删除所选', self.remove_rules)

        scope = self.scope = group(right, ' 识别范围 ')
        ttk.Label(scope, textvariable=self.region_text, style='Accent.TLabel').pack(anchor='w')
        line = row(scope, 6)
        self.pc_scope = ttk.Frame(line)
        self.phone_scope = ttk.Frame(line)
        self.pc_scope.pack(side=tk.LEFT)
        button(self.pc_scope, '框选窗口', lambda: self.pick_region('relative'))
        button(self.pc_scope, '框选屏幕', lambda: self.pick_region('screen'))
        button(self.pc_scope, '恢复全窗', self.clear_region)
        button(self.phone_scope, '手机截图 / 框选', self.phone.picture, True)
        button(self.phone_scope, '恢复全屏', self.clear_region)
        self.scope_detail = tk.StringVar(value='窗口框跟随缩放；屏幕框固定位置，需保持游戏无遮挡。')
        ttk.Label(scope, textvariable=self.scope_detail, style='Muted.TLabel').pack(anchor='w', pady=(5, 0))
        recognize = self.recognize = group(right, ' 识别设置 ')
        line = row(recognize, 0)
        ttk.Checkbutton(line, text='自动缩放', variable=self.adaptive).pack(side=tk.LEFT)
        ttk.Checkbutton(line, text='抗畸变', variable=self.correct).pack(side=tk.LEFT, padx=8)
        ttk.Checkbutton(line, text='节能扫描', variable=self.economy).pack(side=tk.LEFT, padx=(0,8))
        ttk.Checkbutton(line, text='按钮精校', variable=self.precise).pack(side=tk.LEFT)
        line = row(recognize)
        ttk.Label(line, text='模板原画面').pack(side=tk.LEFT)
        ttk.Entry(line, width=6, textvariable=self.base_w).pack(side=tk.LEFT, padx=(6, 3))
        ttk.Label(line, text='×').pack(side=tk.LEFT)
        ttk.Entry(line, width=6, textvariable=self.base_h).pack(side=tk.LEFT, padx=(3, 8))
        button(line, '取当前尺寸', self.read_size)
        ttk.Label(recognize, text='填截取模板时的完整画面尺寸；不清楚可先保留默认值。', style='Muted.TLabel').pack(anchor='w', pady=(4, 0))
        line = row(recognize)
        ttk.Label(line, text='匹配阈值').pack(side=tk.LEFT)
        ttk.Label(line, textvariable=self.threshold_text, width=6, anchor='e').pack(side=tk.RIGHT)
        self.threshold.trace_add('write', self._update_threshold_text)
        ttk.Scale(line, from_=0.60, to=0.99, variable=self.threshold).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        line = row(recognize)
        ttk.Label(line, text='小目标得分').pack(side=tk.LEFT)
        self.small_box = ttk.Spinbox(line, from_=MIN_SMALL_THRESHOLD, to=MAX_SMALL_THRESHOLD,
                                     increment=.01, format='%.2f', width=6, textvariable=self.small_threshold)
        self.small_box.pack(side=tk.LEFT, padx=8)
        self.small_reset = button(line, '恢复默认', self._reset_small_threshold)
        ttk.Label(line, textvariable=self.small_note, style='Muted.TLabel').pack(side=tk.LEFT)
        self.small_threshold.trace_add('write', self._update_threshold_text)
        self._update_threshold_text()
        line = row(recognize)
        ttk.Label(line, text='轮询间隔').pack(side=tk.LEFT)
        ttk.Spinbox(line, from_=100, to=10000, increment=100, textvariable=self.interval, width=7).pack(side=tk.LEFT, padx=8)
        ttk.Label(line, text='毫秒，越长越省 CPU', style='Muted.TLabel').pack(side=tk.LEFT)

        self.guide = ttk.LabelFrame(right, text=' 文字定点  ·  离线识别 ', padding=(12,8,12,10))
        for title, detail in (
            ('A   框选要找的文字', '在左侧新增规则。框住一行文字，输入目标并试读。'),
            ('B   标记要点的位置', '在同一截图中单击任意落点，可在文字框外。'),
            ('先预览，再点击', '只运行文字规则。按列表顺序，每轮最多点击一次。')):
            ttk.Label(self.guide, text=title, style='Accent.TLabel').pack(anchor='w')
            ttk.Label(self.guide, text=detail, style='Muted.TLabel').pack(anchor='w', pady=(2,9))
        ttk.Separator(self.guide).pack(fill=tk.X, pady=(3,5))
        line = row(self.guide)
        ttk.Label(line, text='文字置信度').pack(side=tk.LEFT)
        score_label = tk.StringVar()
        def note(*args):
            score_label.set(f'{self.text_threshold.get():.2f}')
        self.text_threshold.trace_add('write', note)
        note()
        ttk.Label(line, textvariable=score_label, width=5).pack(side=tk.RIGHT)
        ttk.Scale(line, from_=.50, to=.99, variable=self.text_threshold).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        line = row(self.guide, 9)
        ttk.Label(line, text='轮询间隔').pack(side=tk.LEFT)
        ttk.Spinbox(line, from_=100, to=10000, increment=100, textvariable=self.interval, width=7).pack(side=tk.LEFT, padx=8)
        ttk.Label(line, text='毫秒', style='Muted.TLabel').pack(side=tk.LEFT)
        ttk.Checkbutton(line, text='节能扫描', variable=self.economy).pack(side=tk.LEFT,padx=12)
        ttk.Label(self.guide, text='A、B 跟随画面比例；点按前复查 A，不加随机偏移。', style='Muted.TLabel').pack(anchor='w',pady=(9,0))
        click = self.click_box = group(right, ' 点击设置 ', True)
        line = row(click, 0)
        ttk.Label(line, text='重复间隔').pack(side=tk.LEFT)
        ttk.Label(line, textvariable=self.click_interval_text, width=10, anchor='e').pack(side=tk.RIGHT)
        ttk.Scale(line, from_=100, to=5000, variable=self.click_interval,
                  command=self._update_click_interval).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=8)
        line = self.offset_row = row(click)
        ttk.Label(line, text='随机偏移').pack(side=tk.LEFT)
        ttk.Spinbox(line, from_=0, to=300, textvariable=self.random_offset, width=7).pack(side=tk.LEFT, padx=8)
        ttk.Label(line, text='± 像素，不超出目标和选区', style='Muted.TLabel').pack(side=tk.LEFT)
        line = self.delay_row = row(click)
        ttk.Label(line, text='点击前延迟').pack(side=tk.LEFT)
        for var, suffix in ((self.delay_min, '至'), (self.delay_max, '毫秒')):
            ttk.Spinbox(line, from_=0, to=10000, increment=50, textvariable=var, width=6).pack(side=tk.LEFT, padx=6)
            ttk.Label(line, text=suffix).pack(side=tk.LEFT)
        line = row(click, 6)
        self.natural = ttk.Checkbutton(line, text='自然点击（平滑移动、停稳再按）', variable=self.humanize)
        self.natural.pack(side=tk.LEFT)
        self.tap_note = ttk.Label(line, text='手机使用 ADB 点按', style='Muted.TLabel')
        ttk.Checkbutton(line, text='同一目标只点一次', variable=self.once).pack(side=tk.LEFT, padx=(8, 0))
        self.once_checkbox = line.pack_slaves()[-1]
        root.update_idletasks()
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        scale = root.winfo_fpixels('1i') / 96
        width = min(sw - 16, max(root.winfo_reqwidth() + 20, int(930*scale)))
        height = min(sh - 85, max(root.winfo_reqheight()+16, int(695*scale)))
        if height < root.winfo_reqheight():
            self.log.configure(height=2)
        root.geometry(f'{width}x{height}')
        root.minsize(min(width, root.winfo_reqwidth()+10), min(height, root.winfo_reqheight()+5))

    @staticmethod
    def _trace_color(line):
        if any(s in line for s in ('[防误点]','未采用','失败','未通过','跳过','丢弃','过期','拒绝')):
            return 'skip'
        if '同帧局部匹配度' in line or '外观相似度' in line:
            return 'review'
        if '通过' in line or '点按' in line or '后台点击' in line:
            return 'ok'
        return 'normal'

    def show_trace(self):
        if self.ai_window is not None and self.ai_window.winfo_exists():
            self.ai_window.deiconify()
            self.ai_window.lift()
            return
        win=self.ai_window=tk.Toplevel(self.root)
        win.title('AI 日志 · 本次运行')
        win.geometry('860x480')
        head=ttk.Frame(win,padding=10)
        head.pack(fill=tk.X)
        ttk.Label(head,text='AI 调用记录',style='Title.TLabel').pack(side=tk.LEFT)
        ttk.Label(head,text='同帧匹配度 ≠ 模型置信度  ·  仅保存在内存',style='Muted.TLabel').pack(side=tk.RIGHT)
        pane=ttk.Frame(win,padding=(10,0,10,10))
        pane.pack(fill=tk.BOTH,expand=True)
        scroll=ttk.Scrollbar(pane)
        scroll.pack(side=tk.RIGHT,fill=tk.Y)
        self.trace_text=tk.Text(pane,bg='#172d39',fg='#e7f1f4',padx=10,pady=8,bd=0,
                                font=('Microsoft YaHei UI',10),wrap='char',spacing3=6,yscrollcommand=scroll.set)
        scroll.configure(command=self.trace_text.yview)
        self.trace_text.pack(fill=tk.BOTH,expand=True)
        for tag,color in [('ok','#88ead5'),('review','#ffd484'),('skip','#f1b4b4')]:
            self.trace_text.tag_configure(tag,foreground=color)
        for item in self.ai_history:
            self.trace_text.insert('end',item,self._trace_color(item))
        if not self.ai_history:
            self.trace_text.insert('end','暂无记录。请启用 AI 后开始识别；网络检测与合成图测试不计入自动调用。\n')
        self.trace_text.see('end')
        self.trace_text.configure(state='disabled')

    def vision_settings(self):
        if self.worker is not None:
            return
        active = self.connections[self.android]
        active.edit(self.root,self.android,[t["path"] for t in self.templates])
        self.vision_button.configure(text=active.caption())
        ep = active.current()
        if ep:
            self.adaptive.set(True)
            self._log('[AI] 已选择 '+active.caption()+(' · 自主找图：请先框选局部区域。' if active.strategy=='region' else ' · 缩放校准：仅调整候选尺寸。'))
        else:
            self._log('[AI] 当前模式未接入 AI 服务。')

    def redraw_kind(self):
        text = self.kind.get() == 'text'
        if text:
            # Never let an unfinished edit in a hidden image field block OCR.
            try:
                parse_small_threshold(self.small_threshold.get())
            except ValueError:
                self._reset_small_threshold()
                self._log('小目标得分无效，已恢复默认值。')
        self.vision_button.configure(text=self.connections[self.android].caption())
        self.vision_button.state(['disabled' if text else '!disabled'])
        platform = '安卓' if self.android else '电脑'
        suffix = '文字规则  ·  从上到下' if text else ('模板  ·  templates_android' if self.android else '模板  ·  templates')
        self.pictures.configure(text=f' {platform}{suffix} ')
        for widget in (self.guide, self.scope, self.recognize, self.image_card,
                       self.text_card, self.offset_row):
            widget.pack_forget()
        (self.text_card if text else self.image_card).pack(fill=tk.BOTH, expand=True)
        for widget in ((self.guide,) if text else (self.scope, self.recognize)):
            widget.pack(before=self.click_box, fill=tk.X, pady=(0,7))
        if not text:
            self.offset_row.pack(before=self.delay_row, fill=tk.X, pady=(5,0))
        self.once_checkbox.configure(variable=self.text_once if text else self.once,
            text='文字每次出现只点一次' if text else '同一目标只点一次')
        self.refresh_rules()

    def refresh_rules(self):
        self.rule_list.delete(0, tk.END)
        for i, rule in enumerate(self.rules):
            x,y = rule['point']
            kind = '包含' if rule['contains'] else '整行'
            text = rule['text']
            caption = text[:13] + '…' if len(text)>13 else text
            self.rule_list.insert(tk.END, f'{i+1}. {kind}「{caption}」 → B ({x:.1%}, {y:.1%})')
        self._summary()

    def remove_rules(self):
        for i in reversed(self.rule_list.curselection()):
            del self.rules[i]
        self.refresh_rules()

    def add_rule(self, edit=False, from_file=False):
        if self.worker is not None:
            return
        selected = self.rule_list.curselection()
        if edit and len(selected)!=1:
            messagebox.showinfo('编辑文字规则', '请选择一条要编辑的规则。')
            return
        if not edit and len(self.rules)>=MAX_RULES:
            messagebox.showinfo('文字规则', f'每种设备模式最多 {MAX_RULES} 条规则。')
            return
        index = selected[0] if edit else len(self.rules)
        initial = self.rules[index] if edit else None
        if from_file:
            file = filedialog.askopenfilename(title='选择单个完整游戏画面，请勿带标题栏、缩放黑边或多窗口',
                                               filetypes=[('截图', '*.png *.jpg *.jpeg *.bmp')])
            if not file:
                return
            title = Path(file).name

            def capture(stop):
                return load_image(file)
        elif self.android:
            if not self.phone.bound:
                messagebox.showinfo('文字规则', '请先绑定手机的前台游戏，再选择一台参考手机。')
                return
            indices = self.phone.targets.curselection()
            target = self.phone.bound[indices[0] if indices else 0]
            path = self.phone.verified_path
            title = target.name

            def capture(stop):
                return preview_frame(Bridge(path,stop),target)
        else:
            try:
                hwnd = self._reference_window()
                title = win32gui.GetWindowText(hwnd)
                identity = win32process.GetWindowThreadProcessId(hwnd)
                if '明日之后' not in title or identity[1] == os.getpid():
                    raise ValueError('绑定窗口已改变，请重新绑定。')
            except Exception as exc:
                messagebox.showinfo('文字规则',str(exc))
                return

            def capture(stop):
                client = client_box(hwnd)
                capture_client(hwnd, (0,0,1,1))
                if stop.wait(.05):
                    return None
                image = capture_client(hwnd)
                if (not win32gui.IsWindow(hwnd) or client != client_box(hwnd) or
                    win32process.GetWindowThreadProcessId(hwnd) != identity or
                    '明日之后' not in win32gui.GetWindowText(hwnd)):
                    raise ValueError('参考窗口已发生变化，请重试。')
                return image

        def done(frame):
            if frame is None or not frame.size or cv2.norm(frame, cv2.NORM_INF)<2:
                raise ValueError('画面为空或全黑。请保持游戏显示并检查截图权限。')
            chosen = pick_text_rule(self.root,frame,title,initial,preview=text_ocr.read_line)
            if chosen is None:
                return
            chosen['orientation'] = 'landscape' if frame.shape[1]>=frame.shape[0] else 'portrait'
            rules = self.rules.copy()
            rules[index:index+1] = [chosen]
            self.rules = validated(rules)
            self.refresh_rules()
            self.rule_list.selection_set(index)
            self.rule_list.see(index)
            self._log('文字规则已更新。请先「只识别，不点击」检查，再「保存本模式」。')

        self.background('读取参考画面',capture,done)

    def switch(self):
        requested = self.channel.get() == 'android'
        if requested == self.android:
            return
        if self.worker is not None:
            self.channel.set('android' if self.android else 'pc')
            return
        try:
            self.profiles[self.android] = self._snapshot()
        except Exception as exc:
            self.channel.set('android' if self.android else 'pc')
            messagebox.showinfo('请先检查当前参数', str(exc))
            return
        self.android = requested
        hide, show = (self.windows, self.mobile) if requested else (self.mobile, self.windows)
        hide.pack_forget()
        show.pack(before=self.pictures, fill=tk.BOTH, expand=True, pady=(0, 7))
        self.pictures.configure(text=' 安卓模板  ·  templates_android ' if requested else ' 电脑模板  ·  templates ')
        self.footer_text.set('ADB 直连 · 无需投屏，手机保持游戏在前台' if requested
                             else '后台消息点击，不移动系统鼠标')
        self.scope_detail.set('截图可裁成模板；框选按比例应用于全部绑定手机。' if requested
                              else '窗口框跟随缩放；屏幕框固定位置，需保持游戏无遮挡。')
        for item in (self.pc_scope, self.phone_scope, self.natural, self.tap_note):
            item.pack_forget()
        (self.phone_scope if requested else self.pc_scope).pack(side=tk.LEFT)
        (self.tap_note if requested else self.natural).pack(side=tk.LEFT, before=self.once_checkbox)
        self._load_profile()
        self.redraw_kind()
        self._describe_region()
        self._summary()
        self._log('安卓模式 · 独立模板和规则。请先刷新设备。' if requested else '已切换到电脑窗口、模板和规则。')

    def _describe_region(self):
        if self.mode == 'screen':
            l, t, r, b = self.region
            text = f'屏幕框  ·  ({l}, {t})   {r-l} × {b-t} 像素'
        elif self.mode == 'relative':
            a, b, c, d = self.region
            kind = '手机框' if self.android else '窗口框'
            text = f'{kind}  ·  左 {a:.1%}   上 {b:.1%}   宽 {c-a:.1%}   高 {d-b:.1%}'
        else:
            text = '手机全屏  ·  按原始截图匹配' if self.android else '全窗口  ·  后台识别整个游戏画面'
        self.region_text.set(text)

    def _summary(self):
        target = f'{len(self.phone.bound)} 台手机' if self.android else f'{len(self.bound_windows)} 个窗口'
        count = f'{len(self.rules)} 条文字规则' if self.kind.get()=='text' else f'{len(self.templates)} 张模板'
        self.summary.set(f'已绑定 {target}   /   {count}')

    def _reference_window(self):
        selected = self.bound_list.curselection()
        if not self.bound_windows:
            raise ValueError('请先绑定游戏窗口。')
        hwnd = self.bound_windows[selected[0] if selected else 0][0]
        if not win32gui.IsWindow(hwnd) or win32gui.IsIconic(hwnd):
            raise ValueError('请先还原游戏窗口，或刷新后重新绑定。')
        return hwnd

    def read_size(self):
        if self.android:
            self.phone.picture(size_only=True)
            return
        try:
            hwnd = self._reference_window()
            w, h = win32gui.GetClientRect(hwnd)[2:]
            if min(w, h) < 1:
                raise ValueError('游戏画面尺寸无效。')
            self.base_w.set(str(w))
            self.base_h.set(str(h))
            self._log(f'模板参考尺寸已设为 {w} × {h}。仅当模板在这个窗口大小下截取时使用。')
        except Exception as exc:
            messagebox.showinfo('获取尺寸', str(exc))

    def clear_region(self):
        self.mode, self.region = 'full', None
        self._describe_region()
        self._log(self.region_text.get())

    def pick_region(self, mode):
        try:
            hwnd = self._reference_window() if mode == 'relative' else None
            client = client_box(hwnd) if hwnd else None
            self.root.withdraw()
            self.root.update_idletasks()
            try:
                rect = select_rect(self.root, client)
                if rect and not hwnd and not self.bound_windows:
                    self.refresh_windows()
                    center = ((rect[0]+rect[2])//2, (rect[1]+rect[3])//2)
                    for item in self.available_windows:
                        if visible_point(item[0], center):
                            self.bound_windows = [item]
                            self._refresh_bound_list()
                            break
            finally:
                self.root.deiconify()
                self.root.lift()
            if not rect:
                self._log('已取消框选，原范围不变。')
                return
            if hwnd and client_box(hwnd) != client:
                raise ValueError('框选时游戏窗口发生移动或缩放，请重新框选。')
            self.region = relative_region(rect, client) if client else rect
            self.mode = mode
            self._describe_region()
            self._log(self.region_text.get() + ('。仅识别与已绑定游戏重叠的部分。' if not hwnd else '。应用于所有绑定窗口。'))
        except Exception as exc:
            messagebox.showinfo('框选区域', str(exc))


    def _reset_small_threshold(self):
        self.small_threshold.set(f'{DEFAULT_SMALL_THRESHOLD:.2f}')

    def _update_threshold_text(self, *_):
        general = self.threshold.get()
        self.threshold_text.set(f'{general:.2f}')
        try:
            floor = parse_small_threshold(self.small_threshold.get())
        except ValueError:
            self.small_note.set('请输入 0.60～0.99（两位小数）')
        else:
            required = small_required(general, floor)
            self.small_note.set(f'与匹配阈值取高：{required:.3f}')

    def _update_click_interval(self, value):
        milliseconds = max(100, min(5000, int(round(float(value) / 100) * 100)))
        self.click_interval.set(milliseconds)
        self.click_interval_text.set(f'{milliseconds} 毫秒')

    def refresh_windows(self):
        previous_bound = {hwnd for hwnd, _title in self.bound_windows}
        previous_bound.update(hwnd for hwnd, enabled in self.saved_windows.items() if enabled)
        self.saved_windows = {}
        self.available_windows = []
        self.window_list.delete(0, tk.END)
        def visit(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd) or win32gui.GetParent(hwnd):
                return
            title = win32gui.GetWindowText(hwnd).strip()
            if '明日之后' not in title or win32process.GetWindowThreadProcessId(hwnd)[1] == os.getpid():
                return
            self.available_windows.append((hwnd, title))
        win32gui.EnumWindows(visit, None)
        available_ids = {hwnd for hwnd, _title in self.available_windows}
        self.bound_windows = [(hwnd, title) for hwnd, title in self.bound_windows if hwnd in available_ids]
        for hwnd, title in self.available_windows:
            self.window_list.insert(tk.END, f'{title} | HWND {hwnd:#x}')
            if hwnd in previous_bound and all(bound_hwnd != hwnd for bound_hwnd, _ in self.bound_windows):
                self.bound_windows.append((hwnd, title))
        self._refresh_bound_list()

    def _refresh_bound_list(self):
        self._summary()
        self.bound_list.delete(0, tk.END)
        for hwnd, title in self.bound_windows:
            self.bound_list.insert(tk.END, f'{title} | HWND {hwnd:#x}')

    def bind_selected(self):
        for index in self.window_list.curselection():
            item = self.available_windows[index]
            if all(hwnd != item[0] for hwnd, _title in self.bound_windows):
                self.bound_windows.append(item)
        self._refresh_bound_list()

    def unbind_selected(self):
        selected = set(self.bound_list.curselection())
        self.bound_windows = [item for index, item in enumerate(self.bound_windows) if index not in selected]
        self._refresh_bound_list()

    @property
    def folder(self):
        return PHONE_DIR if self.android else TEMPLATE_DIR

    def allowed_file(self, file):
        path=Path(file).resolve()
        if any(path.is_relative_to(learned_folder(self.app_dir,platform)) for platform in (True,False)):
            return False
        other = TEMPLATE_DIR if self.android else PHONE_DIR
        return not Path(file).resolve().is_relative_to(other.resolve())

    def load_folder(self):
        try:
            if not self.folder.is_dir():
                self._log(f'未找到 {self.folder.name}，可用「添加图片」手动选择。')
                return
            self.add_paths([f for f in sorted(self.folder.iterdir())
                            if f.is_file() and f.suffix.lower() in ('.png','.bmp','.jpg','.jpeg')])
            if self.android and not self.templates and self.kind.get()=='image':
                self._log('安卓模板为空。可用「手机截图 / 框选」保存模板，或添加自己的安卓截图。')
        except OSError as exc:
            self._log(f'读取模板目录失败：{exc}')

    def add_paths(self, paths):
        existing = {Path(item['path']).resolve() for item in self.templates}
        for path in paths:
            file = Path(path).resolve()
            if not self.allowed_file(file):
                self._log(f'跳过学习库或另一模式目录中的 {file.name}，请选用本模式的原模板。')
            elif file not in existing and file.is_file():
                self.templates.append({'path': str(file)})
                self.template_list.insert(tk.END, file.name)
                existing.add(file)
        self._summary()

    def add_images(self):
        paths = filedialog.askopenfilenames(title='添加安卓模板' if self.android else '添加电脑模板',
            initialdir=str(self.folder), filetypes=[('图片', '*.png *.jpg *.jpeg *.bmp')])
        self.add_paths(paths)

    def remove_templates(self):
        for idx in reversed(self.template_list.curselection()):
            self.template_list.delete(idx)
            del self.templates[idx]
        self._summary()

    def selected_windows(self):
        return [(hwnd, title) for hwnd, title in self.bound_windows if win32gui.IsWindow(hwnd)]

    def options(self):
        interval_ms = int(self.interval.get())
        click_interval_ms = int(self.click_interval.get())
        threshold = float(self.threshold.get())
        small_threshold = parse_small_threshold(self.small_threshold.get())
        offset = int(self.random_offset.get())
        delay_min = int(self.delay_min.get())
        delay_max = int(self.delay_max.get())
        if not 0 < threshold < 1:
            raise ValueError('匹配阈值必须在 0 和 1 之间。')
        if not 50 <= interval_ms <= 60000 or not 100 <= click_interval_ms <= 60000:
            raise ValueError('轮询间隔应为 50～60000 毫秒，点击间隔为 100～60000 毫秒。')
        if not 0 <= offset <= 300 or not 0 <= delay_min <= delay_max <= 60000:
            raise ValueError('偏移应在 0～300 之间，延迟从小到大，范围为 0～60000 毫秒。')
        reference = (int(self.base_w.get()), int(self.base_h.get()))
        if min(reference) < 64 or max(reference) > 32768:
            raise ValueError('请填写模板截图时的游戏窗口宽、高（64～32768）。')
        return {
            'android': self.android,
            'kind': self.kind.get(), 'rules': validated(self.rules),
            'text_threshold': round(self.text_threshold.get(),2), 'text_once': bool(self.text_once.get()),
            'windows': [] if self.android else self.selected_windows(),
            'phones': list(self.phone.bound) if self.android else [],
            'adb': self.phone.verified_path if self.android else '',
            'templates': [dict(t) for t in self.templates],
            'threshold': threshold, 'small_threshold': small_threshold,
            'scan_interval': interval_ms / 1000.0,
            'click_interval': click_interval_ms / 1000.0,
            'offset': offset, 'delay_min': delay_min, 'delay_max': delay_max,
            'humanize': not self.android and bool(self.humanize.get()), 'once': bool(self.once.get()), 'reference': reference,
            'adaptive': bool(self.adaptive.get()), 'economy': bool(self.economy.get()),
            'precise': bool(self.precise.get()), 'correct': bool(self.correct.get()),
            'learning':self.learning.get(),
            'mode': self.mode, 'region': self.region,
        }

    def _running(self, active):
        def lock(widget):
            if isinstance(widget, (ttk.Button, ttk.Checkbutton, ttk.Entry, ttk.Scale)):
                widget.state(['disabled' if active else '!disabled'])
            elif isinstance(widget, tk.Listbox) and widget is not self.phone.targets:
                widget.configure(state=tk.DISABLED if active else tk.NORMAL)
            for child in widget.winfo_children():
                lock(child)
        lock(self.body)
        self.vision_button.state(['disabled' if active or self.kind.get()=='text' else '!disabled'])
        for button in (self.start_button, self.test_button, self.save_button, *self.switches):
            button.state(['disabled' if active else '!disabled'])
        self.stop_button.state(['!disabled' if active else 'disabled'])

    def background(self, label, work, on_success):
        # The worker never touches Tk. Re-enable widgets before opening any modal.
        if self.worker is not None:
            return
        self.stop_event.clear()
        self._running(True)
        self.status.set(label + '…')

        def job():
            try:
                self.completed = on_success, work(self.stop_event)
            except Exception as exc:
                if not self.stop_event.is_set():
                    self.log_queue.put(f'{label}失败：{exc}')

        self.worker = threading.Thread(target=job, daemon=True)
        self.worker.start()

    def start(self, preview=False):
        if self.worker is not None:
            return
        try:
            c = self.options()
            if self.android:
                if not c['phones'] or not c['adb']:
                    raise ValueError('请先刷新设备并绑定目标手机的前台游戏。')
            else:
                if not c['windows']:
                    raise ValueError('请先刷新窗口、选中游戏并点击「绑定所选」。')
                c['identities'] = {h: win32process.GetWindowThreadProcessId(h) for h, _ in c['windows']}
            if c['kind'] == 'text':
                TextScanner(c)
            elif not c['templates'] or not all(self.allowed_file(t['path']) for t in c['templates']):
                raise ValueError('请添加安卓模板，不能使用电脑模板目录。' if self.android else '请添加有效的电脑模板。')
        except Exception as exc:
            messagebox.showinfo('检查设置', str(exc))
            return
        conn=self.connections[self.android]
        if c['kind']=='image' and conn.current() and conn.strategy=='region':
            if c['mode'] not in ('relative','screen') or not c.get('region') or (
                    c['mode']=='relative' and tuple(c['region'])==(0,0,1,1)):
                messagebox.showinfo('AI 自主找图','请先框选局部搜索区域，不能使用全窗口。')
                return
            if conn.chosen and conn.chosen not in [it['path'] for it in c['templates']]:
                messagebox.showinfo('AI 自主找图','指定模板已移除，请重新选择 AI 目标。')
                return
        c['preview'] = preview
        self.stop_event.clear()
        self.ai_line.set('AI 日志')
        if c['kind']=='image' and conn.current():
            if conn.strategy=='region':
                c['finder']=RegionFinder(conn.current(),self.stop_event,self.log_queue.put,conn.chosen,save=conn.save,cap=conn.cap)
                choice=os.path.basename(conn.chosen) if conn.chosen else '列表轮询'
                self._log(f'[AI] 自主找图 · {choice} · 本地未命中才提交模板与选区，预览也发图。')
            elif c['adaptive']:
                c['advisor']=Advisor(conn.current(),self.stop_event,self.log_queue.put,save=conn.save,cap=conn.cap)
                self._log('[AI] 缩放校准 · 仅在疑似目标未通过时请求尺寸。')
            else:
                self._log('[AI] 自动缩放已关闭，本轮不调用缩放服务。')
            if c.get('advisor') or c.get('finder'):
                quota='不限次' if conn.cap is None else f'共用 {conn.cap} 次'
                self.ai_line.set(f'AI 日志 0/{cap_label(conn.cap)}')
                self._log(f'[AI] {conn.caption()} · {conn.current().model} · 本轮{quota}，间隔 ≥ 10 秒。省调用：{"开" if conn.save else "关"}。')
        else:
            self._log('[AI] 未启用，本轮仅本地识别。')
        if c['kind']=='image':
            local_min = small_required(c['threshold'], c['small_threshold'])
            self._log(f"[防误点] 小目标本地得分须 ≥ {local_min:.3f}（匹配阈值 {c['threshold']:.3f}，"
                      f"小目标设置 {c['small_threshold']:.2f}）。保留双帧、唯一位置和点击前复核。")
            if c['learning']=='auto' and (c.get('advisor') or c.get('finder')):
                self._log('[AI 学习库] 仅保存通过复核的图标，预览也会学习。可在「学习库」中关闭或删除。')
        self._running(True)
        self.worker = threading.Thread(target=self._scan_loop, args=(c,), daemon=True, name='scan-worker')
        self.worker.start()
        mode = '只识别，不点击' if preview else '自动点击中'
        self.status.set(mode)
        region = f"文字定点 · {len(c['rules'])} 条规则" if c['kind']=='text' else self.region_text.get()
        self._log(f'{mode}  /  {region}  /  节能扫描{"开" if c["economy"] else "关"}。')

    def stop(self):
        self.stop_event.set()
        self.stop_button.state(['disabled'])
        self.status.set('正在停止…')

    def _scan_loop(self, config):
        try:
            cv2.setNumThreads(1)
            learning=config.get('learning','auto')
            if config.get('kind')=='image' and learning!='off':
                config['library']=LearnedTemplates(self.app_dir,config['android'],learning,self.log_queue.put)
            if config['android']:
                run_phones(config, self.stop_event, self.log_queue.put, ScanSession,
                           lambda serial, state: self.log_queue.put((serial, state)))
            else:
                ScanSession(config, self.stop_event, self.log_queue.put).run()
        except Exception as exc:
            self.log_queue.put(f'扫描已中止：{exc}')
        finally:
            agent=config.get('advisor') or config.get('finder')
            if agent:
                agent.close()
                self.log_queue.put(f'[AI] 本轮结束，发起 {agent.attempts}/{agent.limit_label} 次。{agent.meter.summary()} 未完成的响应不再采用。')

    def _log(self, text):
        self.log.configure(state=tk.NORMAL)
        line=time.strftime('%H:%M:%S  ')+text+'\n'
        self.log.insert(tk.END,line)
        if '[AI' in text or '[防误点]' in text:
            self.ai_history.append(line)
            del self.ai_history[:-500]
            if text.startswith('[AI #') and '/' in text.split(']',1)[0] and '调用 ' in text and '提交' in text:
                self.ai_line.set('AI 日志 '+text.split('#',1)[1].split(']',1)[0])
            if self.ai_window is not None and self.ai_window.winfo_exists():
                box=self.trace_text
                box.configure(state='normal')
                box.insert('end',line,self._trace_color(line))
                if int(box.index('end-1c').split('.')[0])>500:
                    box.delete('1.0','2.0')
                box.see('end')
                box.configure(state='disabled')
        if int(self.log.index('end-1c').split('.')[0]) > 350:
            self.log.delete('1.0', '51.0')
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _drain_logs(self):
        for _ in range(60):
            try:
                event = self.log_queue.get_nowait()
                if isinstance(event, tuple):
                    self.phone.states[event[0]] = event[1]
                    self.phone.relist()
                else:
                    self._log(event)
            except queue.Empty:
                break
        if self.worker is not None and not self.worker.is_alive() and self.log_queue.empty():
            self.worker = None
            self._running(False)
            self.status.set('已停止')
            completed, self.completed = self.completed, None
            if completed and not self.closing and not self.stop_event.is_set():
                try:
                    completed[0](completed[1])
                except Exception as exc:
                    self._log(f'操作失败：{exc}')
            else:
                self._log('已停止。')
        if self.closing and self.worker is None:
            self.root.destroy()
            return
        self.root.after(120, self._drain_logs)

    @property
    def config_path(self):
        return PHONE_CONFIG if self.android else CONFIG_PATH

    def _snapshot(self):
        c = self.options()
        data = {
            'profile': 'android' if self.android else 'pc',
            **{k:c[k] for k in ('kind','rules','text_threshold','text_once')},
            'templates': [portable_item(t) for t in c['templates']],
            'interval_ms': round(1000*c['scan_interval']),
            'threshold': c['threshold'],
            'small_threshold': c['small_threshold'],
            'click_interval_ms': round(1000*c['click_interval']),
            'random_offset_px': c['offset'],
            'click_delay_min_ms': c['delay_min'],
            'click_delay_max_ms': c['delay_max'],
            **{k: c[k] for k in ('humanize', 'once', 'adaptive', 'economy', 'precise', 'correct', 'learning', 'reference', 'mode', 'region')},
        }
        if self.android:
            data['adb_path'] = self.phone.path
        else:
            data['windows'] = {str(hwnd): True for hwnd, _title in c['windows']}
        return data

    def save_config(self):
        try:
            data = self._snapshot()
            temp = self.config_path + '.tmp'
            with open(temp, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(temp, self.config_path)
            self.profiles[self.android] = data
            self._log('已保存当前模式：' + Path(self.config_path).name)
        except Exception as exc:
            messagebox.showerror('保存失败', str(exc))

    def _load_profile(self):
        self.templates = []
        self.template_list.delete(0, tk.END)
        self.mode, self.region = 'full', None
        self.rules = []
        self.learning.set('auto')
        self.kind.set('image')
        self.text_threshold.set(.85)
        self._reset_small_threshold()
        self.text_once.set(True)
        initial = self.android not in self.profiles
        data = self.profiles.get(self.android, {})
        try:
            if initial and os.path.isfile(self.config_path):
                with open(self.config_path, 'r', encoding='utf-8-sig') as f:
                    data = json.load(f)
                if not isinstance(data, dict) or data.get('profile','pc') != ('android' if self.android else 'pc'):
                    raise ValueError('配置类型不符')
            if data.get('kind','image') not in ('image','text'):
                raise ValueError('识别类型无效')
            self.kind.set(data.get('kind','image'))
            try:
                value = float(data.get('text_threshold',.85))
                if not .5<=value<=.99 or not isinstance(data.get('text_once', True),bool):
                    raise ValueError('文字参数越界')
                self.text_threshold.set(value)
                self.text_once.set(data.get('text_once',True))
                self.rules = validated(data.get('rules',[]))
            except (TypeError,ValueError) as err:
                self._log(f'文字配置无效，未启用文字规则：{err}')
            if self.android and initial:
                self.phone.path = str(data.get('adb_path', ''))
                self.phone.show_path()
            self.interval.set(int(data.get('interval_ms', 1500 if self.android else 1000)))
            self.threshold.set(float(data.get('threshold', 0.88)))
            try:
                small = parse_small_threshold(data.get('small_threshold', DEFAULT_SMALL_THRESHOLD))
                self.small_threshold.set(f'{small:.2f}')
            except ValueError:
                self._log(f'配置中的小目标得分无效，已恢复默认值 {DEFAULT_SMALL_THRESHOLD:.2f}。')
            self.click_interval.set(int(data.get('click_interval_ms', 1000)))
            self.click_interval_text.set(f'{self.click_interval.get()} 毫秒')
            self.random_offset.set(int(data.get('random_offset_px', 0 if self.android else 2)))
            self.delay_min.set(int(data.get('click_delay_min_ms', 0)))
            self.delay_max.set(int(data.get('click_delay_max_ms', 0)))
            self.humanize.set(bool(data.get('humanize', not self.android)))
            self.once.set(bool(data.get('once', self.android)))
            self.adaptive.set(bool(data.get('adaptive', True)))
            self.precise.set(bool(data.get('precise', True)))
            self.correct.set(bool(data.get('correct', True)))
            if data.get('learning') in MODES:
                self.learning.set(data['learning'])
            self.economy.set(bool(data.get('economy', True)))
            w, h = data.get('reference', REFERENCE)
            self.base_w.set(str(int(w)))
            self.base_h.set(str(int(h)))
            mode, rect = data.get('mode', 'full'), data.get('region')
            if self.android and mode == 'screen':
                raise ValueError('安卓模式不能使用电脑屏幕坐标')
            if mode in ('relative', 'screen'):
                a, b, u, v = map(float if mode == 'relative' else int, rect)
                if not (a < u and b < v):
                    raise ValueError('范围无效')
                if mode == 'relative' and not (a >= 0 and b >= 0 and u <= 1 and v <= 1):
                    raise ValueError('选区越界')
                self.mode, self.region = mode, (a, b, u, v)
            elif mode != 'full':
                raise ValueError('范围模式无效')
            if not self.android and initial:
                self.saved_windows = {int(k): v for k, v in data.get('windows', {}).items()}
            if 'templates' not in data:
                self.load_folder()
            else:
                files = [item['path'] for t in data['templates']
                         if isinstance(t, dict) and (item := template_item(t))]
                self.add_paths(files)
                missing = len(data['templates']) - len(self.templates)
                if missing:
                    self._log(f'{missing} 张模板无效、重复或位于另一模式目录，已跳过。')
        except (OSError, ValueError, TypeError, AttributeError, tk.TclError) as exc:
            self.templates = []
            self.template_list.delete(0, tk.END)
            self.rules = []
            self._log(f'配置不完整，未启用模板及规则，请检查设置并重新添加：{exc}')

    def close(self):
        self.stop_event.set()
        if self.worker is not None and self.worker.is_alive():
            self.closing = True
            self.status.set('正在退出…')
            # Allow an in-flight down/up pair to finish. A hung external
            # PrintWindow must not prevent the user from closing forever.
            self.root.after(1800, self.root.destroy)
        else:
            self.root.destroy()


if __name__ == '__main__':
    if sys.argv[1:] == ['--check-deepseek-network']:
        # Only explicit diagnostics: never read profiles, start a scan, or use a key.
        from vision import check_deepseek_network
        try:
            result=check_deepseek_network()
            if sys.stdout:
                print(result)
        except (ValueError,RuntimeError) as exc:
            if sys.stderr:
                print(str(exc))
            sys.exit(4)
        sys.exit(0)
    if sys.argv[1:] == ['--check-ocr']:
        # Diagnostic only: recognize a locally rendered word, no windows or devices.
        try:
            import numpy as np
            sample = np.full((66,201,3),255,np.uint8)
            cv2.putText(sample, 'READY', (6,50), cv2.FONT_HERSHEY_SIMPLEX, 1.8, (0,0,0), 3, cv2.LINE_AA)
            word, confidence = text_ocr.read_line(sample)
            if sys.stdout:
                print(word,confidence)
            sys.exit(0 if word=='READY' and confidence>.85 else 2)
        except Exception as exc:
            if sys.stderr:
                print(str(exc),file=sys.stderr)
            sys.exit(3)
    enable_dpi_awareness()
    root = tk.Tk()
    App(root)
    root.mainloop()
