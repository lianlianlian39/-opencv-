"""Private, local AI-confirmed icon crops. No saved click positions or scene images."""
from __future__ import annotations

import base64
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
import hashlib
import math
import os
import re
import struct
import tempfile
import threading

import cv2
import numpy as np

from region_ai import unchanged, similarity
from small_guard import competition

MODES = {'auto':'自动学习并使用', 'read':'仅读取已有模板', 'off':'关闭学习库'}
SOURCE = {'find':'自主找图', 'scale':'缩放校准', 'panel':'校准 · 按钮'}
PATTERN = re.compile(r'(\d{2,5})x(\d{2,5})_([0-9a-f]{32})_(find|scale|panel)_([0-9a-f]{24})\.png')
MAX_SIZES = 12


def folder(base,android):
    return Path(base).resolve()/('learned_android' if android else 'learned_pc')


def identity(image):
    # Bind to the actual content, not a window handle, path, template name or device.
    h=hashlib.sha256(struct.pack('>II',*image.shape[:2]))
    h.update(np.ascontiguousarray(image))
    return h.hexdigest()[:32]


def valid_root(root):
    return not (root.is_symlink() or getattr(os.path,'isjunction',lambda p:False)(root)) and root.resolve()==root


def stamp(root,prefix,png):
    return hashlib.sha256((root.name+'/'+prefix).encode('ascii')+png).hexdigest()[:24]


