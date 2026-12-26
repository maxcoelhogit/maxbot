"""Geometry of the fixed, post-rotation 100/3 view only.

The pedestrian door ends at the masonry pillar. The three sectors below
sample the vertical grille ABOVE the floor line, to the right of that pillar.
A missing pattern by itself is never evidence of a passage.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from PIL import Image


@dataclass(frozen=True)
class Frame:
    bars: tuple[bool, ...]
    clear: tuple[bool, ...]

    @property
    def closed(self):
        return all(self.bars)


def measure(image):
    """Require several aligned edges of both polarities, not just brightness."""
    if image.width < 320 or not 1.70 <= image.width / image.height <= 1.86:
        return Frame((False,)*3, (False,)*3)
    gray = np.asarray(image.convert("L").resize((640,360)), dtype=np.int16)
    bars, clear = [], []
    for x in (328, 405, 482):
        strip = gray[79:132, x:x+78]
        gradient = strip[:,4:] - strip[:,:-4]
        positive = (gradient > 11).mean(axis=0) > .48
        negative = (gradient < -11).mean(axis=0) > .48
        def runs(mask):
            return int((mask[1:] & ~mask[:-1]).sum()) + int(mask[0])
        light, dark = runs(positive), runs(negative)
        edges = light + dark
        bars.append(edges >= 8 and min(light, dark) >= 3)
        # Occluded, low-light, low-resolution or ambiguous views stay unknown.
        clear.append(edges <= 4 and np.std(strip) >= 12 and 20 < strip.mean() < 232)
    return Frame(tuple(bars), tuple(clear))


def profiles(frames):
    result = {}
    try:
        for n, path in frames.items():
            with Image.open(path) as im:
                im.draft("L", (640,360))
                result[n] = measure(im)
    except (OSError, ValueError, Image.DecompressionBombError):
        return {}
    return result


def closed(views):
    return len(views) >= 2 and all(v.closed for v in views.values())


def foot(box):
    """Distance below the oblique threshold is positive on the garage floor."""
    x1, y1, x2, y2 = box
    x = (x1+x2)/2
    if not (.513 <= x <= .875 and .12 < y2-y1 and .02 < x2-x1 < .34 and y2 < .995):
        return None
    return x, y2 - (.515 + (x - .51)*.42), y2-y1


def supports(views, people, before, after, direction):
    """Require a short, spatially coherent path across an unobstructed sector.

    Match only anonymous boxes within the clip. Reject jumps, a reversal of
    direction, movement on the sidewalk and two unrelated stationary people.
    """
    if direction not in ("out","in") or before >= after:
        return False
    sign = 1 if direction == "out" else -1
    paths = []
    endpoints = {i:tuple(q for box in people.get(i,()) if (q := foot(box)))
                 for i in (before,after)}
    for n in range(before, after+1):
        if n not in views:
            return False
        points = [p for b in people.get(n,()) if (p := foot(b))]
        paths = [p for p in paths if n-p[0] <= 2]
        new = []
        for x,delta,height in points:
            # Don't jump between two people standing on opposite sides.
            opposite = after if n == before else before
            if n in endpoints and any(abs(x-u)<.025 and abs(delta-v)<.025
                                      for u,v,_ in endpoints[opposite]):
                continue
            d = sign*delta
            lane = min(2, int((x*640-328)/77))
            clear = views[n].clear[lane]
            if n == before:
                if d > .025:
                    new.append((n,x,d,height,clear and d < .16))
                continue
            for t,px,pd,ph,seen in paths:
                if (abs(x-px) > .12 or not .55 < height/ph < 1.85
                        or pd-d > .43 or d-pd > .045):
                    continue
                # At least one clear view at the crossing. A closed grille
                # throughout the transition rules out walking through it.
                open_near = seen or (clear and abs(d) < .16)
                if pd >= 0 > d and not any(views[j].clear[lane] for j in range(t,n+1)):
                    continue
                if n == after and d < -.025 and open_near:
                    return True
                new.append((n,x,d,height,open_near))
        # Bound work with groups of pedestrians or overlapping detections.
        paths.extend(dict.fromkeys(new))
        paths = paths[-48:]
        if not paths:
            return False
    return False


def detections(frames, cam):
    """Replay only. Live processing reuses the monitor's existing SSD pass."""
    from prefilter import inspect_frames
    people = {}
    policy = dict(cam, prefilter_gate_watch=False)
    paths = list(frames.values())
    for i in range(0,len(paths),4):
        batch = inspect_frames(paths[i:i+4], policy)
        people.update(batch.people)
    return people


def pairs(views, people):
    """Find the shortest supported span in either direction for the AI grid."""
    ids = sorted(n for n in views if people.get(n))
    for span in range(1, 6):
        for direction in ("out", "in"):
            for n in ids:
                if n+span in people and supports(views, people, n, n+span, direction):
                    return n, n+span
    return ()
