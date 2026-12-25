"""Local temporal selection and labelled contact sheets. No network calls."""
from pathlib import Path
from PIL import Image, ImageDraw, ImageOps, ImageChops


def sample(frames, count=6):
    keys = sorted(frames)
    if len(keys) <= count:
        return keys
    # Cover beginning, middle and end, plus the largest adjacent changes.
    chosen = {keys[0],keys[-1],keys[len(keys)//3],keys[2*len(keys)//3]}
    prev, scores = None, []
    for k in keys:
        with Image.open(frames[k]) as im:
            thumb = im.convert("L").resize((96,54))
        if prev is not None:
            hist = ImageChops.difference(thumb,prev).histogram()
            scores.append((sum(hist[24:]), k))
        prev = thumb
    for _,k in sorted(scores,reverse=True):
        if len(chosen) >= count:
            break
        chosen.add(k)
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
