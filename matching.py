"""Multi-scale template search. All output coordinates are local to the supplied crop."""
from collections import OrderedDict
import time

import cv2
import numpy as np
from buttons import enclosing_button, gold_label, surfaces

# The reference is a hint, not a required original size. Also look at 1:1
# and rotate through alternative ratios instead of multiplying CPU by ~26.
REFERENCE = (1280, 720)
PROBES = (0.75, 1.25, 0.5, 1.5, 2.0, 2/3, 4/3, 0.875, 1.125, 0.8,
          1.75, 0.6, 0.925, 1.6, 0.55, 2.25, 2.5, 0.45, 3.0, 0.4,
          2.75, 3.5, 4.0, 1.05, 1.18, 0.7)
MODE = cv2.TM_CCOEFF_NORMED


def load_image(path):
    """OpenCV imread on Windows may not support non-ASCII paths."""
    contents = np.fromfile(path, dtype=np.uint8)
    image = cv2.imdecode(contents, cv2.IMREAD_COLOR)
    if image is None or min(image.shape[:2]) < 5 or image.shape[0]*image.shape[1] < 64:
        raise ValueError('图片损坏或尺寸过小')
    if cv2.meanStdDev(image)[1].max() < 1:
        raise ValueError('纯色图片无法可靠定位，请截取带图案的区域')
    return image


def dimensions(image, scale):
    sx, sy = scale if isinstance(scale, tuple) else (scale, scale)
    h, w = image.shape[:2]
    return round(w * sx), round(h * sy)


def peak(frame, template):
    result = cv2.matchTemplate(frame, template, MODE)
    _, score, _, loc = cv2.minMaxLoc(result)
    return score, loc


def overlapping(box1, box2):
    l, t, w, h = box1
    a, b, u, v = box2
    common = max(0, min(l + w, a + u) - max(l, a)) * max(0, min(t + h, b + v) - max(t, b))
    return common >= min(w * h, u * v) * 0.7


def _unique_hits(hits, images):
    """Suppress the same button detected via both its full and cropped labels."""
    kept, boxes = {}, []
    for key, (x, y, score, scale) in sorted(hits.items(), key=lambda it: -it[1][2]):
        w, h = dimensions(images[key], scale)
        box = x - w // 2, y - h // 2, w, h
        if not any(overlapping(box, other) for other in boxes):
            boxes.append(box)
            kept[key] = hits[key]
    return kept


