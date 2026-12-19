"""Device-scoped ADB client. No server shutdown, disk screenshots or default target."""
import os
import re
import struct
import subprocess
import threading
import time
from dataclasses import dataclass
from operator import index
from pathlib import Path

import cv2
import numpy as np


class AdbError(RuntimeError):
    pass


@dataclass(frozen=True)
class Device:
    serial: str
    state: str
    model: str = ''
    transport: str = ''


def resolve_adb(app_dir: str, chosen: str = '') -> str:
    """Search only explicit absolute locations; do not let Windows prepend the CWD."""
    try:
        if chosen:
            candidates = [Path(chosen)]
        else:
            app = Path(app_dir)
            candidates = [app / 'platform-tools' / 'adb.exe', app / 'adb.exe']
            for key in ('ANDROID_HOME', 'ANDROID_SDK_ROOT'):
                if os.environ.get(key):
                    candidates.append(Path(os.environ[key]) / 'platform-tools' / 'adb.exe')
            if os.environ.get('LOCALAPPDATA'):
                candidates.append(Path(os.environ['LOCALAPPDATA']) / 'Android' / 'Sdk'
                                  / 'platform-tools' / 'adb.exe')
            for part in os.get_exec_path():
                base = Path(part.strip('"'))
                if base.is_absolute() and base.resolve() != Path.cwd().resolve():
                    candidates.append(base / 'adb.exe')
        for file in candidates:
            if file.is_absolute() and file.name.lower() == 'adb.exe' and file.is_file():
                resolved = file.resolve(strict=True)
                if resolved.name.lower() == 'adb.exe':
                    return str(resolved)
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        raise AdbError(f'检查 adb.exe 路径失败：{exc}') from exc
    if chosen:
        raise AdbError('指定的 adb.exe 无效，请重新选择完整路径。')
    raise AdbError('未找到 adb.exe，请选择 Android SDK 或 QtScrcpy 目录内的 adb.exe。')


def _serial(value):
    # Includes TCP/IP, mDNS, IPv6 and emulator serials. Never use an implicit device.
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_\[][\w.:%\[\]-]{0,254}', value, re.ASCII):
        raise AdbError('ADB 设备序列号无效，请检查连接后重新刷新。')
    return value


def _devices(data):
    rows = [line.strip() for line in data.splitlines() if line.strip()]
    if not rows or rows[0] != 'List of devices attached':
        raise AdbError('ADB 设备列表格式异常，请检查 adb.exe 版本。')
    found = {}
    for row in rows[1:]:
        fields = row.split()
        if len(fields) < 2:
            raise AdbError('ADB 设备信息不完整，请重新刷新。')
        serial = _serial(fields[0])
        if serial in found:
            raise AdbError(f'序列号重复（{serial}），无法区分设备，未绑定。')
        meta = dict(field.split(':', 1) for field in fields[2:] if ':' in field)
        found[serial] = Device(serial, fields[1], meta.get('model', ''), meta.get('transport_id', ''))
    return list(found.values())


def _error_message(detail):
    text = ' '.join(detail.split())[:220]
    low = text.lower()
    if 'unauthorized' in low:
        return '手机未授权，请解锁并确认 USB 调试授权。'
    if 'offline' in low or 'not found' in low or 'closed' in low or 'no devices' in low:
        return f'设备离线或连接已断开，请重新连接并刷新（{text}）。'
    if 'inject_events' in low or 'securityexception' in low or 'permission denied' in low:
        return f'设备拒绝 ADB 操作，请检查手机的调试权限（{text}）。'
    return f'ADB 操作失败：{text}'


