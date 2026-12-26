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
from pydantic import PrivateAttr
from PIL import Image

import front_gate
import allowance
import vision
import visual_api
from ai import Analysis
from common import data_url, db, get_state, make_contact_sheet, now_local, set_state
from sequence import uncertain, SYSTEM_SEQUENCE

log = logging.getLogger("moncoes-monitor")
PED = "pedestrian_garage_access"
DIRECTION = {"out":"Saída a pé", "in":"Entrada a pé", "unknown":"Sentido incerto"}
PROMPT = """Identifique o vão e o sentido. side é a passagem estreita autorizada
(à esquerda na frontal), mesmo junto à grade. vehicle só no vão largo dos carros
visivelmente aberto. Procure a mesma trajetória a pé em lados opostos desse vão
em IDs distintos. Cite before e after (-1 se ausentes). out da garagem para a rua,
in no inverso. Grade contínua entre pessoa e câmera = pessoa do lado de fora. Na frontal o pilar divide os vãos. Compare os pés com a base do portão. Proximidade, calçada,
sumir, entrar no carro ou vista interna sem limiar não bastam. Na dúvida unknown.
Só a lateral = normal_activity. Travessia a pé pelo vão largo = pedestrian_garage_access.
Preserve riscos independentes. IDs indicam ordem, não duração. Não deduza segundos."""


class LocalGate(Analysis):
    """Only the physical grille was checked, no semantic judgment."""


class GateFailure(Analysis):
    fatal: bool = False


class Crossing(Analysis):
    _reused: bool = PrivateAttr(default=False)
    opening: Literal["vehicle", "side", "unknown", "none"]
    direction: Literal["in", "out", "unknown"]
    before: int
    after: int
    foot_crossing: bool
    vehicle_open_visible: bool


def enabled(cam):
    return "GARAGE_PEDESTRIAN" in cam.get("rules", [])


def gate_details(paths, folder):
    """Second local look at the wide opening when full-frame SSD found nobody."""
    frames = dict(enumerate(paths))
    peak, after = max(vision.scores(frames, vision.VEHICLE_VIEW), default=(0, 0))
    if peak < .14:
        return []
    folder.mkdir(parents=True, exist_ok=True)
    details = []
    for n in range(max(0,after-2),min(len(paths),after+2)):
        path = folder / f"wide-{n}.jpg"
        with Image.open(paths[n]) as im:
            im.crop(tuple(round(c*s) for c,s in zip(vision.VEHICLE_VIEW,im.size*2))).save(
                path, quality=90)
        details.append(path)
    return details


def check(answer, frames):
    # Other safety hazards must not be suppressed by a pedestrian near the gate.
    if answer.status == "critical" and answer.category not in (
            PED, "normal_activity", "background_motion", "uncertain_context"):
        return answer.model_copy(update={"needs_human_review": True})
    if answer.opening == "side" and answer.category in (PED,"normal_activity","background_motion","uncertain_context"):
        return answer.model_copy(update=dict(status="normal", category="normal_activity",
            description="Uso da passagem lateral destinada aos pedestres.",
            rule_reference="Passagem regular de pedestres",needs_human_review=False))
    if answer.category not in (PED,"normal_activity","uncertain_context","background_motion"):
        return answer
    if not (answer.foot_crossing or answer.category == PED):
        if answer.status == "critical":
            return answer.model_copy(update=uncertain("Gravidade incompatível. Conferir a gravação.").model_dump())
        return answer
    a,b = answer.before,answer.after
    supported = (answer.foot_crossing and answer.vehicle_open_visible and a in frames and b in frames and a < b
                 and frames[a].read_bytes() != frames[b].read_bytes())
    if not supported or answer.direction == "unknown" or answer.opening != "vehicle":
        return answer.model_copy(update=uncertain(
            "Travessia, vão ou sentido inconclusivo. Revisar a gravação.").model_dump())
    return answer.model_copy(update=dict(
        category=PED, status="potential_occurrence", needs_human_review=True,
        description=f"{DIRECTION[answer.direction]} pelo vão veicular (IDs {a} e {b}). " + answer.description[:220],
        rule_reference="Diretriz da administração sobre circulação de pedestres. Revisar imagens."))


def classify(cam, frames, path, *, audit=False, scope=""):
    # Six observations in one request instead of independent calls on every frame.
    if len(frames) < 2:
        return uncertain("Quadros insuficientes para determinar a travessia.")
    model = os.getenv("MONCOES_AI_TRIAGE_MODEL","gpt-6-luna")
    sheet = vision.grid(frames, path, 2, 416, 234)
    answer = visual_api.analyze(
        OpenAI, Crossing, model=model, stage="gate_recheck" if audit else "gate",
        instructions=SYSTEM_SEQUENCE, content=[
            {"type":"input_text","text":PROMPT+"\n"+visual_api.brief(cam)},
            {"type":"input_image","image_url":data_url(sheet),"detail":"high"}],
        effort=os.getenv("MONCOES_AI_TRIAGE_REASONING","none"), limits=allowance.GATE,
        timeout=65, audit=audit, scope=scope)
    return check(answer, frames)


