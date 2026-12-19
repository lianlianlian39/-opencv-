"""Offline horizontal line OCR for user-drawn boxes. No screenshot files/network."""
from pathlib import Path
import hashlib
import math
import sys
import threading

import cv2
import numpy as np

APP = Path(sys.executable if getattr(sys, 'frozen', False) else __file__).resolve().parent
MODEL = APP / 'ocr_models' / 'ch_PP-OCRv4_rec_infer.onnx'
SHA256 = '48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b'
_engine = None
_init = threading.Lock()
_slots = threading.BoundedSemaphore(2)


def engine():
    """One lazily loaded, thread-safe CPU session shared by all targets."""
    global _engine
    with _init:
        if _engine is None:
            if not MODEL.is_file():
                raise RuntimeError('找不到外置文字模型，请完整解压 ocr_models 文件夹至程序旁。')
            data = MODEL.read_bytes()
            if hashlib.sha256(data).hexdigest() != SHA256:
                raise RuntimeError('文字模型校验失败，请从原始分享包恢复 ocr_models。')
            try:
                import onnxruntime as ort
                opt = ort.SessionOptions()
                opt.intra_op_num_threads = opt.inter_op_num_threads = 1
                opt.add_session_config_entry('session.intra_op.allow_spinning', '0')
                opt.add_session_config_entry('session.inter_op.allow_spinning', '0')
                net = ort.InferenceSession(data, sess_options=opt, providers=['CPUExecutionProvider'])
                alphabet = [''] + net.get_modelmeta().custom_metadata_map['character'].split('\n') + [' ']
                if len(alphabet) != net.get_outputs()[0].shape[-1]:
                    raise RuntimeError('字符字典不匹配')
            except Exception as exc:
                raise RuntimeError(f'文字引擎加载失败：{exc}') from exc
            _engine = net, net.get_inputs()[0].name, alphabet
        return _engine


def _recognize(bgr):
    net, name, alphabet = engine()
    h, w = bgr.shape[:2]
    width = min(1536, max(16, math.ceil(48*w/h)))
    padded = max(96, (width+31)//32 * 32)
    x = cv2.resize(bgr, (width, 48), interpolation=cv2.INTER_LINEAR)
    blob = np.zeros((1, 3, 48, padded), dtype=np.float32)
    blob[0, :, :, :width] = x.transpose(2, 0, 1).astype(np.float32) * (1/127.5) - 1
    with _slots:
        probs = net.run(None, {name: blob})[0][0]
    # CTC: blank separates repeated symbols; keep confidence for non-space labels only.
    ids = probs.argmax(axis=1)
    chars, scores = [], []
    prev = 0
    for i, k in enumerate(ids):
        if k and k != prev:
            char = alphabet[k]
            chars.append(char)
            if not char.isspace():
                scores.append(float(probs[i, k]))
        prev = k
    if not scores:
        return '', 0.0
    return ''.join(chars).strip(), sum(scores)/len(scores)


def read_line(bgr):
    if bgr is None or bgr.ndim != 3 or min(bgr.shape[:2]) < 8:
        return '', 0.0
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    lo, hi = cv2.minMaxLoc(gray)[:2]
    if hi-lo < 8:
        return '', 0.0
    result = _recognize(bgr)
    if result[1] < .9:
        # Low contrast / bright glyphs on a darker button: try dark text on white.
        light = cv2.mean(gray)[0] < (lo+hi)/2
        contrast = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
        if light:
            contrast = cv2.bitwise_not(contrast)
        other = _recognize(cv2.cvtColor(contrast, cv2.COLOR_GRAY2BGR))
        if other[1] > result[1]:
            result = other
    return result
