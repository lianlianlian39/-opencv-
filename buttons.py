"""Locate gold UI surfaces, not text. Never authorize a click from color alone."""
import cv2
import numpy as np


def gold_mask(frame):
    return cv2.inRange(cv2.cvtColor(frame, cv2.COLOR_BGR2HSV), (7, 98, 67), (27, 255, 255))


def gold_label(image):
    # Require the *template itself* to be predominantly gold. This excludes
    # other UI glyphs and avatars, which still need a normal full-frame search.
    return cv2.countNonZero(gold_mask(image)) >= image.shape[0]*image.shape[1]*0.88


def surfaces(frame):
    """Find dense regions to use as a cheap proposal stage for button labels."""
    mask = gold_mask(frame)
    dense = cv2.threshold(cv2.blur(mask, (5, 5)), 218, 255, cv2.THRESH_BINARY)[1]
    dense = cv2.morphologyEx(dense, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    fh, fw = mask.shape
    zones = []
    buttons = []
    for contour in cv2.findContours(dense, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
        x, y, w, h = cv2.boundingRect(contour)
        if w < 4 or h < 3 or w*h < 18:
            continue
        # The 5x5 density operation trims up to two outer pixels. Expand for
        # matching to avoid cutting off glyphs at imperfect color boundaries.
        a, b, r, d = max(0,x-5), max(0,y-5), min(fw,x+w+5), min(fh,y+h+5)
        # Keep even a non-rectangular blob: a label can adjoin a similarly
        # colored part of the background without filling its bounding box.
        zones.append((a,b,r,d))
        if not (2.0 <= (w+4)/(h+4) <= 10 and w >= 26 and h >= 3):
            continue
        # Only intact, nearly solid rectangles are suitable for centering.
        # A clipped edge or region containing multiple controls is not.
        if x < 3 or y < 3 or x+w+3 > fw or y+h+3 > fh:
            continue
        if cv2.countNonZero(mask[y:y+h,x:x+w]) < w*h*0.91:
            continue
        left, top, right, bottom = x,y,x+w,y+h
        if np.mean(mask[y:y+h,x-1]) > 180:
            left -= 1
        if np.mean(mask[y:y+h,x+w]) > 180:
            right += 1
        if np.mean(mask[y-1,x:x+w]) > 180:
            top -= 1
        if np.mean(mask[y+h,x:x+w]) > 180:
            bottom += 1
        if np.mean(mask[y:y+h,x-2]) > 180:
            left = x-2
        if np.mean(mask[y:y+h,x+w+1]) > 180:
            right = x+w+2
        if np.mean(mask[y-2,x:x+w]) > 180:
            top = y-2
        if np.mean(mask[y+h+1,x:x+w]) > 180:
            bottom = y+h+2
        buttons.append((left,top,right,bottom))
    # Group neighboring HUD fragments before falling back to a full scan.
    if len(zones)>24 and buttons and cv2.countNonZero(dense)<mask.size*0.08:
        coarse = cv2.dilate(dense, np.ones((15,23), np.uint8))
        zones = []
        for contour in cv2.findContours(coarse, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
            x,y,w,h = cv2.boundingRect(contour)
            if w>=23 and h>=15:
                zones.append((x,y,x+w,y+h))
    # Too many small areas cost more than a normal full-frame scan.
    if len(zones) > 24 or sum((r-a)*(d-b) for a,b,r,d in zones) > fh*fw*0.40:
        zones = None
    return zones, buttons


def enclosing_button(box, buttons):
    x, y, w, h = box
    for a, b, r, d in buttons:
        if not (a <= x and b <= y and x+w <= r and y+h <= d):
            continue
        if not (1.15*h <= d-b <= 2.65*h and 1.3*w <= r-a <= 9*w):
            continue
        if abs(x+w/2-(a+r)/2) > (r-a)*0.27 or abs(y+h/2-(b+d)/2) > (d-b)*0.18:
            continue
        return a,b,r,d
    return None


