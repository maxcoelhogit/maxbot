"""Direction and threshold checks for pedestrian passages. No resident identity."""
from __future__ import annotations
import os
import re
from datetime import datetime, timedelta
import sequence
import logging
from pathlib import Path
from typing import Literal

from openai import OpenAI
from PIL import Image

import allowance
import vision
from ai import Analysis, _record_response_usage, camera_context
from common import data_url, db, get_state, make_contact_sheet, now_local, set_state
from sequence import uncertain, SYSTEM_SEQUENCE

log = logging.getLogger("moncoes-monitor")
PED = "pedestrian_garage_access"
DIRECTION = {"out":"Saída a pé", "in":"Entrada a pé", "unknown":"Sentido incerto"}
PROMPT = """Veja a sequência rotulada por IDs crescentes em ordem de leitura.
Avalie todos os riscos da câmera. Para pedestres determine o vão realmente
atravessado, o lado de origem e de destino. vehicle = vão largo de automóveis.
side = passagem estreita lateral AUTORIZADA, mesmo junto das grades. Na vista
frontal essa passagem fica à esquerda do portão grande. Exija a abertura
efetiva do portão largo no trajeto. Se ele está fechado e a lateral aberta,
o movimento pela lateral é regular. Uma câmera interna que não mostra o
limiar não confirma a passagem. Usar só a lateral é
normal_activity, nunca pedestrian_garage_access. Se houver dúvida, unknown. A posição esquerda/direita da tela não determina a direção.
Use out somente da garagem para a rua e in no sentido inverso. Uma pessoa perto
da grade, caminhando na calçada, entrando num carro ou sumindo do quadro não
basta. Atravessar exige pedestre a pé em lados opostos do mesmo vão em IDs
distintos. Cite before e after ou -1 se ausentes. Não ligue pessoas diferentes.
Para passagem a pé use pedestrian_garage_access, sem concluir infração ou
identidade. Preserve riscos independentes mais graves. Não calcule tempo de
portão aberto sem medidas confiáveis. Descrição objetiva em até 200 caracteres."""


class Crossing(Analysis):
    opening: Literal["vehicle", "side", "unknown", "none"]
    direction: Literal["in", "out", "unknown"]
    before: int
    after: int
    foot_crossing: bool
    vehicle_open_visible: bool


def enabled(cam):
    return "GARAGE_PEDESTRIAN" in cam.get("rules", [])


def check(answer, frames):
    # Other safety hazards must not be suppressed by a pedestrian near the gate.
    if answer.status == "critical" and answer.category != PED:
        return answer.model_copy(update={"needs_human_review": True})
    if answer.opening == "side" and answer.category in (PED,"normal_activity","background_motion","uncertain_context"):
        return answer.model_copy(update=dict(status="normal", category="normal_activity",
            description="Uso da passagem lateral destinada aos pedestres.",
            rule_reference="Passagem regular de pedestres",needs_human_review=False))
    if answer.category not in (PED,"normal_activity","uncertain_context","background_motion"):
        return answer
    if not (answer.foot_crossing or answer.category == PED):
        return answer
    a,b = answer.before,answer.after
    supported = (answer.foot_crossing and answer.vehicle_open_visible and a in frames and b in frames and a < b
                 and frames[a].read_bytes() != frames[b].read_bytes())
    if not supported or answer.direction == "unknown" or answer.opening != "vehicle":
        return uncertain("Travessia, vão ou sentido inconclusivo. Revisar a gravação.")
    return answer.model_copy(update=dict(
        category=PED, status="potential_occurrence", needs_human_review=True,
        description=f"{DIRECTION[answer.direction]} pelo vão veicular (IDs {a} e {b}). " + answer.description[:220],
        rule_reference="Diretriz da administração sobre circulação de pedestres. Revisar imagens."))


def classify(cam, frames, path, *, audit=False):
    # Six observations in one request instead of independent calls on every frame.
    if len(frames) < 2:
        return uncertain("Quadros insuficientes para determinar a travessia.")
    model = os.getenv("MONCOES_AI_TRIAGE_MODEL","gpt-6-luna")
    sheet = vision.grid(frames, path, 2, 448, 252)
    with allowance.reserve(model,*allowance.GATE,audit=audit):
        response = OpenAI(timeout=65.0,max_retries=0).responses.parse(
            model=model, store=False, text_format=Crossing,
            input=[{"role":"system","content":SYSTEM_SEQUENCE},
                   {"role":"user","content":[
                       {"type":"input_text","text":PROMPT+"\n"+camera_context(cam)},
                       {"type":"input_image","image_url":data_url(sheet),"detail":"high"}]}],
            reasoning={"effort":os.getenv("MONCOES_AI_TRIAGE_REASONING","none")},
            service_tier=os.getenv("MONCOES_AI_SERVICE_TIER","default"),
            prompt_cache_key=os.getenv("MONCOES_AI_CACHE_KEY","moncoes-ai-monitor"),
            max_output_tokens=allowance.GATE[1])
        _record_response_usage(response,"gate_recheck" if audit else "gate",model)
    if response.output_parsed is None:
        return uncertain("Sem resposta estruturada sobre o portão.")
    return check(response.output_parsed, frames)


