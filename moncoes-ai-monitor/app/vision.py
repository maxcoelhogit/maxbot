"""Local temporal selection and labelled contact sheets. No network calls."""
import logging
import os
import shutil
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageOps, ImageChops


# After rotation. A soft ranking signal for 100/3 only. The lateral door is on
# the left. A change inside this box can also be a car, shadow or moving gate.
VEHICLE_VIEW = (.50, .05, .99, .64)


def thumb(im, box=None):
    if box:
        im = im.crop(tuple(round(n*s) for n,s in zip(box, im.size*2)))
    return np.asarray(im.convert("L").resize((96, 60)), dtype=np.int16)


def change(left, right):
    """Local motion with approximate global exposure compensation."""
    diff = right - left
    mask = np.abs(diff - np.median(diff)) >= 22
    # Small objects against a large static background still matter.
    peak = mask.reshape(6, 10, 8, 12).mean(axis=(1,3)).max()
    return float(peak + min(.40, mask.mean()))


def scores(frames, box=None):
    previous = None
    for key in sorted(frames):
        with Image.open(frames[key]) as im:
            current = thumb(im, box)
        if previous is not None:
            yield change(previous, current), key
        previous = current


def detail_ids(frames):
    """Collapse quiet runs only. Preserve both sides of motion and of gaps."""
    keys = sorted(frames)
    if len(keys) <= 6:
        return keys
    keep = {keys[0], keys[-1]}
    for i, (score, k) in enumerate(scores(frames), 1):
        if score >= .045 or keys[i-1]+1 != k:
            keep.update(keys[max(0, i-2):i+2])
    # Don't drop a slow change accumulated over many nearly identical images.
    for i in range(4, len(keys), 4):
        if not keep.intersection(keys[i-3:i+1]):
            keep.add(keys[i])
    return sorted(keep)


def sample(frames, count=6, *, box=None):
    keys = sorted(frames)
    if len(keys) <= count:
        return keys
    if count < 2:
        raise ValueError("A amostra requer pelo menos dois quadros")
    chosen = {keys[0], keys[-1]}
    activity = dict((k,s) for s,k in scores(frames))
    if box:
        for score, k in scores(frames, box):
            activity[k] = .35*activity[k] + score
    # Keep before AND after the most informative transition. Fill temporal gaps
    # next, instead of sending several near-duplicates at the same peak.
    peak = max(activity, key=activity.get)
    if activity[peak] >= .045 and count >= 4:
        chosen.update((keys[keys.index(peak)-1], peak))
    while len(chosen) < count:
        def weight(k):
            distance = min(abs(k-t) for t in chosen)
            return distance * (1 + activity.get(k, 0.0))
        chosen.add(max((k for k in keys if k not in chosen), key=weight))
    return sorted(chosen)


def grid(frames, out: Path, columns, width, height):
    """Use each actual frame once. Blank cells have no ID."""
    cols = min(columns,len(frames))
    canvas = Image.new("RGB",(cols*width, ((len(frames)+cols-1)//cols)*(height+18)), "#101923")
    draw = ImageDraw.Draw(canvas)
    for i,(k,path) in enumerate(sorted(frames.items())):
        x, y = i%cols*width, i//cols*(height+18)
        with Image.open(path) as source:
            thumb = ImageOps.contain(source.convert("RGB"),(width,height))
            canvas.paste(thumb,(x+(width-thumb.width)//2,y+18))
        draw.text((x+4,y+2),f"ID {k}",fill="white")
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out, quality=90)
    return out


def changes(frames):
    prev = None
    for _,path in sorted(frames.items()):
        with Image.open(path) as source:
            curr = source.convert("L").resize((96,54))
        if prev is not None:
            ratio = sum(ImageChops.difference(curr,prev).histogram()[28:])/(96*54)
            if .018 <= ratio <= .65:
                return True
        prev = curr
    return False


def preserve(frames, dvr, channel, start, source):
    """Keep actual sampled images on failure under the existing local retention policy."""
    from common import EVIDENCE_DIR
    folder = EVIDENCE_DIR / f"{start:%Y-%m-%d}" / f"{dvr}_{channel}_{start:%Y%m%d%H%M%S}_{source}"
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for key, path in frames.items():
            target = folder / f"{key:03d}.jpg"
            # Never replace a prior sample on replay. The temporary working files
            # are removed independently after the event or PDF is complete.
            try:
                with path.open("rb") as src, target.open("xb") as out:
                    os.fchmod(out.fileno(), 0o600)
                    shutil.copyfileobj(src, out)
            except FileExistsError:
                continue
    except OSError as exc:
        logging.getLogger("moncoes-monitor").warning(
            "Falha ao preservar amostras locais (%s)", type(exc).__name__)


def hand_detail(focus):
    """101/1 only. Rank moving edges near hand height for a closer look.

    Pool non-parallel segments on foreground pixels, including tilted furniture.
    The scores only select crops. They never assign an object type or identity.
    """
    if len(focus) < 3:
        return ()
    try:
        import cv2
        samples = {}
        for n, path in sorted(focus.items()):
            with Image.open(path) as im:
                gray = np.asarray(im.convert("L").resize((320,288)))
                samples[n] = gray[35:142,69:267]
        background = np.median(list(samples.values()),axis=0)
        strength = {}
        for n, region in samples.items():
            diff = region - background
            moving = np.abs(diff - np.median(diff)) > 17
            if not .025 <= moving.mean() <= .64:
                continue
            edges = cv2.Canny(cv2.GaussianBlur(region, (3,3), 0), 18,50)
            edges *= cv2.dilate(moving.astype("uint8"), np.ones((7,7),"uint8"))
            lines = cv2.HoughLinesP(edges,1,np.pi/180,13,minLineLength=20,maxLineGap=4)
            if lines is None:
                continue
            horizontal = vertical = 0.
            for x,y,a,b in lines[:,0]:
                length = float(np.hypot(x-a,y-b))
                if abs(x-a) > abs(y-b):
                    horizontal += length
                else:
                    vertical += length
            if min(horizontal,vertical) >= 20:
                strength[n] = min(horizontal,vertical)
        keep = []
        for n in sorted(strength,key=strength.get,reverse=True):
            if all(abs(n-i) >= 2 for i in keep):
                keep.append(n)
            if len(keep) == 3:
                break
        return tuple(sorted(keep))
    except Exception as exc:
        logging.getLogger("moncoes-monitor").warning("Detalhe local indisponível (%s)",type(exc).__name__)
        return ()


def door_grid(detail, zoom, out):
    """Fit up to three close-ups inside the same pixel budget as the door grid."""
    cols = min(len(detail), 3 if len(detail) in (3,5,6,9,15) else 4)
    rows = (len(detail)+cols-1)//cols
    width, height = 216, 188
    grid(detail, out, cols, width, height)
    if not zoom:
        return out
    with Image.open(out) as base:
        step = base.width//len(zoom)
        canvas = Image.new("RGB", (base.width, base.height+164), "#101923")
        canvas.paste(base)
    draw = ImageDraw.Draw(canvas)
    for i,k in enumerate(zoom):
        with Image.open(detail[k]) as im:
            box = tuple(round(t*s) for t,s in zip((.216,.121,.835,.493),im.size*2))
            clip = ImageOps.contain(im.crop(box).convert("RGB"),(step,144))
        x, y = i*step, rows*(height+18)
        canvas.paste(clip,(x+(step-clip.width)//2,y+18))
        draw.text((x+4,y+2),f"ID {k} / zoom",fill="white")
    canvas.save(out, quality=92)
    return out