class Matcher:
    """One search history per window. Do not share it across unrelated windows."""

    def __init__(self, images, reference=REFERENCE, adaptive=True, economy=True, precise=True, *, correct=False, advisor=None, target=None):
        self.images = images
        self.reference = reference
        self.adaptive = adaptive
        self.economy = economy
        self.precise = precise and adaptive
        self.correct = correct and adaptive
        self.advisor = advisor if adaptive else None
        self.target = target
        self.scales_by_key = {}
        self.proposal = None
        self.tip = {}
        self.sources = {}
        self.hint_at = {}
        self.hinted = set()
        self.library_hits = {}
        self.labels = {key for key, image in images.items()
                       if self.precise and gold_label(image)}
        self.zones, self.buttons = None, []
        self.cache = OrderedDict()
        self.bytes = 0
        self.previous = None
        self.state = None
        self.tried = {}
        self.positions = {}
        self.learned = None
        self.step = 0

    def _variant(self, key, w, h):
        k = key, w, h
        if k in self.cache:
            self.cache.move_to_end(k)
            return self.cache[k]
        original = self.images[key]
        if original.shape[:2] == (h, w):
            color = original
        else:
            shrink = w < original.shape[1] or (self.correct and h < original.shape[0])
            interp = cv2.INTER_AREA if shrink else cv2.INTER_LINEAR
            color = cv2.resize(original, (w, h), interpolation=interp)
        if cv2.meanStdDev(color)[1].max() < 1:
            return None
        # Preserve at least ~8 samples along the short side for small text.
        stride = min(8, max(1, int(min(w, h) / 7.5))) if self.economy else 1
        small = cv2.cvtColor(color, cv2.COLOR_BGR2GRAY)
        if stride > 1:
            small = cv2.resize(small, (round(w / stride), round(h / stride)),
                               interpolation=cv2.INTER_AREA)
        # Some saturated icons have detail but almost constant luminance.
        if cv2.meanStdDev(small)[1].max() < 1:
            stride, small = 1, None
        cost = color.nbytes + (small.nbytes if small is not None else 0)
        while self.cache and self.bytes + cost > 24 * 1024**2:
            self.bytes -= self.cache.popitem(last=False)[1][-1]
        self.cache[k] = color, small, stride, cost
        self.bytes += cost
        return self.cache[k]

    def confirm(self, frame, key, scale, threshold):
        w, h = dimensions(self.images[key], scale)
        variant = self._variant(key, w, h)
        if frame.shape[:2] != (h,w) or variant is None:
            return False
        score = peak(frame, variant[0])[0]
        return self._score(frame, key, variant[0], score, threshold) >= threshold

    def _score(self, patch, key, ref, score, threshold):
        # Both the original and the just-before-click check use this same metric.
        score = self._label_score(patch,key,score)
        if not self.correct or score >= threshold or score < max(.84, threshold-.058):
            return score
        h,w = patch.shape[:2]
        oh,ow = self.images[key].shape[:2]
        if (min(w,h)<5 or w*h<48 or h*w>18000 or (key not in self.labels and min(w,h)<12) or
                (w>=ow and h>=oh and min(w,h)>24) or (w*h<80 and score<.875)):
            return score
        # A subpixel shift changes edge intensity much more than the glyph.
        # Re-sample both patches with the *same* antialias filter, and also
        # insist on agreement of the original colors, contrast and edges.
        ma,sa = cv2.meanStdDev(patch)
        mb,sb = cv2.meanStdDev(ref)
        if (np.max(np.abs(ma-mb))>34 or sa.max()<4 or
                not .45 <= sa.max()/max(1.,sb.max()) <= 2.1):
            return score
        def blur(im):
            return cv2.GaussianBlur(im.astype(np.float32),(5,5),.72,borderType=cv2.BORDER_REPLICATE)
        smooth = peak(blur(patch),blur(ref))[0]
        calibrated = min(score+.058, score*.22+smooth*.78)
        if calibrated < max(threshold,.90):
            return score

        def grad(im):
            g = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
            return np.stack((cv2.Sobel(g,cv2.CV_32F,1,0),cv2.Sobel(g,cv2.CV_32F,0,1)),axis=-1)
        if peak(grad(patch),grad(ref))[0] < .78:
            return score
        return calibrated

    def _near(self, key, x,y,w,h,score,threshold):
        if (self.advisor is None or not .66 <= score < threshold or
                min(w,h)<6 or w*h<64 or max(w,h)>188 or
                (self.proposal and score<=self.proposal[0])):
            return
        self.proposal = score,key,x,y,w,h

    def _label_score(self, crop, key, raw):
        """Compare enlarged glyphs on a common pixel grid, both at detection
        time and on the fresh capture. Require a plausible full-color match."""
        h,w = crop.shape[:2]
        if key not in self.labels or raw < 0.78 or raw > 0.97 or h < 19:
            return raw
        oh, ow = self.images[key].shape[:2]
        u, v = round(ow*0.75), round(oh*0.80)
        if w <= u or h <= v or min(u,v)<8:
            return raw
        small = cv2.resize(crop,(u,v),interpolation=cv2.INTER_AREA)
        ref = self._variant(key,u,v)
        if not ref:
            return raw
        return max(raw, min(raw+0.06, peak(small, ref[0])[0]))

    def button(self, key, hit):
        """Separate the moving click anchor from the stable label for rechecks."""
        if key not in self.labels:
            return None
        x, y, _, scale = hit
        w, h = dimensions(self.images[key], scale)
        return enclosing_button((x-w//2, y-h//2, w, h), self.buttons)

    def _pixel_fit(self, frame, key, guess, threshold):
        """Small glyphs can be rounded/re-rendered differently in X and Y.

        Evaluate nearby integer widths AND heights, but only in a small
        neighborhood of a previously located, reasonably strong peak.
        """
        x, y, baseline, scale = guess
        w, h = dimensions(self.images[key], scale)
        if not self.precise or baseline < 0.66 or baseline >= 0.98 or max(w,h)>170 or min(w,h)>90:
            return None
        fh, fw = frame.shape[:2]
        oh, ow = self.images[key].shape[:2]
        best = None
        radius = 2 if baseline >= 0.73 else 1
        if min(w,h)>26 and key in self.labels:
            radius = min(4,round(min(w,h)/12))
        for du in range(-radius, radius+1):
            for dv in range(-radius, radius+1):
                u,v = w+du,h+dv
                if (du == dv == 0 or min(u,v)<5 or u*v<48
                        or abs(du)/w>0.15 or abs(dv)/h>0.20):
                    continue
                a,b = max(0,x-u//2-2), max(0,y-v//2-2)
                crop = frame[b:min(fh,y+(v+1)//2+2),a:min(fw,x+(u+1)//2+2)]
                if crop.shape[1]<u or crop.shape[0]<v:
                    continue
                variant = self._variant(key,u,v)
                if variant is None:
                    continue
                q, (i,j) = peak(crop,variant[0])
                if q >= .78:
                    q = self._score(crop[j:j+v,i:i+u],key,variant[0],q,threshold)
                self._near(key,a+i,b+j,u,v,q,threshold)
                if u*v < 64 and (q < 0.90 or key not in self.labels or
                                 not enclosing_button((a+i,b+j,u,v),self.buttons)):
                    continue
                if q >= threshold and q > baseline and (not best or q > best[2]):
                    best = (a+i+u//2,b+j+v//2,q,(u/ow,v/oh))
                    if q >= 0.99:
                        return best
        return best

    def _label_search(self, frame, key, scale, threshold, zones):
        """BGR comparison on a few dense button strips, including tiny text."""
        w,h = dimensions(self.images[key],scale)
        if min(w,h)<5 or w*h<48:
            return None
        candidate = None
        for a,b,r,d in zones:
            if r-a<w or d-b<h:
                continue
            variant = self._variant(key,w,h)
            if variant is None:
                continue
            score, (i,j) = peak(frame[b:d,a:r],variant[0])
            if w*h<64 and not enclosing_button((a+i,b+j,w,h), self.buttons):
                continue
            score = self._score(frame[b+j:b+j+h,a+i:a+i+w],key,variant[0],score,threshold)
            self._near(key,a+i,b+j,w,h,score,threshold)
            if not candidate or score > candidate[2]:
                candidate = (a+i+w//2,b+j+h//2,score,scale)
        if candidate:
            refined = self._pixel_fit(frame,key,candidate,threshold)
            if refined:
                return refined
            if candidate[2] >= threshold and (w*h>=64 or candidate[2]>=0.90):
                return candidate
        return None

    def _panel_fit(self, frame, key, threshold):
        """Use actual button width and height, not the size of the desktop.
        This path is independent of viewport size and of the economy setting.
        """
        th, tw = self.images[key].shape[:2]
        best = None
        for a,b,r,d in sorted(self.buttons, key=lambda p:p[1], reverse=True)[:8]:
            w,h = r-a,d-b
            # Relative sizes provide proposals only, never evidence by themselves.
            scales = [round(h*2/3)/th]
            if 3.2 < w/h < 10:
                scales.insert(0, (w/(8*th), round(h*2/3)/th))
            if h<=10:
                scales.extend([(round(w*tw/(8*th)+0.5)/tw, v/th) for v in (5,6)])
            for scale in scales:
                hit = self._label_search(frame,key,scale,threshold,[(a,b,r,d)])
                if hit and self.button(key,hit) and (best is None or hit[2]>best[2]):
                    best = hit
                    if hit[2] >= 0.98:
                        return best
        return best

    def _find(self, frame, pyramid, key, scale, threshold, fine):
        fh, fw = frame.shape[:2]
        w, h = dimensions(self.images[key], scale)
        if w > fw or h > fh or min(w, h) < 5 or w*h < 64:
            return None
        variant = self._variant(key, w, h)
        if variant is None:
            return None
        color, small, stride, _ = variant
        if small is None:
            score, (x, y) = peak(frame, color)
            if score >= threshold:
                return x + w // 2, y + h // 2, score, scale
            return None

        if 1 not in pyramid:
            pyramid[1] = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        if stride not in pyramid:
            pyramid[stride] = cv2.resize(pyramid[1], (round(fw / stride), round(fh / stride)),
                                         interpolation=cv2.INTER_AREA)
        sample = pyramid[stride]
        sh, sw = sample.shape
        scores = cv2.matchTemplate(sample, small, MODE)
        # Grayscale is only a locator: never click until full-resolution BGR
        # passes the user's threshold. Reproject using actual rounded sizes.
        best = None
        for _ in range(4 if stride > 1 else 2):
            _, approx, _, (x, y) = cv2.minMaxLoc(scores)
            if approx < (0.34 if stride > 1 else max(0.39, threshold - 0.42)):
                break
            cx = round((x + small.shape[1] * 0.5) * fw / sw)
            cy = round((y + small.shape[0] * 0.5) * fh / sh)
            pad = stride + 1
            x0, y0 = max(0, cx - (w+1)//2 - pad), max(0, cy - (h+1)//2 - pad)
            patch = frame[y0:cy + (h+1)//2 + pad, x0:cx + (w+1)//2 + pad]
            if patch.shape[1] < w or patch.shape[0] < h:
                break
            score, (px, py) = peak(patch, color)
            self._near(key,x0+px,y0+py,w,h,score,threshold)
            if score>=.84:
                score = self._score(patch[py:py+h,px:px+w],key,color,score,threshold)
            refined = self._pixel_fit(frame, key, (x0+px+w//2, y0+py+h//2, score, scale), threshold)
            if refined and (best is None or refined[2] > best[2]):
                best = refined
            if score >= threshold and (best is None or score > best[2]):
                best = (x0 + px + w//2, y0 + py + h//2, score, scale)
                if score >= 0.985:
                    return best
            if fine and score > 0.4 and not isinstance(scale, tuple):
                # A rotating probe can land between two rendered UI sizes.
                ratios = (0.98, 1.02, 0.96, 1.04, 0.94, 1.06)
                if score > 0.75:
                    ratios += (0.9, 1.1, 0.85, 1.15, 0.8, 1.2)
                for ratio in ratios:
                    adjusted = scale * ratio
                    u, v = dimensions(self.images[key], adjusted)
                    if (u, v) == (w, h) or min(u, v) < 5 or u*v < 64 or u > fw or v > fh:
                        continue
                    alt = self._variant(key, u, v)
                    if alt is None:
                        continue
                    a, b = max(0, cx - (u+1)//2 - pad), max(0, cy - (v+1)//2 - pad)
                    crop = frame[b:cy+(v+1)//2+pad, a:cx+(u+1)//2+pad]
                    if crop.shape[1] < u or crop.shape[0] < v:
                        continue
                    q, (i, j) = peak(crop, alt[0])
                    if q >= threshold and (not best or q > best[2]):
                        best = (a + i + u//2, b + j + v//2, q, adjusted)
                        if q >= 0.985:
                            return best
            scores[max(0,y-1):y+2, max(0,x-1):x+2] = -1
        return best

    def _scales(self, key, size, count):
        if not self.adaptive:
            yield 1.0
            return
        rx, ry = size[0] / self.reference[0], size[1] / self.reference[1]
        ratios = [self.learned, min(rx, ry), 1.0]
        if self.correct and key in self.scales_by_key:
            last_size,(lw,lh) = self.scales_by_key[key]
            if last_size != size:
                # Avoid cascading interpolation: new dimensions always describe
                # one resampling of the original template, never the previous crop.
                sx, sy = size[0]/last_size[0], size[1]/last_size[1]
                ratios.insert(0, (lw*sx,lh*sy))
                if abs(sx-sy)>.025:
                    ratios.append((lw*min(sx,sy),lh*min(sx,sy)))
        if key in self.tip:
            ratios.insert(0,self.tip[key])
        if key in self.labels and self.zones:
            # A user may supply a crop of a whole control rather than its
            # caption. Try the measured rectangle when the aspect agrees.
            th, tw = self.images[key].shape[:2]
            for a,b,r,d in self.buttons[:6]:
                sx, sy = (r-a)/tw, (d-b)/th
                if abs(sx/sy-1) <= 0.12:
                    ratios.append((sx,sy))
        if key in self.positions:
            ratios.insert(0, self.positions[key][3])
        if abs(rx - ry) > 0.015:
            ratios.extend((max(rx, ry), (rx, ry)))
        for s in ratios:
            if s is not None:
                yield s
        n = (1 if self.economy else 2) if count > 3 else (4 if self.economy else 6)
        for idx in range(n):
            yield PROBES[(self.step * n + idx) % len(PROBES)]

    def _center_icon(self, frame, key, hit):
        """Refine a partial match to the bright core of a larger icon."""
        x, y, score, scale = hit
        w, h = dimensions(self.images[key], scale)
        if not self.adaptive or isinstance(scale, tuple) or score >= 0.98 or min(w, h) < 30:
            return hit
        best = hit
        pad = max(4, round(min(w, h) * 0.1))
        for delta in (0.05, -0.05, 0.1, -0.1, 0.15, -0.15):
            adjusted = scale * (1 + delta)
            u, v = dimensions(self.images[key], adjusted)
            left, top = max(0, x-u//2-pad), max(0, y-v//2-pad)
            crop = frame[top:y+(v+1)//2+pad, left:x+(u+1)//2+pad]
            if crop.shape[0] < v or crop.shape[1] < u:
                continue
            alt = self._variant(key, u, v)
            if alt is None:
                continue
            q, (i, j) = peak(crop, alt[0])
            if q > best[2]:
                best = left + i + u//2, top + j + v//2, q, adjusted
        return best

    def search(self, bgr_frame, client_size, paths, threshold, cancelled=None, library=None):
        if bgr_frame.size == 0:
            return {}
        state = client_size, bgr_frame.shape, threshold
        if state != self.state:
            if self.state and self.learned and self.adaptive:
                # Extrapolate a previously observed scale through a resize.
                before = self.state[0]
                rx, ry = client_size[0]/before[0], client_size[1]/before[1]
                if isinstance(self.learned, tuple):
                    self.learned = self.learned[0]*rx, self.learned[1]*ry
                else:
                    self.learned = self.learned * min(rx, ry)
            else:
                self.learned = None
            self.state = state
            self.tip.clear()
            self.hint_at.clear()
            self.sources.clear()
            self.positions.clear()
            self.step = 0
            self.previous = None
        # Only exact pixel equality permits reusing results. Still let untried
        # scales progress on a completely motionless dialog.
        if self.previous is None or cv2.norm(self.previous, bgr_frame, cv2.NORM_INF) != 0:
            self.tried.clear()
            self.previous = bgr_frame.copy() if bgr_frame.nbytes <= 32 * 1024**2 else None
            if self.labels:
                self.zones,self.buttons = surfaces(bgr_frame)
                # Shortcut only on clean panels. Keep the full search for
                # pictures, cropped labels and mixed scenes.
                if (not self.buttons or not self.zones
                        or sum((r-l)*(b-t) for l,t,r,b in self.zones) > bgr_frame.shape[0]*bgr_frame.shape[1]*0.18):
                    self.zones = None
        self.proposal = None
        self.hinted.clear()
        self.library_hits.clear()
        incoming = {}
        if self.advisor:
            incoming = self.advisor.take(self.target, state)
            for k, wh in incoming.items():
                if k in self.images:
                    oh, ow = self.images[k].shape[:2]
                    self.hint_at[k]=time.monotonic()
                    self.tip[k] = wh[0]/ow, wh[1]/oh
                    self.sources[k] = self.advisor.applied.get(self.target,'?')
                    self.tried.pop(k,None)
        hits, pyramid = {}, {}
        local_panels = set()
        for key in paths:
            if key not in self.images:
                continue
            memo = self.tried.setdefault(key, {})
            if cancelled and cancelled():
                return {}
            # Prefer the confirmed pixels. A miss still goes through the original
            # local matcher; neither a saved position nor an AI score is reused.
            if library is not None:
                card=library.candidate(key,client_size,self.adaptive)
                if card is not None:
                    slot=('local-sample',card.entry)
                    if slot not in memo:
                        memo[slot]=card.search(bgr_frame,pyramid,threshold)
                    if memo[slot]:
                        ix,iy,q=memo[slot]
                        h,w=card.color.shape[:2]
                        oh,ow=self.images[key].shape[:2]
                        hit=(ix,iy,q,(w/ow,h/oh))
                        if card.entry.kind!='panel' or self.button(key,hit):
                            self.library_hits[key]=card
                            hits[key]=hit
                            continue
            if key in self.labels and self.buttons:
                if 'panel' not in memo:
                    memo['panel'] = self._panel_fit(bgr_frame,key,threshold)
                if memo['panel']:
                    hits[key] = self.positions[key] = memo['panel']
                    local_panels.add(key)
                    continue
            last = self.positions.get(key)
            if last is not None:
                x, y, _, scale = last
                w, h = dimensions(self.images[key], scale)
                a, b = x-w//2, y-h//2
                if (w,h) not in memo:
                    patch = bgr_frame[b:b+h, a:a+w]
                    q, _ = peak(patch, self._variant(key, w, h)[0])
                    if q >= threshold and (w*h>=64 or (q>=0.90 and self.button(key,last))):
                        memo[w,h] = (x, y, q, scale)
            for scale in self._scales(key, client_size, len(paths)):
                if cancelled and cancelled():
                    return {}
                dims = dimensions(self.images[key], scale)
                if dims not in memo:
                    if key in self.labels and self.zones is not None and self.economy:
                        memo[dims] = self._label_search(bgr_frame,key,scale,threshold,self.zones)
                    else:
                        memo[dims] = self._find(bgr_frame, pyramid, key, scale, threshold, self.adaptive)
                if memo[dims] and (key not in hits or memo[dims][2] > hits[key][2]):
                    hits[key] = memo[dims]
                    if memo[dims][2] >= 0.98:
                        break
            if key in hits:
                hits[key] = self._center_icon(bgr_frame, key, hits[key])
                self.positions[key] = hits[key]
                if hits[key][2] >= 0.95 and not isinstance(hits[key][3],tuple):
                    self.learned = hits[key][3]
        for key, (_,_,q,sc) in hits.items():
            if key in self.library_hits:
                continue
            if self.correct and q>=.90:
                self.scales_by_key[key] = client_size, sc if isinstance(sc,tuple) else (sc,sc)
            if key not in local_panels and key in self.tip and dimensions(self.images[key],sc)==dimensions(self.images[key],self.tip[key]):
                self.hinted.add(key)
        for k in incoming:
            if k in self.sources:
                why = ('新帧匹配通过，得分 %.3f' % hits[k][2] if k in self.hinted else
                       '新帧由其他尺寸命中，未用此建议。' if k in hits else
                       '新帧未命中，未触发点击。')
                self.advisor.log(f'[AI #{self.sources[k]}] 缩放复核：{why}（阈值 {threshold:.3f}）')
        if self.advisor and not hits and not self.proposal and not incoming:
            self.advisor.notice(self.target,'没有合适的疑似目标，未发图。')
        if self.advisor and not hits and self.proposal and not (cancelled and cancelled()):
            _, key, x,y,w,h = self.proposal
            if key in self.tip:
                self.advisor.notice(self.target,'沿用既有尺寸建议，尚未命中，不重复发送。')
            else:
                self.advisor.offer(self.target,state,key,self.images[key],bgr_frame,(x,y,w,h))
        self.step += 1
        return _unique_hits(hits, self.images)
