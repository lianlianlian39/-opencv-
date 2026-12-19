"""In-memory provider accounting and negative-only scene reuse; no cached input coordinates."""
import threading
import cv2
import numpy as np


def count(n):
    return n if type(n) is int and 0<=n<=10**10 else None


class UsageMeter:
    def __init__(self):
        self.lock=threading.Lock()
        self.reported=0
        self.total=0
        self.unreported=0

    def record(self,data,log,tag):
        usage=data.get('usage') if isinstance(data,dict) else None
        if isinstance(usage,dict):
            first=count(usage.get('prompt_tokens'))
            last=count(usage.get('completion_tokens'))
            total=count(usage.get('total_tokens'))
            cached=count(usage.get('prompt_cache_hit_tokens'))
            details=usage.get('prompt_tokens_details')
            if cached is None and isinstance(details,dict):
                cached=count(details.get('cached_tokens'))
        else:
            usage=data if isinstance(data,dict) else {}
            first=count(usage.get('prompt_eval_count'))
            last=count(usage.get('eval_count'))
            total=cached=None
        if total is None and None not in (first,last):
            total=first+last
        with self.lock:
            if total is None:
                self.unreported+=1
                message='接口未返回完整用量，不估算，不按 0 计。'
            else:
                self.reported+=1
                self.total+=total
                detail=f'输入 {first if first is not None else "—"}，输出 {last if last is not None else "—"}'
                if cached is not None and cached>0:
                    detail+=f'，其中缓存命中 {cached}'
                message=f'{detail}，本次 {total}，本轮已报告合计 {self.total}。'
        log(f'{tag} Token · {message}')

    def summary(self):
        with self.lock:
            return (f'已报用量 {self.total} Token（{self.reported} 次返回）' if self.reported
                    else '暂无已报告的 Token 用量')+'，不含未上报请求。'


def signature(frame):
    h,w=frame.shape[:2]
    ratio=min(1.,320/max(w,h))
    return cv2.resize(frame,(max(1,round(w*ratio)),max(1,round(h*ratio))),interpolation=cv2.INTER_AREA)


class NegativeScenes:
    """In-memory only. Caller holds the session lock. Never return a positive match."""
    def __init__(self):
        self.images={}

    def remember(self,token,now,sig):
        # The same key may never be revisited on long runs with changing
        # resolutions. Do not keep expired thumbnails until the run stops.
        for key,(at,_) in list(self.images.items()):
            if now-at>=90:
                self.images.pop(key,None)
        self.images[token]=now,sig

    def same(self,token,now,sig):
        item=self.images.get(token)
        if item is None:
            return False
        at,prev=item
        if now-at>=90 or sig.shape!=prev.shape:
            self.images.pop(token,None)
            return False
        # Check small patches, not just a global mean that could hide a new icon.
        delta=cv2.absdiff(prev,sig)
        if np.max(delta)<=3:
            return True
        if max(cv2.mean(delta)[:3])>2.5:
            return False
        cells=cv2.boxFilter(delta,cv2.CV_32F,(3,3))
        return float(np.max(cells))<9.