class Bridge:
    def __init__(self, exe: str, stop: threading.Event):
        if not exe:
            raise AdbError('请先选择 adb.exe。')
        self.exe = resolve_adb('', exe)
        self.stop = stop

    def _run(self, *args, timeout=6.0):
        # communicate drains BOTH pipes concurrently (PNG may exceed the OS pipe
        # buffer). Kill only the child client, never another worker's ADB server.
        if self.stop.is_set():
            raise AdbError('ADB 操作已取消。')
        deadline = time.monotonic() + timeout
        try:
            with subprocess.Popen(
                [self.exe, *args], cwd=os.path.dirname(self.exe), shell=False,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            ) as process:
                try:
                    while True:
                        if self.stop.is_set():
                            raise AdbError('ADB 操作已取消。')
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise AdbError('ADB 操作超时，请检查手机连接。')
                        try:
                            out, err = process.communicate(timeout=min(0.10, remaining))
                            break
                        except subprocess.TimeoutExpired:
                            continue
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.communicate()
                code = process.returncode
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise AdbError(f'无法执行 adb.exe：{exc}') from exc
        if self.stop.is_set():
            raise AdbError('ADB 操作已取消。')
        # A first invocation often launches the daemon and reports it on stderr.
        detail = ' '.join(line for line in err.decode('utf-8', 'replace').splitlines()
                          if not line.strip().startswith(('* daemon ', '* server not running',
                                                         'adb server version ')))
        if code or detail.strip():
            raise AdbError(_error_message(detail or out[:300].decode('utf-8', 'replace')
                                          or f'退出码 {code}'))
        return out

    def devices(self) -> list[Device]:
        return _devices(self._run('devices', '-l', timeout=10).decode('utf-8', 'replace'))

    def frame(self, serial: str) -> np.ndarray:
        data = self._run('-s', _serial(serial), 'exec-out', 'screencap', '-p', timeout=10)
        # Fail closed on partial transfers and extreme dimensions before decoding.
        if (len(data) < 45 or not data.startswith(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR')
                or not data.endswith(b'\x00\x00\x00\x00IEND\xaeB\x60\x82')):
            raise AdbError('未收到完整的手机截图，请检查连接和屏幕状态。')
        width, height = struct.unpack_from('>II', data, 16)
        if not (0 < width <= 16384 and 0 < height <= 16384 and width * height <= 36_000_000):
            raise AdbError('手机截图尺寸异常。')
        try:
            frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        except cv2.error as exc:
            raise AdbError('无法解码手机截图。') from exc
        if frame is None or frame.shape != (height, width, 3):
            raise AdbError('手机截图无效，未执行点击。')
        return frame

    def foreground(self, serial: str) -> str:
        serial = _serial(serial)
        # Recent Android: per-display focus; older versions: window manager.
        # Never fall back to a resumed activity behind a dialog or lock screen.
        for section in ('displays', 'windows'):
            data = self._run('-s', serial, 'shell', 'dumpsys', 'window', section)
            rows = re.findall(r'(?m)^[ \t]*mCurrentFocus[ \t]*=(.*)$', data.decode('utf-8', 'replace'))
            if not rows:
                continue
            if len(rows) != 1:
                raise AdbError('检测到多个显示焦点，无法唯一确定手机前台应用。')
            match = re.fullmatch(r'Window\{[0-9a-fA-F]+ (?:u\d+ )?([A-Za-z][\w.]*)/[\w.$]+\}',
                                 rows[0].strip(), re.ASCII)
            if match:
                return match.group(1)
            break
        raise AdbError('无法确认手机前台应用，请解锁、关闭弹窗并保持游戏在前台。')

    def tap(self, serial: str, x: int, y: int) -> None:
        try:
            x, y = index(x), index(y)
        except TypeError as exc:
            raise AdbError('手机点击坐标必须为整数。') from exc
        if not (0 <= x < 16384 and 0 <= y < 16384):
            raise AdbError('手机点击坐标超出范围。')
        out = self._run('-s', _serial(serial), 'shell', 'input', 'tap', str(x), str(y))
        if out.strip():
            # Some vendor builds print a SecurityException but return code 0.
            # No retries: a timeout/error does not prove the tap was not delivered.
            raise AdbError(_error_message(out[:300].decode('utf-8', 'replace')))
