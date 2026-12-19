"""Isolated Android targets. No Tk, desktop capture, or dependence on a mirror window."""
from dataclasses import dataclass
import threading
import time

import cv2

from adb_bridge import AdbError, Device, Bridge
from capture import scan_region
from matching import Matcher


@dataclass(frozen=True)
class Target:
    device: Device
    package: str

    @property
    def serial(self):
        return self.device.serial

    @property
    def name(self):
        return f'{self.device.model or "Android"} · {self.serial}'

    def check_link(self, devices):
        current = next((d for d in devices if d.serial == self.serial), None)
        if not current or current.state != 'device':
            raise AdbError('设备已离线或未授权，请刷新后重新绑定。')
        if current != self.device:
            raise AdbError('连接身份已改变，请检查设备并重新绑定。')

    def check_app(self, bridge):
        if bridge.foreground(self.serial) != self.package:
            raise AdbError('已离开绑定应用，请切回游戏后重新开始。')


def bind_targets(bridge, selected):
    current = bridge.devices()
    ready, skipped = [], []
    for device in selected:
        if bridge.stop.is_set():
            break
        try:
            Target(device, '').check_link(current)
            pkg = bridge.foreground(device.serial)
            if pkg in ('android', 'com.android.systemui', 'com.android.settings',
                       'com.android.launcher', 'com.android.launcher3', 'com.miui.home'):
                raise AdbError('当前是系统界面，请先在手机上打开游戏。')
            ready.append(Target(device, pkg))
        except AdbError as exc:
            skipped.append(f'[{device.serial}] {exc}')
    return ready, skipped


def preview_frame(bridge, target):
    target.check_link(bridge.devices())
    target.check_app(bridge)
    frame = bridge.frame(target.serial)
    target.check_link(bridge.devices())
    target.check_app(bridge)
    if cv2.norm(frame, cv2.NORM_INF) < 2:
        raise AdbError('手机截图为黑屏，请检查亮屏状态和应用是否允许截图。')
    return frame


def _scan(bridge, target, session):
    cfg, serial, name = session.c, target.serial, target.name
    now = time.monotonic()
    paths = session.due_paths(serial, now)
    if not paths:
        return
    target.check_link(bridge.devices())
    target.check_app(bridge)
    raw = bridge.frame(serial)
    height, width = raw.shape[:2]
    size = width, height
    if not session.is_text and cfg.get('adaptive') and session.last_size.get(serial)!=size:
        session.last_size[serial]=size
        rw,rh=cfg['reference']
        session.log(f'[{name}] 手机原始画面 {width}×{height}，横纵比例 {width/rw:.3f} × {height/rh:.3f}。')
    if session.is_text:
        # Text uses its own A (OCR box) and B (tap point), not the image ROI.
        rect = (0, 0, width, height)
    else:
        if cfg['mode'] not in ('relative', 'full'):
            raise ValueError('不支持电脑屏幕坐标，请重新框选手机画面。')
        rect = scan_region((0, 0, width, height), cfg['mode'], cfg['region'])
    if not rect:
        raise ValueError('手机选区无效，请重新框选。')
    x0, y0, x1, y1 = rect
    frame = raw[y0:y1, x0:x1]
    if cv2.norm(frame, cv2.NORM_INF) < 2:
        session.warn('black', f'[{name}] 选区黑屏，本轮不点击，请确认手机亮屏。')
        return

    def send(px, py, box, verify, points, *, check_only=False):
        if session.stop.is_set() or not (x0 <= px < x1 and y0 <= py < y1):
            return None
        # No cached screen coordinates across a rotation or layout change.
        # Check the current app before and after the fresh capture. Never
        # retry a tap: a timeout does not mean the phone failed to receive it.
        target.check_app(bridge)
        fresh = bridge.frame(serial)
        a, b, w, h = box
        if (fresh.shape != raw.shape or not (x0 <= a < a+w <= x1 and y0 <= b < b+h <= y1)
                or not verify(fresh[b:b+h, a:a+w])):
            return None
        target.check_link(bridge.devices())
        target.check_app(bridge)
        if session.stop.is_set():
            return None
        if check_only:
            return True
        bridge.tap(serial, px, py)
        return {'delivered': True, 'message': f'已发送手机点按 ({px},{py})。'}

    session.process(serial, name, frame, size, rect, paths, now, send=send,
                    recheck=lambda *args:send(*args,check_only=True))


def run_phones(config, stop, log, session_type, status):
    targets = {target.serial: target for target in config['phones']}
    if not targets or len(targets) != len(config['phones']):
        raise ValueError('未绑定设备或设备序列号重复。')
    bridge = Bridge(config['adb'], stop)
    source = session_type(config, stop, log)
    if not source.load_templates():
        return
    # One machine per independent worker. Bound CPU-heavy cv2 work only;
    # USB latency and delayed confirmation must not hold the other phones.
    slots = threading.BoundedSemaphore(2 if config['economy'] else 4)
    devices = bridge.devices()

    def worker(index, target):
        serial = target.serial
        try:
            target.check_link(devices)
            if stop.wait(min(index * .08, 1.0)):
                return
            session = session_type(config, stop, log)
            session.images = source.images
            session.match_slots = slots
            if not session.is_text:
                session.matchers[serial] = Matcher(session.images, config['reference'],
                                                   config['adaptive'], config['economy'], config['precise'],
                                                   correct=config.get('correct',False),
                                                   advisor=config.get('advisor'),target=serial)
            status(serial, '预览中' if config['preview'] else '运行中')
            log(f'[{target.name}] 已启动 · {target.package}')
            while not stop.is_set():
                started = time.monotonic()
                _scan(bridge, target, session)
                elapsed = time.monotonic() - started
                period = max(config['scan_interval'], .6 if config['economy'] else .25)
                stop.wait(max(.08, period-elapsed, elapsed*.55 if config['economy'] else 0))
        except Exception as exc:
            if not stop.is_set():
                status(serial, '已中止')
                log(f'[{target.name}] 仅此设备停止：{exc}')
        finally:
            if stop.is_set():
                status(serial, '已停止')

    jobs = []
    try:
        for i, target in enumerate(targets.values()):
            if stop.is_set():
                break
            job = threading.Thread(target=worker, args=(i, target), name=f'phone-{i}', daemon=True)
            job.start()
            jobs.append(job)
    except Exception:
        stop.set()
        raise
    finally:
        for job in jobs:
            job.join()