def inspect(cam, paths, out, *, audit=False, frontal=False, hold="", people=None, scope=""):
    frames = paths if isinstance(paths, dict) else dict(enumerate(paths))
    if not frames:
        return GateFailure(**uncertain("Sem imagens do portão.").model_dump())
    views = front_gate.profiles(frames) if frontal else {}
    boxed = {n:people[p] for n,p in frames.items() if people and p in people}
    pair = front_gate.pairs(views, boxed) if views and boxed else ()
    selection = vision.sample(frames, box=vision.VEHICLE_VIEW if frontal else None)
    if pair:
        # Include both sides of the crossing within the same six-image ceiling.
        required = set(pair) | {min(frames), max(frames)}
        selection = sorted(required) + [n for n in selection if n not in required]
    chosen = {n:frames[n] for n in sorted(selection[:6])}
    blocked = front_gate.closed(views)
    try:
        if audit and blocked:
            # This replay is specific to pedestrian crossings. The live path
            # always retains its full safety analysis, even with closed bars.
            result = LocalGate(**uncertain(
                "Grade contínua nos quadros disponíveis. Travessia veicular sem suporte visual."
            ).model_dump())
        elif hold:
            raise sequence.AnalysisError("IA suspensa após " + hold)
        else:
            result = classify(cam, chosen, out.parent/"gate-grid.jpg",audit=audit,scope=scope)
    except Exception as exc:
        known = isinstance(exc, (allowance.Limit, sequence.AnalysisError))
        reason = str(exc) if known else "IA / " + type(exc).__name__
        log.warning("Avaliação do portão indisponível (%s)", reason)
        result = GateFailure(**uncertain(
            f"{reason}. Conferir imagens do portão sem avaliação da IA.").model_dump(),
            fatal=isinstance(exc, sequence.AnalysisError) and exc.fatal)
    if isinstance(result, Crossing) and result.category == PED:
        if (result.before not in chosen or result.after not in chosen or
                not all(t in frames for t in range(result.before, result.after+1))):
            result = result.model_copy(update=uncertain(
                "Há lacunas entre os lados do portão. Conferir o trecho original.").model_dump())
        elif frontal:
            if audit and not blocked and people is None:
                detected = front_gate.detections(frames, cam)
                boxed = {n:detected[p] for n,p in frames.items() if p in detected}
            if blocked or not front_gate.supports(views,boxed,result.before,result.after,result.direction):
                reason = ("Grade contínua no vão grande." if blocked else
                          "Abertura e trajetória pelo vão grande sem confirmação local.")
                result = result.model_copy(update=uncertain(
                    reason + " Conferir a gravação.").model_dump())
    elif (pair and isinstance(result,Crossing) and result.status == "normal"):
        result = result.model_copy(update=uncertain(
            "Movimento no limiar do portão diverge da leitura da IA. Conferir imagens.").model_dump())
    # The portal and historical reports expect a standard 2x2 evidence sheet.
    keep = set()
    if isinstance(result,Crossing):
        keep = {n for n in (result.before,result.after) if n in chosen}
    for n in (min(chosen),max(chosen),*vision.sample(chosen,4),*chosen):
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
        if (row["category"] == PED or desc.startswith("ia /") or
                re.search(r"pedestre|a pé|passagem (lateral|estreita)|atravess|"
                          r"(?:pessoa|alguém|indivíduo).{0,90}(?:portão|vão|grade|garagem|acesso|rua|calçada)|"
                          r"(?:portão|garagem|vão).{0,70}(?:pessoa|alguém|indivíduo)", desc)):
            found.append(row)
    return found


def frontal(row):
    return str(row["dvr"]) == "100" and int(row["channel"]) == 3


