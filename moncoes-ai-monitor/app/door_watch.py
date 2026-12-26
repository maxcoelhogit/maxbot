"""Local, camera-scoped correlation. A nearby opening never proves origin."""
from __future__ import annotations
from datetime import datetime, timedelta
from typing import NamedTuple
from threading import Lock
from common import db
import sequence

SPAN = timedelta(minutes=3)
PROBE = timedelta(seconds=39)  # two overlapping windows at most per trigger


class Cue(NamedTuple):
    evaluated: bool
    door: bool
    transport: bool
    follow_motion: bool


# Only fixed flags, no identifiers or images. Poll and follow run concurrently.
_cues = {}
_lock = Lock()


def hint(dvr, channel, start):
    with _lock:
        for end, cue in reversed(_cues.get((dvr,channel),())):
            text = sequence.context(cue,end,start)
            if text:
                return text
    return ""


def remember_context(dvr, channel, start, end, reading):
    if not reading.evaluated or not reading.seconds or not reading.sent:
        return
    if max(reading.sent) < (end-start).total_seconds()-1:
        return
    cue = Cue(True,reading.door,bool(reading.transport),reading.follow_motion)
    with _lock:
        history = _cues.setdefault((dvr,channel), [])
        history.append((end,cue))
        del history[:-16]



def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS door_windows(
        camera TEXT, opened TEXT, scanned TEXT, PRIMARY KEY(camera,opened))""")


def recent(dvr, channel, start):
    with db() as con:
        setup(con)
        row = con.execute("""SELECT opened FROM door_windows WHERE camera=?
            AND opened BETWEEN ? AND ? ORDER BY opened DESC LIMIT 1""",
            (f"{dvr}/{channel}",(start-SPAN).isoformat(),start.isoformat())).fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def remember(dvr,channel,start,end,reading):
    if not reading.evaluated:
        return
    camera = f"{dvr}/{channel}"
    if reading.door:
        start += timedelta(seconds=reading.door_id)
    elif reading.follow_motion:
        # Separate namespace: a movement cannot become an observed opening.
        camera += "/probe"
        start = end
    else:
        return
    with db() as con:
        setup(con)
        con.execute("INSERT OR IGNORE INTO door_windows VALUES(?,?,?)",
                    (camera,start.isoformat(),end.isoformat()))


def correlate(reading, previous, start):
    if not (previous and previous <= start <= previous+SPAN and reading.transport):
        return False
    msg = f"Acesso ou abertura às {previous:%H:%M:%S}. "
    if reading.final.category != sequence.REMOVAL:
        msg += "Relação apenas temporal. Origem não demonstrada. "
    reading.final = reading.final.model_copy(update={
        "description":msg + reading.final.description[:325], "needs_human_review": True})
    return True


def gaps(start, end, occupied):
    cursor = start
    for a,b in sorted(occupied):
        if b <= cursor or a >= end:
            continue
        if cursor < a:
            yield cursor,a
        cursor = max(cursor,b)
    if cursor < end:
        yield cursor,end


def follow(dvr,channel,until,process,lookup):
    """Run after polling. A confirmed door window always precedes a motion probe."""
    camera = f"{dvr}/{channel}"
    with db() as con:
        setup(con)
        con.execute("DELETE FROM door_windows WHERE camera IN (?,?) AND opened<?",
                    (camera,camera+"/probe",(until-timedelta(hours=3)).isoformat()))
        pending = con.execute("""SELECT camera,opened,scanned FROM door_windows
            WHERE camera IN (?,?) ORDER BY camera,opened""",(camera,camera+"/probe")).fetchall()
    attempted = []
    for label,key,cursor in pending:
        probe = label != camera
        begin = datetime.fromisoformat(cursor)
        finish = min(until,datetime.fromisoformat(key)+(PROBE if probe else SPAN))
        if finish <= begin:
            continue
        with db() as con:
            saved = con.execute("""SELECT started_at,ended_at FROM events WHERE dvr=? AND channel=?
                    AND error IS NULL AND started_at<? AND ended_at>?
                    AND (? OR COALESCE(source,'') != 'door_probe')""",
                    (dvr,channel,finish.isoformat(),begin.isoformat(),probe)).fetchall()
        occupied = [(datetime.fromisoformat(r[0]),datetime.fromisoformat(r[1])) for r in saved]
        occupied.extend(attempted)
        windows = list(gaps(begin,finish,occupied))
        try:
            files = lookup(begin,finish) if windows else []
        except Exception:
            files = []
        # Use exact file boundaries when present. Otherwise keep probing inside
        # the bounded watch, even if the motion index omitted the recording.
        for a,b in windows:
            edges = [] if probe else sorted({t for pair in files for t in pair if a<t<b})
            cuts = [a,*edges[:6],b]
            for x,y in zip(cuts,cuts[1:]):
                for left,right in sequence.spans(x,y):
                    process(dvr,channel,left,right,"door_probe" if probe else "door_watch",catalog=files)
                    attempted.append((left,right))
        with db() as con:
            con.execute("UPDATE door_windows SET scanned=? WHERE camera=? AND opened=?",
                        (finish.isoformat(),label,key))