def inspect(cam, paths, out, *, audit=False):
    frames = dict(enumerate(paths))
    chosen = {n:frames[n] for n in vision.sample(frames)}
    try:
        result = classify(cam, chosen, out.parent/"gate-grid.jpg",audit=audit)
    except allowance.Limit as exc:
        result = uncertain(f"{exc}. Conferir imagens do portão sem avaliação da IA.")
    except Exception as exc:
        if audit:
            raise
        log.warning("Avaliação de portão indisponível (%s)", type(exc).__name__)
        result = uncertain("Análise do portão indisponível. Conferir as imagens.")
    # The portal and historical reports expect a standard 2x2 evidence sheet.
    keep = set()
    if isinstance(result,Crossing):
        keep = {n for n in (result.before,result.after) if n in chosen}
    for n in (min(chosen),max(chosen),*chosen):
        if len(keep) < 4:
            keep.add(n)
    make_contact_sheet([chosen[n] for n in sorted(keep)], out)
    return result


def admin_push(result, start, key):
    """Only a fresh, supported crossing may opt into the existing admin review channel."""
    if (result.category != PED or result.status != "potential_occurrence"
            or not isinstance(result,Crossing) or not result.foot_crossing
            or not result.vehicle_open_visible or result.opening != "vehicle" or result.direction not in ("in","out")
            or not 0 <= (now_local()-start).total_seconds() <= 600
            or os.getenv("MONCOES_GATE_ADMIN","1").lower() in ("0","off","false")):
        return False
    mode = get_state("gate_admin_from","")
    if mode == "off" or (not mode and os.getenv("MONCOES_MODE","observe") != "production"):
        return False
    if mode and start.timestamp() < float(mode):
        return False
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("""CREATE TABLE IF NOT EXISTS gate_notices(
            event_key TEXT PRIMARY KEY, instant INTEGER, direction TEXT)""")
        instant = int(start.timestamp())
        con.execute("DELETE FROM gate_notices WHERE instant < ?",(int(now_local().timestamp())-86400,))
        if con.execute("""SELECT 1 FROM gate_notices WHERE event_key=?
                OR (direction=? AND instant BETWEEN ? AND ?)""",
                (key,result.direction,instant-15,instant+15)).fetchone():
            return False
        con.execute("INSERT INTO gate_notices VALUES(?,?,?)",(key,instant,result.direction))
    return True


def admin_config(option):
    if option not in {"on","off","status"}:
        raise ValueError("Use on, off ou status")
    active = bool(os.getenv("PORTAL_BASE_URL","").strip() and os.getenv("PORTAL_INGEST_TOKEN","").strip())
    if option == "on":
        if active:
            set_state("gate_admin_from",str(now_local().timestamp()))
        else:
            print("Portal sem configuração. Não foi possível habilitar os avisos.")
    if option == "off":
        set_state("gate_admin_from","off")
        with db() as con:
            queue(con)
            con.execute("DELETE FROM gate_queue")
    mode = get_state("gate_admin_from","")
    enabled = (active and mode != "off" and (bool(mode) or os.getenv("MONCOES_MODE")=="production")
               and os.getenv("MONCOES_GATE_ADMIN","1").lower() not in ("0","off","false"))
    print("Aviso administrativo de portão:", "habilitado" if enabled else "desabilitado",
          "| Nenhum push de teste. Confira a inscrição no Monções Alertas.")


def candidates(rows, cameras):
    """Inventory the entire period, even if the normal report shows only four rows."""
    found = []
    for row in rows:
        cam = cameras.get(str(row["dvr"]),{}).get("channels",{}).get(str(row["channel"]),{})
        if not enabled(cam) or row["error"]:
            continue
        desc = (row["description"] or "").lower()
        if desc.startswith("uso da passagem lateral destinada"):
            continue
        if (row["category"] == PED or
                re.search(r"pedestre|a pé|passagem (lateral|estreita)|atravess|pessoa.{0,50}(portão|vão|grade)",desc)):
            found.append(row)
    return found


def priority(row):
    """Rank only for review. A text match cannot decide a crossing."""
    desc = (row["description"] or "").lower()
    person = re.search(r"\b(pessoas?|pedestres?|alguém|a pé)\b",desc)
    negative = re.search(r"(?:sem|nenhum[ao]?|não há|não se (?:vê|observa)) (?:uma? )?(?:pessoa|pedestre)",desc)
    explicit = row["category"] == PED
    if negative or (not person and not explicit):
        return 0
    side = re.search(r"estreit[ao]|(?:vão|passagem|acesso|porta|portão) lateral|para pedestres",desc)
    closed = re.search(r"portão[^.]{0,65}fechado",desc)
    motion = re.search(r"atravess|cruz[ao]|passando pela|passou pel|passagem a pé",desc)
    vehicle = re.search(r"(portão (?:de veículos|veicular|grande)|vão (?:aberto|veicular|grande))",desc)
    outward = re.search(r"para (?:a rua|a calçada|o exterior|fora da garagem)|saída a pé|saindo pelo|sai pelo",desc)
    # Leaving the field of view is not the same as leaving the property.
    if side or closed:
        return 1
    score = 2 + bool(explicit) + 4*bool(motion) + 2*bool(vehicle) + 8*bool(outward)
    if motion and re.search(r"outro lado|lado oposto",desc):
        score += 2
    if str(row["dvr"])=="100" and str(row["channel"])=="3":
        score += 2
    return score