def priority(row):
    """Only a selection hint. Negated mentions, sidewalks and side doors rank last."""
    desc = (row["description"] or "").lower()
    explicit = row["category"] == PED
    if desc.startswith("ia /"):
        return 5 if frontal(row) else 3
    affirmative = re.sub(r"(?:sem|nenhum[ao]?|não há|não se (?:vê|observa)) (?:uma? )?"
                         r"(?:pessoas?|pedestres?|alguém)\b", "", desc)
    if not re.search(r"\b(pessoas?|pedestres?|alguém|indivíduos?|a pé)\b", affirmative):
        if not explicit or affirmative != desc:
            return 0
    side = re.search(r"estreit[ao]|(?:vão|passagem|acesso|porta|portão) lateral|para pedestres",desc)
    closed = re.search(r"portão (?:amplo |maior )?(?:de veículos |veicular |grande )?"
                       r"(?!lateral)[^.]{0,32}fechado", desc)
    motion = re.search(r"atravess|cruz[ao]|passando pela|passou pel|passagem a pé|transpõe",desc)
    vehicle = re.search(r"(?:portão|vão) (?:de veículos|veicular|grande|largo|amplo)",desc)
    open_gate = re.search(r"(?:portão|vão) (?:de veículos|veicular|grande|largo|amplo)[^.]{0,30}abert", desc)
    outward = re.search(r"para (?:a rua|a calçada|o exterior|fora da garagem)|saída a pé|"
                        r"saindo pel[oa]|sai pel[oa]|da garagem para fora|de dentro para fora",desc)
    if not (vehicle and (open_gate or outward) and not (side and closed)) and (
            side or closed or re.search(r"(?:pela|na) calçada|do lado de fora",desc)):
        return 1
    score = 2 + 2*explicit + 4*bool(motion) + 3*bool(vehicle) + 9*bool(outward)
    if motion and re.search(r"outro lado|lado oposto",desc):
        score += 2
    return score + 2*frontal(row) + 3*bool(open_gate)


def local_rank(path):
    """Movement near the wide opening ranks a clip. It can never confirm a crossing."""
    try:
        with Image.open(path) as img:
            img.draft("L", (512,288))
            w,h = img.width//2,img.height//2
            pieces = [img.crop((x,y,x+w,y+h)) for y in (0,h) for x in (0,w)]
            wide = [vision.thumb(p, vision.VEHICLE_VIEW) for p in pieces]
            side = [vision.thumb(p, (.24,.04,.49,.65)) for p in pieces]
        def peak(views):
            return max(vision.change(a,b) for a,b in zip(views,views[1:]))
        main = peak(wide)
        lateral = peak(side)
        if lateral > max(.25, 1.7 * main):
            return -5
        if main < .06:
            return -1
        return 3 if main >= .14 else 1
    except (OSError, ValueError, Image.DecompressionBombError):
        return 0


def select(items, local=None):
    """Rank existing evidence locally, diversify the six slots across episodes."""
    ranked = []
    for row in items:
        score = priority(row)
        path = Path(row["evidence_path"]) if row["evidence_path"] else None
        if not path or not path.is_file():
            path = None
        elif frontal(row):
            # Screen every saved frontal mosaic locally, even beyond six AI slots.
            if local is not None:
                try:
                    with Image.open(path) as image:
                        w,h = image.width//2, image.height//2
                        views = {i:front_gate.measure(image.crop((x,y,x+w,y+h)))
                                 for i,(x,y) in enumerate(((0,0),(w,0),(0,h),(w,h)))}
                    if front_gate.closed(views):
                        local[row["event_key"]] = "Só grade local | Grade contínua nas amostras. Sem confirmação de travessia."
                        continue
                except (OSError, ValueError, Image.DecompressionBombError):
                    pass
            if score > 1 or (score > 0 and row["category"] == PED):
                score += local_rank(path)
        if score > 1 or (score > 0 and row["category"] == PED):
            ranked.append((score,row,path))
    ranked.sort(key=lambda r: (r[0],r[1]["started_at"]), reverse=True)
    selected, times = [], []
    missing = 0
    for _,row,path in ranked:
        if path is None and missing >= 2:
            continue
        start = datetime.fromisoformat(row["started_at"]).astimezone()
        key = row["dvr"],row["channel"]
        if any(other==key and abs((start-when).total_seconds()) < 15 for other,when in times):
            continue
        times.append((key,start))
        selected.append((row,path))
        missing += int(path is None)
        if len(selected) == 6:
            break
    return selected


def recheck(rows, cameras, root, evidence=None, *, hold=""):
    """At most two targeted DVR lookups and six analyses across all cameras."""
    items = candidates(rows,cameras)
    results = {}
    attempted = evaluated = exits = entries = 0
    selected = select(items, results)
    screened = len(results)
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
                paths = frames  # Keep the DVR offsets, including holes.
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
            ans = inspect(cam,paths,sheet_path,audit=True,frontal=frontal(row),hold=hold,scope=row["event_key"])
            if isinstance(ans, GateFailure):
                if path is None:
                    vision.preserve(frames,row["dvr"],row["channel"],start,"gate_recheck")
                if ans.fatal:
                    hold = ans.description.split(".")[0]
            source = "DVR" if path is None else "Mosaico"
            if isinstance(ans,LocalGate):
                source += " | Só grade local"
            elif isinstance(ans,Crossing):
                if getattr(ans, "_reused",False):
                    source += " | Reuso local"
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
          f"{screened} mosaicos com grade contínua na triagem local | {evaluated} classificações estruturadas válidas | {exits} possíveis saídas e "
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
