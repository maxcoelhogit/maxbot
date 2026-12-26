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
