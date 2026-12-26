"""Local, camera-scoped correlation. A nearby opening never proves origin."""
from __future__ import annotations
from datetime import datetime, timedelta
from common import db
import sequence

SPAN = timedelta(minutes=3)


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
    if not reading.door or not reading.evaluated:
        return
    start = start + timedelta(seconds=reading.door_id)
    with db() as con:
        setup(con)
        con.execute("INSERT OR IGNORE INTO door_windows VALUES(?,?,?)",
                    (f"{dvr}/{channel}",start.isoformat(),end.isoformat()))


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
    """Run after indexed events. Only gaps within an observed door window qualify."""
    camera = f"{dvr}/{channel}"
    with db() as con:
        setup(con)
        con.execute("DELETE FROM door_windows WHERE camera=? AND opened<?",
                    (camera,(until-timedelta(hours=3)).isoformat()))
        pending = con.execute("SELECT opened,scanned FROM door_windows WHERE camera=? ORDER BY opened",
                              (camera,)).fetchall()
    for key,cursor in pending:
        begin = datetime.fromisoformat(cursor)
        finish = min(until,datetime.fromisoformat(key)+SPAN)
        if finish <= begin:
            continue
        with db() as con:
            saved = con.execute("""SELECT started_at,ended_at FROM events WHERE dvr=? AND channel=?
                    AND error IS NULL AND started_at<? AND ended_at>?""",
                    (dvr,channel,finish.isoformat(),begin.isoformat())).fetchall()
        occupied = [(datetime.fromisoformat(r[0]),datetime.fromisoformat(r[1])) for r in saved]
        try:
            files = lookup(begin,finish)
        except Exception:
            files = []
        # Use exact file boundaries when present. Otherwise keep probing inside
        # the bounded watch, even if the motion index omitted the recording.
        for a,b in gaps(begin,finish,occupied):
            edges = sorted({t for pair in files for t in pair if a<t<b})
            cuts = [a,*edges[:6],b]
            for x,y in zip(cuts,cuts[1:]):
                for left,right in sequence.spans(x,y):
                    process(dvr,channel,left,right,"door_watch",catalog=files)
        with db() as con:
            con.execute("UPDATE door_windows SET scanned=? WHERE camera=? AND opened=?",
                        (finish.isoformat(),camera,key))
