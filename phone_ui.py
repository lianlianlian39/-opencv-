"""Device list, explicit foreground binding and an in-memory crop workflow."""
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

from adb_bridge import Bridge, resolve_adb, AdbError
from phone_runner import bind_targets, preview_frame
from phone_preview import pick_phone_region


class PhonePanel:
    def __init__(self, app, parent, app_dir, folder, row, button, listing):
        self.app, self.frame = app, parent
        self.app_dir, self.folder = app_dir, folder
        self.available, self.bound, self.states = [], [], {}
        self.path = ''
        self.verified_path = ''
        self.adb_text = tk.StringVar(value='可选 QtScrcpy 自带的 adb.exe')
        line = row(parent, 0)
        button(line, '选择 ADB', self.choose)
        ttk.Label(line, textvariable=self.adb_text, style='Muted.TLabel', width=33).pack(side=tk.LEFT)
        self.devices = listing(parent, 3)
        line = row(parent)
        button(line, '刷新设备', self.refresh)
        button(line, '选中在线', self.select_all)
        button(line, '绑定前台应用', self.bind, True)
        self.targets = listing(parent, 3)
        line = row(parent)
        button(line, '解绑所选', self.unbind)
        ttk.Label(line, text='上方为已绑定手机 · 可选一台取图', style='Muted.TLabel').pack(side=tk.LEFT)

    def show_path(self):
        if self.path:
            self.adb_text.set('…' + self.path[-31:] if len(self.path) > 32 else self.path)
        else:
            self.adb_text.set('可选 QtScrcpy 自带的 adb.exe')

    def choose(self):
        # Offer a convenient folder, but never silently execute files found in Downloads.
        folder = Path(self.path).parent if self.path else Path.home()/'Downloads'
        if not self.path and folder.is_dir():
            candidates = sorted(folder.glob('QtScrcpy*/QtScrcpy*/adb.exe'))
            if candidates:
                folder = candidates[-1].parent
        chosen = filedialog.askopenfilename(title='选择可信的 QtScrcpy 或 platform-tools 中的 adb.exe',
                                            initialdir=str(folder), initialfile='adb.exe',
                                            filetypes=[('Android 调试桥', 'adb.exe')])
        if not chosen:
            return
        try:
            exe = resolve_adb(self.app_dir, chosen)
        except AdbError as exc:
            messagebox.showerror('检查 ADB', str(exc))
            return
        if exe != self.path:
            self.clear()
        self.path = self.verified_path = exe
        self.show_path()
        self.app._log('ADB：' + exe)

    def clear(self):
        self.bound, self.available, self.states = [], [], {}
        self.devices.delete(0, tk.END)
        self.relist()

    def refresh(self):
        try:
            path = resolve_adb(self.app_dir, self.path)
        except AdbError as exc:
            self.app._log(str(exc))
            self.choose()
            if not self.path or self.verified_path != self.path:
                return
            path = self.path
        if self.verified_path != path:
            if not messagebox.askokcancel('确认 ADB 路径', '仅使用可信来源的 adb.exe：\n\n'+path+'\n\n是否使用它列出设备？'):
                return
        self.path = self.verified_path = path
        self.show_path()
        self.app._log('正在读取 ADB 设备列表，不会截图或点击。')
        self.app.background('刷新设备', lambda stop: Bridge(path, stop).devices(), self.populate)

    def populate(self, devices):
        self.available = devices
        self.devices.delete(0, tk.END)
        for d in devices:
            state = {'device': '在线', 'unauthorized': '未授权', 'offline': '离线'}.get(d.state, d.state)
            self.devices.insert(tk.END, f'{state}  ·  {d.model or "Android"}  |  {d.serial}')
        live = {d for d in devices if d.state == 'device'}
        self.bound = [t for t in self.bound if t.device in live]
        self.relist()
        self.app._log(f'在线 {len(live)} / {len(devices)} 台。请先打开游戏，选中设备后点「绑定前台应用」。'
                      if live else '没有可用手机。请检查 USB 调试、数据线与手机端授权，再刷新。')

    def select_all(self):
        self.devices.selection_clear(0, tk.END)
        for i, device in enumerate(self.available):
            if device.state == 'device':
                self.devices.selection_set(i)

    def bind(self):
        selected = [self.available[i] for i in self.devices.curselection()
                    if self.available[i].state == 'device']
        if not selected:
            messagebox.showinfo('绑定手机', '请先刷新，选中在线且已打开游戏的手机。可按 Ctrl 多选。')
            return
        path = self.verified_path
        self.app.background('读取前台应用', lambda stop: bind_targets(Bridge(path, stop), selected), self.confirm)

    def confirm(self, result):
        ready, skipped = result
        for line in skipped:
            self.app._log(line)
        if not ready:
            self.app._log('没有新的可用绑定，请检查手机前台与连接。')
            return
        names = '\n'.join(t.name+'  →  '+t.package for t in ready)
        if not messagebox.askokcancel('核对手机和游戏包名',
                '请确认已打开目标游戏，同一手机勿同时选 USB 与无线。\n切换应用或断线时，该手机会停止。\n\n'+names):
            return
        merged = {t.serial:t for t in self.bound}
        for t in ready:
            merged[t.serial] = t
            self.states.pop(t.serial, None)
        self.bound = list(merged.values())
        self.relist()
        step = '点「新增规则」设置文字和落点' if self.app.kind.get()=='text' else '用「手机截图 / 框选」另存按钮模板'
        self.app._log(f'已绑定 {len(self.bound)} 台。先{step}，再「只识别，不点击」。')

    def relist(self):
        self.targets.delete(0, tk.END)
        for t in self.bound:
            state = self.states.get(t.serial, '已绑定')
            self.targets.insert(tk.END, f'{state}  ·  {t.serial}  |  {t.package}')
        self.app._summary()

    def unbind(self):
        remove = set(self.targets.curselection())
        self.bound = [t for i, t in enumerate(self.bound) if i not in remove]
        self.relist()

    def picture(self, size_only=False):
        if not self.bound:
            messagebox.showinfo('手机截图', '先在手机上打开游戏，然后刷新设备并绑定前台应用。')
            return
        indices = self.targets.curselection()
        target = self.bound[indices[0] if indices else 0]
        path = self.verified_path

        def done(image):
            h, w = image.shape[:2]

            def apply_size():
                self.app.base_w.set(str(w))
                self.app.base_h.set(str(h))
                self.app._log(f'安卓模板参考尺寸：{w} × {h}。')

            if size_only:
                apply_size()
                return

            def add(file):
                if not self.app.templates:
                    apply_size()
                self.app.add_paths([file])
                self.app._log('安卓模板已加入：' + Path(file).name + '。请保存当前配置。')

            self.folder.mkdir(exist_ok=True)
            region = pick_phone_region(self.app.root, image, target.name, self.app.region,
                                       folder=self.folder, on_saved=add)
            if region is not None:
                self.app.mode, self.app.region = 'relative', region
                self.app._describe_region()
                self.app._log('已按屏幕比例应用于全部绑定手机，电脑范围不变。')

        self.app.background('读取手机截图', lambda stop: preview_frame(Bridge(path, stop), target), done)