@dataclass(frozen=True)
class Entry:
    path: Path
    size: tuple
    source_id: str
    kind: str

    def read(self):
        if not valid_root(self.path.parent) or self.path.is_symlink() or self.path.stat().st_size>262144:
            raise ValueError('文件大小或位置异常')
        data=self.path.read_bytes()
        prefix,digest=self.path.stem.rsplit('_',1)
        if (stamp(self.path.parent,prefix,data)!=digest or len(data)<33 or
                not data.startswith(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR')):
            raise ValueError('文件完整性检查未通过')
        w,h=struct.unpack('>II',data[16:24])
        if not (5<=min(w,h) and max(w,h)<=256 and w*h>=50 and
                w<=self.size[0] and h<=self.size[1]):
            raise ValueError('图标尺寸不合适')
        image=cv2.imdecode(np.frombuffer(data,np.uint8),cv2.IMREAD_COLOR)
        if image is None or image.shape[:2]!=(h,w) or cv2.meanStdDev(image)[1].max()<4:
            raise ValueError('图标无效')
        return image


def list_entries(root):
    if not valid_root(root):
        raise ValueError('学习目录不能使用链接或目录联接')
    if not root.exists():
        return []
    rows=[]
    for p in sorted(root.glob('*.png')):
        match=PATTERN.fullmatch(p.name)
        if not match or p.is_symlink() or not p.is_file():
            continue
        w,h,key,kind,_=match.groups()
        if min(int(w),int(h))>=32 and max(int(w),int(h))<=32768:
            rows.append(Entry(p,(int(w),int(h)),key,kind))
    return rows


@dataclass
class Candidate:
    entry: Entry
    color: np.ndarray
    gray: np.ndarray
    exact: bool

    def confirm(self,patch,threshold):
        if patch is None or patch.shape!=self.color.shape or not unchanged(self.color,patch):
            return False
        q=float(cv2.matchTemplate(patch,self.color,cv2.TM_CCOEFF_NORMED)[0,0])
        return q>=max(threshold,.93 if self.exact else .95)

    def search(self,frame,pyramid,threshold):
        h,w=self.color.shape[:2]
        if h>frame.shape[0] or w>frame.shape[1]:
            return None
        if 1 not in pyramid:
            pyramid[1]=cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY)
        if cv2.meanStdDev(self.gray)[1].max()<2:
            haystack,needle=frame,self.color
        else:
            haystack,needle=pyramid[1],self.gray
        scores=cv2.matchTemplate(haystack,needle,cv2.TM_CCOEFF_NORMED)
        for _ in range(2):
            _,approx,_,(a,b)=cv2.minMaxLoc(scores)
            if approx<.70:
                break
            patch=frame[b:b+h,a:a+w]
            if self.confirm(patch,threshold):
                q=float(cv2.matchTemplate(patch,self.color,cv2.TM_CCOEFF_NORMED)[0,0])
                return a+w//2,b+h//2,q
            scores[max(0,b-h//3):b+h//3+1,max(0,a-w//3):a+w//3+1]=-1
        return None


class LearnedTemplates:
    """One per run. Shared by Android workers; candidates contain no target state."""
    def __init__(self,base,android,mode,log):
        self.root=folder(base,android)
        self.mode=mode
        self.log=log
        self.lock=threading.RLock()
        self.keys={}
        self.rows={}
        self.cache=OrderedDict()
        self.blocked=set()
        self.platform='安卓' if android else '电脑'

    def bind(self,images):
        with self.lock:
            self.cache.clear()
            self.rows.clear()
            self.keys={name:identity(img) for name,img in images.items()}
            active=set(self.keys.values())
            try:
                for entry in list_entries(self.root):
                    if entry.source_id in active:
                        self.rows.setdefault(entry.source_id,{})[entry.size]=entry
            except (OSError,ValueError) as exc:
                self.log(f'[AI 学习库] 读取失败，继续用原模板：{exc}')
                self.mode='off'
            self.log(f'[AI 学习库][{self.platform}] {MODES[self.mode]} · 关联 {sum(map(len,self.rows.values()))} 个尺寸样本 · {self.root.name}')

    def wants(self,key,size):
        with self.lock:
            uid=self.keys.get(key)
            known=self.rows.get(uid,{})
            return (self.mode=='auto' and uid is not None and size not in known
                    and len(known)<MAX_SIZES and (uid,size) not in self.blocked)

    def candidate(self,key,size,adaptive):
        """Try one sample only: exact first, otherwise nearest compatible viewport."""
        if self.mode=='off':
            return None
        with self.lock:
            rows=self.rows.get(self.keys.get(key))
            if not rows:
                return None
            entry=rows.get(size)
            if not entry and adaptive:
                near=[]
                for old,item in rows.items():
                    rx,ry=size[0]/old[0],size[1]/old[1]
                    if ((size[0]>=size[1])==(old[0]>=old[1]) and
                            .5<=min(rx,ry) and max(rx,ry)<=2 and .8<=rx/ry<=1.25):
                        near.append((abs(math.log(rx))+abs(math.log(ry)),old,item))
                if near:
                    entry=min(near)[2]
            if not entry:
                return None
            ident=(entry,size)
            if ident in self.cache:
                self.cache.move_to_end(ident)
                return self.cache[ident]
            try:
                im=entry.read()
                exact=entry.size==size
                if not exact:
                    h,w=im.shape[:2]
                    u=round(w*size[0]/entry.size[0])
                    v=round(h*size[1]/entry.size[1])
                    if min(u,v)<6 or u*v<64 or max(u,v)>320:
                        return None
                    if entry.kind!='panel' and (min(u,v)<9 or u*v<100):
                        return None
                    im=cv2.resize(im,(u,v),interpolation=cv2.INTER_AREA if u<w or v<h else cv2.INTER_LINEAR)
                if cv2.meanStdDev(im)[1].max()<4:
                    return None
                candidate=Candidate(entry,im,cv2.cvtColor(im,cv2.COLOR_BGR2GRAY),exact)
                self.cache[ident]=candidate
                while len(self.cache)>40:
                    self.cache.popitem(last=False)
                return candidate
            except (OSError,ValueError,cv2.error) as exc:
                rows.pop(entry.size,None)
                self.log(f'[AI 学习库] 忽略不可用样本：{exc}，继续原模板。')
                return None

    def learn(self,key,original,size,kind,frame,xy,initial,fresh,confidence=None):
        if not self.wants(key,size):
            return False
        h,w=initial.shape[:2]
        tag=f'[AI 学习库][{self.platform}][{Path(key).name}][{size[0]}×{size[1]}]'
        # A separate, stricter admission gate. Never train recursively on a cache hit.
        if (kind not in SOURCE or max(w,h)>256 or min(w,h)<5 or w*h<50
                or w*h>=frame.shape[0]*frame.shape[1] or min(size)<32
                or (kind!='panel' and (min(w,h)<9 or w*h<100))):
            self.log(tag+' 区域过大或细节过少，未学习。')
            return False
        if (not unchanged(initial,fresh) or cv2.meanStdDev(fresh)[1].max()<4
                or similarity(original,fresh)<(.55 if kind=='find' else .70) or
                (kind=='find' and (confidence is None or confidence<.95))):
            self.log(tag+' 图案变化、置信度或外观证据不足，未学习。')
            return False
        if competition(frame,initial,xy,1.,large=True):
            self.log(tag+' 未确认唯一位置，请缩小选区。本次未学习。')
            return False
        uid=self.keys[key]
        with self.lock:
            if not self.wants(key,size):
                return False
            temp=None
            try:
                if not valid_root(self.root):
                    raise ValueError('拒绝写入重定向目录')
                self.root.mkdir(exist_ok=True)
                if not valid_root(self.root):
                    raise ValueError('学习目录不可用')
                ok,encoded=cv2.imencode('.png',fresh)
                if not ok:
                    raise ValueError('无法生成 PNG')
                png=encoded.tobytes()
                prefix=f'{size[0]}x{size[1]}_{uid}_{kind}'
                filename=prefix+'_'+stamp(self.root,prefix,png)+'.png'
                dest=self.root/filename
                with tempfile.NamedTemporaryFile(dir=self.root,suffix='.part',delete=False) as out:
                    temp=Path(out.name)
                    out.write(png)
                os.replace(temp,dest)
                temp=None
                entry=Entry(dest,size,uid,kind)
                if not np.array_equal(entry.read(),fresh):
                    raise ValueError('学习文件复读不一致')
                self.rows.setdefault(uid,{})[size]=entry
                count=len(self.rows[uid])
                self.log(f'{tag} {SOURCE[kind]}复核通过，已保存图标 {w}×{h}（{count}/{MAX_SIZES}），下次优先本地匹配。')
                if count==MAX_SIZES:
                    self.log(tag+' 尺寸数量已达上限，可在学习库中移除不再使用的样本。')
                return True
            except (OSError,ValueError,cv2.error) as exc:
                self.blocked.add((uid,size))
                self.log(f'{tag} 存储失败，本轮不重试：{exc}')
                return False
            finally:
                if temp:
                    try:temp.unlink(missing_ok=True)
                    except OSError:pass


def edit_library(app):
    """Manage only this platform. Changes to original template files are not allowed."""
    import tkinter as tk
    from tkinter import ttk,messagebox
    from matching import load_image
    android=app.android
    root=folder(app.app_dir,android)
    dlg=tk.Toplevel(app.root)
    dlg.title('学习库 · '+('安卓' if android else '电脑'))
    dlg.transient(app.root)
    dlg.resizable(True,False)
    page=ttk.Frame(dlg,padding=16)
    page.pack(fill='both',expand=True)
    ttk.Label(page,text=('安卓' if android else '电脑')+'  /  本地学习库',style='Title.TLabel').pack(anchor='w')
    variable=tk.StringVar(dlg,value=app.learning.get())
    line=ttk.Frame(page)
    line.pack(fill='x',pady=(10,6))
    for code,label in MODES.items():
        ttk.Radiobutton(line,text=label,value=code,variable=variable).pack(side='left',padx=(0,15))
    ttk.Label(page,text='自动学习时，预览和点击都会保存通过复核的图标。优先匹配同尺寸；开启自动缩放后，也会尝试相近尺寸。每张原图最多保留 12 种尺寸。',wraplength=585,justify='left').pack(anchor='w')
    ttk.Label(page,text='存放位置：程序所在目录 → '+root.name+'　·　请勿随分享包发送',wraplength=585,style='Muted.TLabel').pack(anchor='w',pady=(6,10))
    names={}
    for item in app.templates:
        try:names[identity(load_image(item['path']))]=Path(item['path']).name
        except (ValueError,OSError,cv2.error):pass
    body=ttk.Frame(page)
    body.pack(fill='both',expand=True)
    columns=('name','size','kind')
    table=ttk.Treeview(body,columns=columns,show='headings',height=8,selectmode='browse')
    for field,label,width in zip(columns,('原模板','画面尺寸','来源'),(158,108,112)):
        table.heading(field,text=label)
        table.column(field,width=width,minwidth=74)
    table.pack(side='left',fill='both',expand=True)
    bar=ttk.Scrollbar(body,command=table.yview)
    bar.pack(side='left',fill='y')
    table.configure(yscrollcommand=bar.set)
    canvas=tk.Canvas(body,width=166,height=170,bg='#203641',highlightthickness=0)
    canvas.pack(side='right',fill='both',padx=(10,0))
    rows={}
    info=tk.StringVar(dlg)
    def preview(*args):
        canvas.delete('all')
        selected=table.selection()
        if not selected:
            canvas.create_text(83,82,text='暂无选中样本',fill='#e2edef')
            return
        row=rows[selected[0]]
        try:
            im=row.read()
            h,w=im.shape[:2]
            ratio=min(4,145/max(w,h))
            scaled=cv2.resize(im,(max(1,round(w*ratio)),max(1,round(h*ratio))),interpolation=cv2.INTER_NEAREST)
            encoded=base64.b64encode(cv2.imencode('.png',scaled)[1].tobytes())
            canvas.preview=tk.PhotoImage(master=dlg,data=encoded)
            canvas.create_image(83,78,image=canvas.preview)
            canvas.create_text(83,166,text=f'{w} × {h} 像素',fill='#e2edef')
        except (OSError,ValueError,cv2.error,tk.TclError):
            canvas.create_text(83,82,text='无效文件 · 不使用',fill='#ffba99')
    def refresh():
        table.delete(*table.get_children())
        rows.clear()
        try:
            for row in list_entries(root):
                name=names.get(row.source_id,'未关联 · '+row.source_id[:6])
                key=table.insert('',tk.END,values=(name,'%d×%d'%row.size,SOURCE[row.kind]))
                rows[key]=row
            info.set(f'共 {len(rows)} 个图标。未关联的样本不会参与匹配。')
        except (OSError,ValueError) as exc:
            info.set(f'学习库不可用：{exc}')
        if rows:table.selection_set(next(iter(rows)))
        preview()
    def remove():
        sel=table.selection()
        if not sel:
            return
        rec=rows[sel[0]]
        if not messagebox.askokcancel('删除学习样本','只删除所选学习图标，不会删除原模板。确认删除？',parent=dlg):
            return
        try:
            if not valid_root(root) or rec.path.parent!=root or rec.path.is_symlink():
                raise ValueError('目录或文件位置已改变')
            rec.path.unlink()
            refresh()
        except (OSError,ValueError) as exc:
            messagebox.showerror('未删除',str(exc),parent=dlg)
    def apply():
        app.learning.set(variable.get())
        app._log('[AI 学习库] '+MODES[app.learning.get()]+'。如需记住选项请点「保存本模式」。')
        dlg.destroy()
    table.bind('<<TreeviewSelect>>',preview)
    ttk.Label(page,textvariable=info,style='Muted.TLabel').pack(anchor='w',pady=9)
    foot=ttk.Frame(page)
    foot.pack(fill='x')
    ttk.Button(foot,text='删除所选样本',command=remove).pack(side='left')
    ttk.Button(foot,text='应用',style='Go.TButton',command=apply).pack(side='right')
    ttk.Button(foot,text='取消',command=dlg.destroy).pack(side='right',padx=6)
    refresh()
    dlg.grab_set()
    app.root.wait_window(dlg)