def recheck(rows, cameras, root, evidence=None):
    """Sample evidence first. Also check plausible misses without a saved image."""
    items = candidates(rows,cameras)
    results = {}
    ranked = sorted((r for r in items if priority(r)>0),
                    key=lambda r:(priority(r),r["started_at"]),reverse=True)
    attempted = evaluated = exits = entries = 0
    selected = []
    missing = 0
    for row in ranked:
        path = Path(row["evidence_path"]) if row["evidence_path"] else None
        if not path or not path.is_file():
            if missing >= 2:
                continue
            missing += 1
            path = None
        selected.append((row,path))
        if len(selected)==6:
            break
    # At most two targeted DVR lookups and six analyses across all cameras.
    for row,path in selected:
        attempted += 1
        work = root/f"gate-{attempted}"
        work.mkdir(exist_ok=True)
        cam = cameras[str(row["dvr"])]["channels"][str(row["channel"])]
        try:
            if path is None:
                start = datetime.fromisoformat(row["started_at"]).astimezone()
                stop = start + timedelta(seconds=20)
                if row["ended_at"]:
                    stop = min(stop,datetime.fromisoformat(row["ended_at"]).astimezone())
                frames = sequence.capture(cameras[str(row["dvr"])]["host"],int(row["channel"]),
                    start,stop,work,int(cam.get("rotate",0)),audit=True)
                paths = [frames[n] for n in sorted(frames)]
            else:
                with Image.open(path) as sheet:
                    w,h = sheet.width//2,sheet.height//2
                    paths = []
                    for i in range(4):
                        x,y = i%2*w,i//2*h
                        tile = sheet.crop((x,y,x+w,y+h))
                        p = work/f"tile{i}.png"
                        tile.save(p)
                        paths.append(p)
            sheet_path = work/"contact.jpg"
            ans = inspect(cam,paths,sheet_path,audit=True)
            source = "DVR" if path is None else "Mosaico"
            if isinstance(ans,Crossing):
                evaluated += 1
                if ans.category == PED and ans.status == "potential_occurrence":
                    exits += int(ans.direction == "out")
                    entries += int(ans.direction == "in")
            if evidence is not None and sheet_path.exists():
                evidence.append((row, ans, sheet_path, source))
            results[row["event_key"]] = source+" | "+ans.description
            print(f"Portão {row['dvr']}/{row['channel']} {row['started_at']} | {ans.category} | "
                  f"{ans.description[:180]}", flush=True)
        except Exception as exc:
            results[row["event_key"]] = (str(exc) if isinstance(exc,sequence.PlaybackError)
                                          else "Revisão indisponível / " + type(exc).__name__)
            if getattr(exc,"status_code",0) in (401,403,429):
                break
    print(f"Portão | {len(items)} registros candidatos | {attempted} selecionados | "
          f"{evaluated} classificações estruturadas válidas | {exits} possíveis saídas e "
          f"{entries} possíveis entradas pelo vão veicular | sem aviso retroativo",flush=True)
    return results


def queue(con):
    con.execute("""CREATE TABLE IF NOT EXISTS gate_queue(
        event_key TEXT PRIMARY KEY, payload TEXT, due INTEGER, expires INTEGER, attempts INTEGER)""")


def enqueue(payload):
    import json
    now = int(now_local().timestamp())
    with db() as con:
        queue(con)
        con.execute("INSERT OR IGNORE INTO gate_queue VALUES(?,?,?,?,0)",
                    (payload["event_key"],json.dumps(payload),now,now+900))


def flush(post):
    """Portal deduplicates by event_key. Never retry an accepted event as a new alarm."""
    import json
    now = int(now_local().timestamp())
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        queue(con)
        expired = con.execute("DELETE FROM gate_queue WHERE expires <= ?",(now,))
        if expired.rowcount:
            log.warning("%d aviso(s) do portão expiraram sem confirmação",expired.rowcount)
        pending = con.execute("SELECT * FROM gate_queue WHERE due<=? ORDER BY due LIMIT 8",(now,)).fetchall()
        for r in pending:
            con.execute("UPDATE gate_queue SET attempts=attempts+1,due=? WHERE event_key=?",
                        (now+60,r["event_key"]))
    for r in pending:
        if post(json.loads(r["payload"])):
            with db() as con:
                con.execute("DELETE FROM gate_queue WHERE event_key=?",(r["event_key"],))


if __name__ == "__main__":
    import sys
    admin_config(sys.argv[1] if len(sys.argv)>1 else "status")
