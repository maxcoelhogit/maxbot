"""Admission control for optional door searches and historical replays.

No price conversion. Use separate input, uncached input and output counters by
requested model. Live requests are accounted for after the call. They never
wait for a reservation or depend on optional work's remaining balance.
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


# Estimates for optional admission. All requests keep per-response ceilings.
ROOM = (9100, 1800)
GATE = (6500, 950)
AUDIT_DIVISOR = 10
PROBE_DIVISOR = 50
NAMES = ("entrada", "entrada sem cache", "saída")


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


def _remaining(con, model, today, audit, probe=False):
    limits, used, held = _state(con, model, today)
    room = tuple(c-u-h for c,u,h in zip(limits[:3], used, held))
    if audit or probe:
        stage, prefix, divisor = (("%recheck%", "audit:%", AUDIT_DIVISOR) if audit else
                                  ("door_probe", "probe:%", PROBE_DIVISOR))
        spent = con.execute("""SELECT COALESCE(SUM(input_tokens),0),
            COALESCE(SUM(MAX(0,input_tokens-cached_input_tokens)),0),
            COALESCE(SUM(output_tokens),0) FROM ai_usage WHERE model=?
            AND substr(created_at,1,10)=? AND stage LIKE ?""",
            (model,today.isoformat(),stage)).fetchone()
        r = con.execute("""SELECT COALESCE(SUM(incoming),0), COALESCE(SUM(outgoing),0)
            FROM vision_reservations WHERE model=? AND key LIKE ?""",(model,prefix)).fetchone()
        room = tuple(min(a,c//divisor-u-h) for a,c,u,h in
                     zip(room,limits[:3],spent,(r[0],r[0],r[1])))
    return room,limits


def _blocked(room, incoming, outgoing):
    return [k for k,n,left in zip(NAMES,(incoming,incoming,outgoing),room) if n>left]


def preflight(segments=6,gates=6):
    """Plan a batch without reserving funds overnight. Re-check on every call."""
    needs = {}
    for role, count, (a,b) in (("REVIEW",segments,ROOM),("TRIAGE",gates,GATE)):
        if count:
            model = os.getenv(f"MONCOES_AI_{role}_MODEL","gpt-6-luna")
            i,o = needs.get(model,(0,0))
            needs[model] = (i+a*count,o+b*count)
    today = now_local().date()
    reasons = []
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        _setup(con)
        for model, (i,o) in needs.items():
            room, _ = _remaining(con,model,today,True)
            short = _blocked(room,i,o)
            if short:
                reasons.append(f"{model} | margem de reanálise insuficiente em " + ", ".join(short))
    return reasons


@contextmanager
def reserve(model, incoming, outgoing, *, audit=False, supplemental=False, probe=False):
    """Never put a budget query on the live path, even if history is missing."""
    if not audit and not supplemental and not probe:
        yield
        return
    key = ("audit:" if audit else "probe:" if probe else "extra:") + uuid.uuid4().hex
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        _setup(con)
        room, limits = _remaining(con, model, now_local().date(), audit, probe)
        blocked = _blocked(room,incoming,outgoing)
        if not blocked:
            con.execute("INSERT INTO vision_reservations VALUES(?,?,?,?,?)",
                        (key,model,time.time()+240,incoming,outgoing))
    if blocked:
        if not limits[0]:
            raise Limit("Sem base diária de tokens")
        raise Limit("Limite preventivo de tokens (" + ", ".join(blocked) + ")")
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
        data = con.execute("""SELECT model, COUNT(*), SUM(input_tokens),SUM(cached_input_tokens),SUM(output_tokens),
                                     stage, SUM(reasoning_tokens)
                              FROM ai_usage WHERE id>? AND stage LIKE '%recheck%' GROUP BY model,stage""",
                           (since,)).fetchall()
    labels = {"gate_recheck": "portão", "daily_recheck": "sala"}
    lines = [f"Reanálise desta execução | {labels.get(r[5],r[5])} | {r[0]} | {r[1]} chamadas | "
            f"{r[2]} entrada ({r[3]} em cache) | {r[4]} saída ({r[6]} de raciocínio) | "
            f"{r[2]+r[4]} tokens, já incluídos no acumulado" for r in data] or [
                "Sem uso registrado de IA nesta reanálise."]
    if data:
        calls = sum(r[1] for r in data)
        tokens = sum(r[2]+r[4] for r in data)
        lines.append(f"Subtotal da reanálise | {calls} chamadas | {tokens} tokens")
    return lines


def snapshot():
    today = now_local().date()
    models = sorted(set(os.getenv(f"MONCOES_AI_{s}_MODEL","gpt-6-luna")
                        for s in ("REVIEW","TRIAGE")))
    lines = ["Monitor | portão e sala sem bloqueio pelo limite diário local. Uso contabilizado."]
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        _setup(con)
        for model in models:
            caps, used, _ = _state(con, model, today)
            lines.append(f"{model} | uso/referência | entrada {used[0]}/{caps[0]} | sem cache {used[1]}/{caps[1]} "
                         f"| saída {used[2]}/{caps[2]} | {caps[3]}")
            for audit,role in [(False,"busca complementar"),(True,"reanálise")]:
                left,_ = _remaining(con,model,today,audit)
                paths = [name for key, name, size in (("TRIAGE","portão",GATE),("REVIEW","sala",ROOM))
                         if (audit or key=="REVIEW")
                         if os.getenv(f"MONCOES_AI_{key}_MODEL","gpt-6-luna") == model
                         and _blocked(left,*size)]
                if paths:
                    lines.append(f"{model} | {role} sem margem para " + " e ".join(paths)
                                 + " | conferir imagens localmente")
        for row in con.execute("""SELECT model, CASE WHEN stage LIKE '%recheck%' THEN 'Reanálise'
            WHEN stage = 'door_probe' THEN 'Movimento junto à porta'
            WHEN stage = 'door_extra' THEN 'Busca complementar'
            WHEN stage = 'gate' THEN 'Monitor do portão'
            WHEN stage = 'sequence' THEN 'Monitor da sala'
            ELSE 'Operação' END AS kind, COUNT(*), SUM(input_tokens),
            SUM(cached_input_tokens), SUM(output_tokens)
            FROM ai_usage WHERE substr(created_at,1,10)=? GROUP BY 1,2 ORDER BY 1,2""",
            (today.isoformat(),)):
            lines.append(f"{row[1]} | {row[0]} | {row[2]} chamadas | {row[3]} entrada "
                         f"({row[4]} em cache) | {row[5]} saída")
    return lines
