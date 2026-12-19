"""Explicit, in-memory-only visual provider selection. No credentials in JSON."""
import os
import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox
from vision import Endpoint, test_service, check_deepseek_network, DS_HOST, DS_URL, DS_MODEL


UNLIMITED='不限次'


def parse_quota(text):
    value=text.strip()
    if value==UNLIMITED:
        return None
    if not (value.isascii() and value.isdecimal() and len(value)<=9 and int(value)>0):
        raise ValueError('请选择「不限次」或填写正整数（最多 9 位）。')
    return int(value)


class Connections:
    def __init__(self):
        self.active='off'
        self.strategy='scale'
        self.chosen=None
        self.save=True
        self.cap=None
        self.profiles={
            'deepseek':Endpoint('compatible',DS_URL,DS_MODEL),
            'ollama':Endpoint('ollama','http://127.0.0.1:11434','',''),
            'compatible':Endpoint('compatible','https://api.openai.com/v1','',''),
        }

    def current(self):
        return self.profiles.get(self.active)

    def caption(self):
        if self.current() and self.strategy=='region':
            return 'AI · 自主找图'
        return {'off':'AI 接入 · 关','deepseek':'AI · DeepSeek','ollama':'AI · Ollama','compatible':'AI · 兼容接口'}[self.active]

    def edit(self,root,android,templates=()):
        platform='安卓' if android else '电脑'
        dlg=tk.Toplevel(root)
        dlg.withdraw()
        dlg.title('AI 识别设置  ·  '+platform)
        dlg.transient(root)
        frame=ttk.Frame(dlg,padding=(18,15))
        frame.pack(fill=tk.BOTH,expand=True)
        head=ttk.Frame(frame)
        head.pack(fill=tk.X)
        ttk.Label(head,text=f'{platform}  /  AI 识别设置',style='Title.TLabel').pack(side=tk.LEFT)
        ttk.Label(head,text='仅图片匹配',style='Muted.TLabel').pack(side=tk.RIGHT)
        row=ttk.Frame(frame)
        row.pack(fill=tk.X,pady=(14,8))
        sel=tk.StringVar(dlg,value=self.active)
        draft=self.profiles.copy()
        url,model,key=[tk.StringVar(dlg) for _ in range(3)]
        hint=tk.StringVar(dlg)
        news=tk.StringVar(dlg)
        fields=ttk.Frame(frame)
        fields.pack(fill=tk.X)
        fields.columnconfigure(1,weight=1)
        edits=[]
        for i,(title,var) in enumerate((('接口地址',url),('视觉模型名',model),('API 密钥',key))):
            ttk.Label(fields,text=title).grid(row=i,column=0,sticky='w',padx=(0,12),pady=6)
            ent=ttk.Entry(fields,textvariable=var,width=46,show='*' if i==2 else '')
            ent.grid(row=i,column=1,sticky='ew')
            edits.append(ent)
        ttk.Label(frame,textvariable=hint,wraplength=490,style='Muted.TLabel').pack(anchor='w',pady=(5,12))
        ttk.Separator(frame).pack(fill=tk.X)
        strategy=tk.StringVar(dlg,value=self.strategy)
        line=ttk.Frame(frame)
        line.pack(fill=tk.X,pady=(10,4))
        ttk.Label(line,text='本地未命中时',style='Accent.TLabel').pack(side=tk.LEFT,padx=(0,18))
        auto=[]
        variant=tk.StringVar(dlg)
        targetline=ttk.Frame(frame)
        targetline.pack(fill=tk.X,pady=(3,6))
        ttk.Label(targetline,text='自主查找目标').pack(side=tk.LEFT,padx=(0,12))
        names=['按模板列表轮询 · 每次一张']+[f'{n} · {os.path.basename(p)}' for n,p in enumerate(templates,1)]
        select=ttk.Combobox(targetline,values=names,state='readonly',width=34)
        select.current(templates.index(self.chosen)+1 if self.chosen in templates else 0)
        select.pack(side=tk.LEFT,fill=tk.X,expand=True)
        saving=tk.BooleanVar(dlg,value=self.save)
        quota=tk.StringVar(dlg,value=UNLIMITED if self.cap is None else str(self.cap))
        bar=ttk.Frame(frame)
        bar.pack(fill=tk.X,pady=(0,5))
        economical=ttk.Checkbutton(bar,text='省调用 · 去重与精简图片',variable=saving)
        economical.pack(side=tk.LEFT)
        ttk.Label(bar,text='每轮调用上限').pack(side=tk.LEFT,padx=(18,5))
        ceiling=ttk.Combobox(bar,values=(UNLIMITED,'6','12','30','60','120'),textvariable=quota,width=10)
        ceiling.pack(side=tk.LEFT)
        ttk.Label(bar,text='可填次数').pack(side=tk.LEFT,padx=5)
        def details():
            region=strategy.get()=='region'
            variant.set('接口已关闭，图片仅在本机匹配。' if previous=='off' else '无需近似候选。会发送模板和整个框选区域，AI 定位后复查新画面，点击目标框中心。必须先框选局部。' if region else
                        '仅发送模板与疑似目标附近的局部图。AI 建议模板宽高，仍需本地匹配达到阈值。可在 AI 日志查看前后得分。')
            news.set('')
            select.configure(state='readonly' if region and previous!='off' and not testing else 'disabled')
        for label,val in [('缩放校准','scale'),('AI 自主找图','region')]:
            btn=ttk.Radiobutton(line,text=label,value=val,variable=strategy,command=details)
            btn.pack(side=tk.LEFT,padx=(0,16))
            auto.append(btn)
        ttk.Label(frame,textvariable=variant,wraplength=490,justify='left').pack(anchor='w',pady=(1,4))
        ttk.Label(frame,text='预览也可能发图并计费。至少间隔 10 秒。省调用时，自主找图对未找到目标的相同选区和模板 90 秒内不重发。两端分开，仅本次有效。',wraplength=490,style='Muted.TLabel').pack(anchor='w')
        ttk.Label(frame,textvariable=news,style='Accent.TLabel',wraplength=490).pack(anchor='w',pady=(10,0))
        foot=ttk.Frame(frame)
        foot.pack(fill=tk.X,pady=(10,0))
        results=queue.SimpleQueue()
        testing=False
        timer=None

        def clear_secret(*_):
            # Never carry a provider's credentials over to a different endpoint.
            key.set('')
            news.set('')
        url.trace_add('write',clear_secret)
        model.trace_add('write',lambda *_:news.set(''))
        key.trace_add('write',lambda *_:news.set(''))

        def save_fields():
            if previous=='deepseek':
                draft[previous]=Endpoint('compatible',DS_URL,DS_MODEL,key.get().strip())
            elif previous in draft:
                draft[previous]=Endpoint(previous,url.get().strip(),model.get().strip(),
                                         key.get().strip() if previous=='compatible' else '')

        def change():
            nonlocal previous
            save_fields()
            previous=sel.get()
            ep=draft.get(previous)
            url.set(ep.url if ep else '')
            model.set(ep.model if ep else '')
            key.set(ep.key if ep else '')
            hint.set({'off':'不向视觉服务发送数据。自动缩放和抗畸变仍可独立使用。',
                      'deepseek':'使用 DeepSeek 官方视觉接口。先点「仅测网络」（不带密钥、不发图片），再填密钥测试合成图。网络正常不代表密钥可用。',
                      'ollama':'本机 Ollama 原生 /api/chat。填写本机已下载、支持多图的模型名。若要离线，请勿选云端模型。',
                      'compatible':'支持多图的 Chat Completions 接口。可填完整地址或以 /v1 结尾的基址。远程必须用 HTTPS。修改地址会清空密钥。'}[previous])
            news.set('')
            lock(False)

        def lock(value):
            nonlocal testing
            testing=value
            details()
            for b in auto+[economical,ceiling]:
                b.state(['disabled' if value or previous=='off' else '!disabled'])
            for b in choices+[apply]:
                b.state(['disabled' if value else '!disabled'])
            for i,b in enumerate(edits):
                disabled=(value or previous=='off' or (i==2 and previous=='ollama')
                          or (i!=2 and previous=='deepseek'))
                b.state(['disabled' if disabled else '!disabled'])
            network.state(['disabled' if value or previous!='deepseek' else '!disabled'])
            test.state(['disabled' if value or previous=='off' else '!disabled'])

        def check():
            save_fields()
            ep=draft.get(previous)
            if ep:
                parse_quota(quota.get())
                if ep.route()[1]==DS_HOST and not ep.key:
                    raise ValueError('请填写 DeepSeek API 密钥。仅测试网络无需密钥。')
            return ep

        def submit():
            try:
                ep=check()
            except ValueError as exc:
                news.set(str(exc))
                return
            if ep:
                notice=('本地未命中时会发送模板和整个框选区域。自动点击时，AI 给出的目标框经本地复查后会点击中心。请勿框选隐私或敏感操作。' if strategy.get()=='region' else '缩放校准会传输模板和局部候选。')
                if parse_quota(quota.get()) is None:
                    notice+='\n当前不限次，预览和点击模式都可能持续计费。需要结束时请点「停止」。'
                notice+='\n开启「自动学习并使用」时，复核通过的图标可保存到本机，预览也会学习。可在「学习库」中关闭或删除。'
                if not messagebox.askokcancel('启用 AI 识别设置',
                    notice+'\n包括只识别预览。服务地址：\n'+ep.url+
                    '\n\n请确认服务可信、允许传输且接受可能的费用。',parent=dlg):
                    return
            self.profiles=draft.copy()
            self.active=previous
            self.strategy=strategy.get()
            if ep:
                self.save=saving.get()
                self.cap=parse_quota(quota.get())
            idx=select.current()
            self.chosen=templates[idx-1] if idx>0 else None
            dlg.destroy()

        def poll():
            nonlocal timer
            try:
                msg=results.get_nowait()
            except queue.Empty:
                timer=dlg.after(100,poll)
                return
            timer=None
            lock(False)
            news.set(msg)

        def probe(network_only=False):
            nonlocal timer
            try:
                if network_only and previous!='deepseek':
                    return
                ep=draft['deepseek'] if network_only else check()
            except ValueError as exc:
                news.set(str(exc))
                return
            if not ep or testing:
                return
            region=strategy.get()=='region'
            lock(True)
            news.set('正在直连 DeepSeek，不带密钥、不发图片…' if network_only else '测试中：只发送两张合成 TEST 标记，不截取游戏画面…')
            def run():
                try:
                    if network_only:
                        results.put(check_deepseek_network())
                        return
                    r=test_service(ep,True) if region else test_service(ep)
                    if r and region:
                        (x,y,w,h),confidence=r
                        if abs(x+w/2-71)>22 or abs(y+h/2-25)>12:
                            results.put('已连接，但 TEST 定位偏差较大，建议换用更擅长定位的模型。')
                            return
                    results.put(('连接测试通过，已收到有效定位框。' if region else '连接测试通过，已收到有效的缩放建议。') if r else
                                '接口已响应，但模型未确认测试目标。请核对视觉能力。')
                except Exception as exc:
                    results.put('测试失败：'+str(exc))
            threading.Thread(target=run,daemon=True,name='test-vision').start()
            timer=dlg.after(90,poll)

        choices=[]
        for label,name in (('关闭','off'),('本机 Ollama','ollama'),('DeepSeek','deepseek'),('OpenAI 兼容接口','compatible')):
            b=ttk.Radiobutton(row,text=label,variable=sel,value=name,command=change)
            b.pack(side=tk.LEFT,padx=(0,15))
            choices.append(b)
        network=ttk.Button(foot,text='仅测网络',command=lambda:probe(True))
        network.pack(side=tk.LEFT,padx=(0,6))
        test=ttk.Button(foot,text='测试连接（合成图）',command=probe)
        test.pack(side=tk.LEFT)
        apply=ttk.Button(foot,text='应用本次设置',style='Go.TButton',command=submit)
        apply.pack(side=tk.RIGHT)
        ttk.Button(foot,text='取消',command=dlg.destroy).pack(side=tk.RIGHT,padx=8)
        dlg.bind('<Escape>',lambda _:dlg.destroy())
        # Do not copy initially empty entry fields over the active settings.
        previous='off'
        change()
        try:
            dlg.update_idletasks()
            x=max(0,root.winfo_rootx()+(root.winfo_width()-dlg.winfo_reqwidth())//2)
            y=max(0,root.winfo_rooty()+(root.winfo_height()-dlg.winfo_reqheight())//2)
            dlg.geometry(f'+{x}+{y}')
            dlg.deiconify()
            dlg.grab_set()
            root.wait_window(dlg)
        finally:
            if timer is not None:
                root.after_cancel(timer)
