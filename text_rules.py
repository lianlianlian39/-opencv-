"""A: read a single line. B: send one fixed, independent point on the same target."""
import hashlib
import math
import time
import unicodedata

import text_ocr

MAX_RULES = 24


def normalize(s):
    return ''.join(unicodedata.normalize('NFKC', s).split())


def check_rule(item):
    if not isinstance(item, dict):
        raise ValueError('文字规则格式错误。')
    text = item.get('text')
    if (not isinstance(text, str) or not normalize(text) or len(text) > 64
            or any(ord(c)<32 for c in text)):
        raise ValueError('请填写 1～64 个字符的单行文字。')
    contains = item.get('contains', False)
    if not isinstance(contains, bool):
        raise ValueError('请选择整行相等或包含。')

    def coords(key, count):
        values = item.get(key)
        if (not isinstance(values, (tuple, list)) or len(values) != count or
                any(type(v) not in (int, float) or not 0 <= v <= 1 for v in values)):
            raise ValueError('规则坐标无效或超出画面，请重新设置。')
        return tuple(values)
    l,t,r,b = coords('region',4)
    x,y = coords('point',2)
    if l >= r or t >= b or x >= 1 or y >= 1:
        raise ValueError('请重新设置文字区域 A 和点击点 B。')
    orientation = item.get('orientation', 'any')
    if orientation not in ('any','landscape','portrait'):
        raise ValueError('未知画面方向。')
    return dict(text=text.strip(), region=(l,t,r,b), point=(x,y), contains=contains,
                orientation=orientation)


def validated(items):
    if not isinstance(items, (list,tuple)) or len(items)>MAX_RULES:
        raise ValueError(f'文字规则最多 {MAX_RULES} 条。')
    return [check_rule(t) for t in items]


def geometry(rule, size):
    w,h = size
    orient = 'landscape' if w>=h else 'portrait'
    if rule['orientation'] not in ('any', orient):
        return None
    l,t,r,b = (round(f*n) for f,n in zip(rule['region'], (w,h,w,h)))
    if not (0<=l<r<=w and 0<=t<b<=h and min(r-l,b-t)>=8):
        return None
    x,y = (min(n-1,round(f*n)) for f,n in zip(rule['point'], size))
    return (l,t,r-l,b-t),(x,y)


def matches(rule, line, confidence, threshold):
    if not math.isfinite(confidence) or not threshold <= confidence <= 1.00001:
        return False
    want, got = normalize(rule['text']), normalize(line)
    return want in got if rule['contains'] else want == got


class TextScanner:
    """One instance for each bound target. No OCR output cache shared across devices."""
    def __init__(self, config):
        self.rules = validated(config['rules'])
        self.threshold = float(config.get('text_threshold', .85))
        self.once = config.get('text_once',config.get('once',True))
        if not self.rules or not .5 <= self.threshold <= .99:
            raise ValueError('请添加文字规则，并设置 0.50～0.99 的文字置信度。')
        self.cache = {}
        self.latched = {}
        self.next_click = 0

    def scan(self, session, key, title, frame, size, send):
        cfg, stop, log = session.c, session.stop, session.log
        w,h = size
        if frame.shape[:2] != (h,w):
            return
        pending = None
        for i, rule in enumerate(self.rules):
            if stop.is_set():
                return
            prefix = f'[{title}] 规则 {i+1}'
            geo = geometry(rule, size)
            if not geo:
                session.warn((key,i,'tiny'),prefix+'：方向变化或文字框小于 8 像素，已跳过。')
                continue
            (l,t,a,b), (px,py) = geo
            crop = frame[t:t+b,l:l+a]
            # Never keep full frames. Reuse only exact, same-size crops for polling.
            stamp = (size, hashlib.blake2b(crop.tobytes(),digest_size=16).digest())
            old = self.cache.get(i)
            if old and old[0] == stamp:
                line, score = old[1]
            else:
                line, score = text_ocr.read_line(crop)
                self.cache[i] = stamp,(line,score)
            good = matches(rule,line,score,self.threshold)
            if i in self.latched:
                self.latched[i] = 0 if good else self.latched[i]+1
                if self.latched[i]>=2:
                    del self.latched[i]
            if cfg['preview'] or good:
                state = '文字命中' if good else '文字未命中'
                detail = (f'{prefix} {state} · A ({l},{t}) {a}×{b} 读到「{line[:64]}」'
                          f' {score:.3f} / 目标「{rule["text"]}」 → B ({px},{py})')
                if cfg['preview']:
                    log(detail+'，只识别，不点击。')
                    continue
                if i not in self.latched and pending is None:
                    pending = i,rule,geo,detail
        if pending is None or stop.is_set() or time.monotonic() < self.next_click:
            return
        i,rule,((l,t,a,b),(px,py)),detail = pending
        delay = session.rng.randint(cfg['delay_min'],cfg['delay_max'])
        if stop.wait(delay/1000):
            return

        def confirm(image):
            if stop.is_set() or image is None or image.shape[:2]!=(b,a):
                return False
            # Fresh pixels after delay, never trust the earlier cache for a click.
            return matches(rule, *text_ocr.read_line(image), self.threshold) and not stop.is_set()

        result = send(px,py,(l,t,a,b),confirm,((px,py),(l+a//2,t+b//2)))
        if not result:
            if not stop.is_set():
                session.warn((key,i,'changed'),detail+'，复核失败，未点击。')
            return
        self.next_click = time.monotonic()+cfg['click_interval']
        if self.once:
            self.latched[i] = 0
        log(detail+'；'+result['message'])
        if not result['delivered']:
            log(f'[{title}] 未确认收到点击，请检查目标窗口。')
