"""Local safety gate. A search result is not permission to click."""
import time

import cv2
import numpy as np

from region_ai import unchanged
from buttons import gold_mask


DEFAULT_SMALL_THRESHOLD = 0.91
MIN_SMALL_THRESHOLD, MAX_SMALL_THRESHOLD = 0.60, 0.99


def parse_small_threshold(value):
    # Same range as the regular image slider. Never turn a broken profile
    # into a lower threshold by silently clamping it to the minimum.
    try:
        floor = float(value)
        if MIN_SMALL_THRESHOLD <= floor <= MAX_SMALL_THRESHOLD and round(floor, 2) == floor:
            return floor
    except (ValueError, TypeError, OverflowError):
        pass
    raise ValueError('小目标得分请填写 0.60～0.99，最多两位小数。')


def small_required(threshold, small_threshold):
    # The ordinary match threshold remains a prerequisite.
    return max(threshold, small_threshold)


def risky(size,ref,w,h):
    return (min(w,h)<=16 or w*h<320 or min(size)<300 or
            (ref and min(size[0]/ref[0], size[1]/ref[1])<=.60))


def appearance(patch,ref):
    if patch.shape!=ref.shape or min(cv2.meanStdDev(im)[1].max() for im in (patch,ref))<3:
        return -1.
    return float(cv2.matchTemplate(patch,ref,cv2.TM_CCOEFF_NORMED)[0,0])


def competition(frame,reference,xy,raw,*,large=False):
    """Veto similar or stronger peaks away from the chosen center."""
    x,y=xy
    fh,fw=frame.shape[:2]
    h,w=reference.shape[:2]
    # Very large frames/ROIs: request a tighter region instead of adding full
    # image correlation work on top of every scan.
    if fw*fh>(8900000 if large else 2250000):
        return '小目标搜索范围过大，请先框选按钮附近。'
    variants=[reference]
    if min(w,h)<=18 and fw*fh<=360000:
        for d in (-1,1):
            if min(h+d,w+d)>=6 and h+d<=fh and w+d<=fw:
                variants.append(cv2.resize(reference,(w+d,h+d),interpolation=cv2.INTER_LINEAR))
    second=-1.
    for sample in variants:
        v,u=sample.shape[:2]
        a,b=x-u//2,y-v//2
        dx,dy=max(2,w//2),max(2,h//2)
        # Full-size, non-tiny learned icons may be used on e.g. 2400 x 1080
        # phone screens. Bound correlation work buffers by rows; overlap the
        # input by v-1 to test every possible origin, including the seams.
        step=fh if fw*fh<=2250000 else max(1,1200000//fw)
        for top in range(0,fh-v+1,step):
            strip=frame[top:top+step+v-1]
            corr=cv2.matchTemplate(strip,sample,cv2.TM_CCOEFF_NORMED)
            corr[max(0,b-dy-top):max(0,b+dy+1-top),max(0,a-dx):a+dx+1]=-1
            second=max(second,cv2.minMaxLoc(corr)[1])
    if second>=min(.885,raw-.055):
        return f'另有相似位置（当前 {raw:.3f}，另一处 {second:.3f}），请缩小选区。'
    return ''


class SmallGuard:
    def __init__(self):
        self.last={}
        self.rounds={}

    def begin(self,target,keys):
        self.rounds[target]=self.rounds.get(target,0)+1
        for pair in list(self.last):
            if pair[0]==target and pair[1] not in keys:
                del self.last[pair]

    def check(self,target,key,frame,size,rect,xy,wh,center,score,threshold,template,
              panel,direct,period,buttons=(),*,large=False,
              small_threshold=DEFAULT_SMALL_THRESHOLD):
        w,h=wh
        x,y=xy
        pair=target,key
        previous=self.last.pop(pair,None)
        small_label=min(w,h)<6 or w*h<64
        if small_label:
            # A few glyph pixels alone cannot authorize a tap. Only consider a
            # complete, unique and stable button in an explicitly tight region.
            if not panel or direct or len(buttons)!=1 or w<10 or h<5 or w*h<50 or score<.93:
                return '有效图案像素过少，无法确认唯一按钮。请放大窗口。'
            fl,ft,fr,fb=rect
            l,t,r,d=panel
            fw,fh=fr-fl,fb-ft
            bw,bh=r-l,d-t
            if ((fw,fh)==tuple(size) or bw<46 or bh<8 or fw>2.2*bw or fh>4*bh
                    or min(l,t,fw-r,fh-d)<2
                    or cv2.countNonZero(gold_mask(frame[t:d,l:r]))<bw*bh*.95):
                return '极小字样禁止全图点击，请仅框住一个完整按钮，四周稍留边。'
        elif not panel and (min(w,h)<9 or w*h<100):
            return '有效图案像素过少，请放大窗口或重截清晰模板。'
        a,b=x-w//2,y-h//2
        patch=frame[b:b+h,a:a+w]
        if patch.shape[:2]!=(h,w):
            return '图案未完整出现在选区。'
        if direct:
            # The submitted image and independent live scan already form
            # the two observations. Never treat the model confidence as NCC.
            if direct.confidence<.95 or direct.visual<.55 or not direct.valid(patch):
                return '小目标定位置信度、外观或新帧复核不足。'
            return competition(frame,direct.patch,xy,appearance(patch,direct.patch))
        required=small_required(threshold,small_threshold)
        if template is None:
            return '缺少本地复核模板。'
        if not score>=required:
            return (f'小目标需要至少 {required:.3f} 的本地得分。'
                    f'（匹配阈值 {threshold:.3f}，小目标设置 {small_threshold:.2f}）')
        raw=appearance(patch,template)
        if raw<(.90 if small_label else .85):
            return f'未经校正的匹配度 {raw:.3f} 不足。'
        now=time.monotonic()
        state=(tuple(size),tuple(rect),w,h,panel if small_label else bool(panel))
        seq=self.rounds[target]
        self.last[pair]=(seq,now,state,xy,center,patch.copy())
        if not previous:
            return '首次命中，等待下一帧确认。'
        index,at,old,point,button,image=previous
        if (index!=seq-1 or old!=state or not .04<=now-at<=max(3,min(12,period*2.5))
                or max(abs(i-j) for i,j in zip((*xy,*center),(*point,*button)))>1
                or not unchanged(image,patch)):
            return '两帧位置、尺寸或图案不一致，重新观察。'
        return competition(frame,template,xy,raw,large=large)
