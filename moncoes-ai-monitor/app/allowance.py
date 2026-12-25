"""Admission control for revised camera paths, shared across monitor and reports.

No price conversion. Use separate input, uncached input and output counters by
requested model. Never count cached/reasoning tokens twice. Other cameras keep
their existing path, but their recorded usage reduces remaining headroom.
"""
from __future__ import annotations
import os
import time
import uuid
from contextlib import contextmanager
from datetime import timedelta
from common import db, now_local


class Limit(RuntimeError):
    pass


def _setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS vision_limits(
        model TEXT PRIMARY KEY, allowance_in INTEGER, allowance_full INTEGER,
        allowance_out INTEGER, reference TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS vision_reservations(
        key TEXT PRIMARY KEY, model TEXT, expires REAL, incoming INTEGER, outgoing INTEGER)""")
    con.execute("DELETE FROM vision_reservations WHERE expires < ?", (time.time(),))


def _limits(con, model, today):
    row = con.execute("SELECT * FROM vision_limits WHERE model=?", (model,)).fetchone()
    if row:
        return tuple(row)[1:]
    # Freeze the pre-upgrade baseline, so tomorrow's test cannot raise the ceiling.
    since = (today - timedelta(days=7)).isoformat()
    daily = con.execute("""
        SELECT substr(created_at,1,10), SUM(input_tokens),
               SUM(MAX(0,input_tokens-cached_input_tokens)), SUM(output_tokens)
        FROM ai_usage WHERE model=? AND created_at>=? AND created_at<?
        AND stage NOT LIKE '%recheck%' GROUP BY 1""", (model,since,today.isoformat())).fetchall()
    if not daily:
        return (0,0,0,"Sem histórico diário do modelo")
    values = [sum(r[i] for r in daily)//len(daily) for i in (1,2,3)]
    ref = f"{len(daily)} dia(s) com uso anteriores a {today.isoformat()}"
    con.execute("INSERT INTO vision_limits VALUES(?,?,?,?,?)", (model,*values,ref))
    return (*values,ref)


def _state(con, model, today):
    limits = _limits(con, model, today)
    used = con.execute("""SELECT COALESCE(SUM(input_tokens),0),
        COALESCE(SUM(MAX(0,input_tokens-cached_input_tokens)),0),
        COALESCE(SUM(output_tokens),0) FROM ai_usage
        WHERE model=? AND substr(created_at,1,10)=?""", (model,today.isoformat())).fetchone()
    held = con.execute("""SELECT COALESCE(SUM(incoming),0),COALESCE(SUM(outgoing),0)
        FROM vision_reservations WHERE model=?""",(model,)).fetchone()
    return limits, tuple(used), (held[0],held[0],held[1])


@contextmanager
def reserve(model, incoming, outgoing):
    """Reserve before the request. The caller records actual usage before release."""
    key = uuid.uuid4().hex
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        _setup(con)
        limits, used, held = _state(con, model, now_local().date())
        allowed = all(u+h+n <= cap for u,h,n,cap in
                      zip(used,held,(incoming,incoming,outgoing),limits))
        if allowed:
            con.execute("INSERT INTO vision_reservations VALUES(?,?,?,?,?)",
                        (key,model,time.time()+240,incoming,outgoing))
    if not allowed:
        raise Limit("Limite preventivo de tokens" if limits[0] else "Sem base diária de tokens")
    try:
        yield
    finally:
        with db() as con:
            con.execute("DELETE FROM vision_reservations WHERE key=?", (key,))


def run_start():
    with db() as con:
        return con.execute("SELECT COALESCE(MAX(id),0) FROM ai_usage").fetchone()[0]


def run_totals(since):
    with db() as con:
        data = con.execute("""SELECT model, COUNT(*), SUM(input_tokens),SUM(cached_input_tokens),SUM(output_tokens)
                              FROM ai_usage WHERE id>? AND stage LIKE '%recheck%' GROUP BY model""",
                           (since,)).fetchall()
    return [f"Reanálises durante esta execução | {r[0]} | {r[1]} chamadas | {r[2]} entrada "
            f"({r[3]} em cache) | {r[4]} saída" for r in data] or ["Sem uso registrado de IA nesta reanálise."]


def snapshot():
    today = now_local().date()
    models = sorted(set(os.getenv(f"MONCOES_AI_{s}_MODEL","gpt-6-luna")
                        for s in ("REVIEW","TRIAGE")))
    lines = []
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        _setup(con)
        for model in models:
            caps, used, _ = _state(con, model, today)
            lines.append(f"{model} | entrada {used[0]}/{caps[0]} | sem cache {used[1]}/{caps[1]} "
                         f"| saída {used[2]}/{caps[2]} | {caps[3]}")
        for row in con.execute("""SELECT model, CASE WHEN stage LIKE '%recheck%' THEN 'Reanálise'
            ELSE 'Operação' END AS kind, COUNT(*), SUM(input_tokens),
            SUM(cached_input_tokens), SUM(output_tokens)
            FROM ai_usage WHERE substr(created_at,1,10)=? GROUP BY 1,2 ORDER BY 1,2""",
            (today.isoformat(),)):
            lines.append(f"{row[1]} | {row[0]} | {row[2]} chamadas | {row[3]} entrada "
                         f"({row[4]} em cache) | {row[5]} saída")
    return lines
