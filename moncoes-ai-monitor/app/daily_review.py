"""Manual comparison in the regular daily report. No replacement of event history."""
from __future__ import annotations

import os
from itertools import groupby
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import escape

from reportlab.lib import colors
from reportlab.lib.units import cm
from reportlab.platypus import Image, KeepTogether, PageBreak, Paragraph, Table, TableStyle

import sequence
import door_watch


@dataclass
class Result:
    start: datetime
    end: datetime
    old: str | None
    reading: sequence.Reading | None = None
    failure: str = ""
    retry: bool = False
    skipped: bool = False
    anchor: tuple[datetime, datetime] | None = None
    indexed: tuple[int,...] = ()
    index_state: str = ""

    @property
    def route(self):
        if self.skipped:
            return "Não consultado"
        if self.retry:
            return "Recuperação"
        if self.failure:
            return "Falha"
        if not self.old:
            return "Fora dos eventos"
        if not self.reading.decision.should_analyze:
            return "Filtro barraria"
        return "Evento original"


def parse_request(args, cameras, now):
    key, day, begin, finish = args
    try:
        dvr, channel = key.split("/")
        cam = cameras[dvr]["channels"][channel]
        start, end = [datetime.strptime(f"{day} {t}", "%Y-%m-%d %H:%M").astimezone()
                      for t in (begin, finish)]
    except (KeyError, ValueError) as e:
        raise ValueError("Use DVR/CANAL AAAA-MM-DD HH:MM HH:MM no horário local") from e
    if not cam.get("enabled") or not sequence.enabled(cam):
        raise ValueError("Câmera sem revisão sequencial habilitada")
    if not start < end <= now or end-start > timedelta(minutes=5):
        raise ValueError("Escolha até cinco minutos já gravados")
    if not all(os.getenv(k, "").strip() for k in ("OPENAI_API_KEY", "DVR_PASS")):
        raise ValueError("Verifique configuração de IA e DVR na VM")
    return dvr, int(channel), start, end


def plan(request, rows):
    dvr, channel, start, end = request
    cursor = start
    for row in rows:
        if str(row["dvr"]) != dvr or row["channel"] != channel:
            continue
        a = max(start, datetime.fromisoformat(row["started_at"]).astimezone(), cursor)
        b = min(end, datetime.fromisoformat(row["ended_at"]).astimezone()
                if row["ended_at"] else a)
        if b <= a:
            continue
        if a > cursor:
            for x, y in sequence.spans(cursor, a):
                yield Result(x, y, None)
        for x, y in sequence.spans(a, b):
            yield Result(x, y, row["final_status"] or "error")
        cursor = b
    if cursor < end:
        for x, y in sequence.spans(cursor, end):
            yield Result(x, y, None)


def recovery_windows(r):
    """One bounded retry per half, or only missing seconds of partial reads."""
    span = int((r.end-r.start).total_seconds())
    if not r.reading:
        cut = r.start + timedelta(seconds=span//2)
        if span >= 4:
            yield Result(r.start, cut, r.old, retry=True)
            yield Result(cut, r.end, r.old, retry=True)
        return
    missing = sorted(set(range(span)) - set(r.reading.seconds))
    # Keep an explicit gap if the stream is badly fragmented. Never synthesize frames.
    gaps = []
    for _, group in groupby(enumerate(missing), key=lambda pair: pair[1]-pair[0]):
        offsets = [n for _, n in group]
        gaps.append((offsets[0], offsets[-1]+1))
    for a, b in sorted(gaps, key=lambda gap: gap[0]-gap[1])[:2]:
        yield Result(r.start + timedelta(seconds=a), r.start + timedelta(seconds=b),
                     r.old, retry=True)


def indexed_ranges(host, channel, start, end):
    # Query the actual DVR file catalog, including regular recordings. A missing
    # or incomplete catalog never eliminates a primary attempt.
    import monitor
    try:
        files = monitor.search_motion(host, channel, start-timedelta(seconds=sequence.PREROLL),
                                      end+timedelta(seconds=2), all_files=True)
        files = [(a,b) for a,b in files if a < end and b > start]
        print(f"DVR | {len(files)} intervalo(s) indexado(s)",flush=True)
        return files
    except Exception as exc:
        print(f"Índice do DVR indisponível ({type(exc).__name__}). Busca direta.",flush=True)
        return None


def indexed_retry(r, files):
    """Bound recovery. Primary reads never depend on the DVR index being complete."""
    if r.reading:
        windows = [(p.start,p.end) for p in recovery_windows(r)]
    else:
        windows = [(r.start,r.end)]
    count = 0
    for start,end in windows:
        match = sequence.aligned_ranges(start,end,files)
        if match:
            for x,y,bounds in match:
                if count >= 2:
                    return
                yield Result(x,y,r.old,retry=True,anchor=bounds if bounds != (x,y) else None)
                count += 1
            # A hole bracketed by valid pictures merits a second, different
            # seek if the file-aligned read also fails. Never repeat a success.
            if r.reading and len(windows)==1 and count==1:
                a = int((start-r.start).total_seconds())
                b = int((end-r.start).total_seconds())
                if a-1 in r.reading.seconds and b in r.reading.seconds:
                    bounds = (start-timedelta(seconds=1),end+timedelta(seconds=1))
                    if bounds not in (match[0][2], (r.start,r.end)):
                        yield Result(start,end,r.old,retry=True,anchor=bounds)
        elif r.reading:
            if count < 2:
                # When RTSP seeks into a gap fail, start where this DVR has
                # already returned a picture. Clip pre-roll in sequence.capture.
                delta = int((start-r.start).total_seconds())
                earlier = [n for n in r.reading.seconds if 0 <= n < delta]
                anchor = None
                if earlier:
                    lead = min((n for n in earlier if delta-n <= sequence.PREROLL),default=None)
                    if lead is not None and (lead != 0 or end != r.end):
                        anchor = (r.start+timedelta(seconds=lead),end)
                yield Result(start,end,r.old,retry=True,anchor=anchor)
                count += 1
        elif files and "RTSP 404" in r.failure and not any(a<end and b>start for a,b in files):
            # A populated catalogue indicates a recording gap. Avoid two more
            # blind 404s per window. Probe once near an adjacent file boundary.
            at_end = any(a == end for a,_ in files)
            at_start = any(b == start for _,b in files)
            if (at_end or at_start) and (end-start).total_seconds() > 3:
                dt = timedelta(seconds=3)
                x,y = (end-dt,end) if at_end else (start,start+dt)
                yield Result(x,y,r.old,retry=True)
        else:
            yield from recovery_windows(r)


def run(request, rows, cameras, root):
    dvr, channel, start, end = request
    host = cameras[dvr]["host"]
    cam = cameras[dvr]["channels"][str(channel)]
    results = list(plan(request, rows))
    if len(results) > 32:
        raise ValueError("Muitos fragmentos. Reduza a janela de revisão.")
    catalog = indexed_ranges(host, channel, start, end)
    files = catalog or []
    indexed = {i for a,b in files for i in range(int((max(start,a)-start).total_seconds()),
                                                  int((min(end,b)-start).total_seconds()))}
    index_state = "indisponível" if catalog is None else "com arquivos" if files else "sem intervalos"
    captured, sent, covered = set(), set(), set()
    retries, scheduled = [], {(r.start,r.end,None) for r in results}
    preferred = set()
    stop = hold = ""

    def recover(item):
        for r in indexed_retry(item,files):
            retry_key = (r.start,r.end,r.anchor)
            if retry_key not in scheduled:
                scheduled.add(retry_key)
                retries.append(r)
                if item.reading or any(a<r.end and b>r.start for a,b in files):
                    preferred.add(retry_key)

    # First attempt every original window. An empty interval says nothing about its neighbours.
    primary = sorted(results, key=lambda x: x.old is None)
    for label, batch in (("Leitura", primary), ("Recuperação", retries)):
        if batch is retries:
            # Spend bounded recovery time on partially decoded or indexed gaps first.
            retries.sort(key=lambda r: (r.start,r.end,r.anchor) not in preferred)
            del retries[12:]
        for i, r in enumerate(batch, 1):
            tag = r.start.strftime("%H:%M:%S")
            offset = int((r.start-start).total_seconds())
            if r.retry and all(t in captured for t in range(offset, int((r.end-start).total_seconds()))):
                r.skipped = True
                r.failure = "Imagens já recuperadas em outra leitura"
                continue
            if stop:
                r.skipped = True
                r.failure = "Não consultado após " + stop
                print(f"  {tag} - {r.failure}", flush=True)
                continue
            print(f"{label} [{i}/{len(batch)}] {tag} - consultando DVR...", flush=True)
            try:
                prior = ""
                for previous in reversed(primary):
                    last = previous.reading
                    if (previous.start < r.start and last and last.sent
                            and max(last.sent) >= (previous.end-previous.start).total_seconds()-1):
                        prior = sequence.context(last,previous.end,r.start)
                        if prior:
                            break
                reading = sequence.review(cam, host, dvr, channel, r.start, r.end,
                                          root / f"recheck-{int(r.retry)}-{i}", audit=True,
                                          anchor=r.anchor, hold=hold, prior=prior)
                r.reading = reading
                captured.update(offset+n for n in reading.seconds)
                if not reading.reused:
                    sent.update(offset+n for n in reading.sent)
                if reading.evaluated:
                    covered.update(offset+n for n in reading.sent)
                if reading.fatal:
                    # Suspend API use, not local capture or evidence retention.
                    hold = reading.failure
                label_detail = f" | {reading.transport} | {reading.kind}" if reading.transport else ""
                if reading.reused:
                    label_detail += " | reuso local, sem nova chamada"
                if not reading.evaluated:
                    label_detail += " | " + reading.final.description
                print(f"  {r.route} | {reading.final.status} | {reading.final.category}"
                      f" | {len(reading.seconds)} quadros | {len(reading.sent)} com resposta associada{label_detail}",
                      flush=True)
                if not r.retry:
                    recover(r)
            except Exception as exc:
                diagnostic = isinstance(exc, (sequence.PlaybackError, sequence.AnalysisError))
                r.failure = str(exc) if diagnostic else "Processamento / " + type(exc).__name__
                if diagnostic and exc.fatal:
                    stop = r.failure
                elif not r.retry and isinstance(exc, sequence.PlaybackError) and exc.splittable:
                    recover(r)
                print(f"  Sem avaliação - {r.failure}", flush=True)
    results.extend(retries)
    results.sort(key=lambda r: (r.start, r.retry))
    for r in results:
        offset = int((r.start-start).total_seconds())
        r.indexed = tuple(n for n in range(int((r.end-r.start).total_seconds())) if n+offset in indexed)
        r.index_state = index_state
    opened, linked = None, []
    for r in results:
        if r.reading is None:
            continue
        if door_watch.correlate(r.reading, opened, r.start):
            linked.append(f"{opened:%H:%M:%S} e {r.start:%H:%M:%S} ({r.reading.kind})")
        if r.reading.door:
            opened = r.start + timedelta(seconds=r.reading.door_id)
    hits = [r for r in results if r.reading and r.reading.final.category == sequence.REMOVAL]
    total = int((end-start).total_seconds())
    if not covered and captured:
        note = "Inconclusivo. Nenhum trecho recebeu classificação válida da IA."
    elif any(r.route == "Evento original" for r in hits):
        note = "A nova análise sinalizou possível saída com objeto em evento registrado. Confira a porta e a trajetória."
    elif hits:
        note = "Indício somente na busca complementar. O fluxo automático ainda poderia perder a ação."
    elif any(r.reading and r.reading.transport for r in results):
        note = "Inconclusivo. Há indício a revisar. A origem do objeto não foi confirmada."
    elif len(covered) < total or any(r.reading and r.reading.final.status == "uncertain" for r in results):
        note = "Inconclusivo. Há falhas, lacunas ou ambiguidade. Nenhuma saída com objeto foi confirmada pela análise."
    else:
        note = "A nova análise não sinalizou saída com objeto nas imagens examinadas. Isso não exclui a ocorrência."
    failures = sum(bool(r.reading and r.reading.failure) for r in results)
    errors_404 = sum("RTSP 404" in r.failure and not r.skipped for r in results)
    summary = (f"{len(captured)}/{total} segundos com imagem recuperada do DVR. "
               f"{len(sent)}/{total} com imagem enviada e resposta recebida. "
               f"{len(covered)}/{total} com classificação válida da IA. {note}")
    reused = sum(1 for r in results if r.reading and r.reading.reused)
    if reused:
        summary += f" {reused} classificação(ões) reutilizada(s) localmente."
    if failures:
        summary += f" {failures} trecho(s) sem classificação válida."
    if errors_404:
        summary += f" {errors_404} retorno(s) RTSP 404."
    if linked:
        summary += " Acesso e transporte próximos no tempo em " + ", ".join(linked[:3]) + "."
    if len(captured)>len(covered):
        summary += f" {len(captured)-len(covered)} s com imagens apenas para inspeção local."
    if retries:
        recovered = sum(bool(r.reading) for r in retries)
        attempted = sum(not r.skipped for r in retries)
        summary += f" Recuperação com imagens em {recovered}/{attempted} tentativas."
    if stop:
        summary += f" Interrupção por {stop}."
    if hold:
        summary += f" Consultas à IA suspensas após {hold}."
    print(diagnostics(results),flush=True)
    print(summary, flush=True)
    return summary, results


def coverage(results):
    """One state per actual second. Preserve overlaps, retries and uncovered gaps."""
    start = min(r.start for r in results)
    size = int((max(r.end for r in results)-start).total_seconds())
    indexed, local, valid, transport = set(),set(),set(),set()
    for r in results:
        k = int((r.start-start).total_seconds())
        indexed.update(k+t for t in r.indexed)
        read = r.reading
        if not read:
            continue
        local.update(k+t for t in read.seconds)
        if read.evaluated:
            valid.update(k+t for t in read.sent)
            if read.transport:
                transport.update(k+t for t in read.cited if t in read.sent)
    return start,size,indexed,local,valid,transport


def diagnostics(results):
    start,size,indexed,local,_,_ = coverage(results)
    missing = set(range(size)) - local
    state = results[0].index_state
    if indexed:
        message = f"DVR | {len(indexed)} s no índice."
        if missing:
            message += (f" Dos {len(missing)} s sem imagens, {len(missing & indexed)} s têm arquivo "
                        f"indicado e {len(missing-indexed)} s não constam do índice consultado.")
        if local-indexed:
            message += f" A leitura direta encontrou {len(local-indexed)} s fora do índice."
    else:
        message = f"DVR | Índice {state}. A leitura direta recuperou {len(local)} s de {size} s."
    if missing:
        gaps = []
        for _,block in groupby(enumerate(sorted(missing)),lambda v:v[1]-v[0]):
            group = [n for _,n in block]
            gaps.append((group[0],group[-1]+1))
        a,b = max(gaps,key=lambda pair:pair[1]-pair[0])
        message += (f" Maior lacuna de {start+timedelta(seconds=a):%H:%M:%S} "
                    f"até {start+timedelta(seconds=b):%H:%M:%S} ({b-a} s).")
        message += " Falha de leitura não comprova ausência de gravação."
    return message


def episodes(results):
    """Group nearby citations, never merge evidence into a removal verdict."""
    start,_,_,local,_,_ = coverage(results)
    spans = []
    for r in results:
        read = r.reading
        if not (read and read.evaluated and read.transport):
            continue
        k = int((r.start-start).total_seconds())
        ids = sorted(set(read.cited).intersection(read.sent))
        if not ids:
            continue
        for _,block in groupby(ids,lambda t:sum(n not in read.seconds for n in range(t))):
            times = [k+n for n in block]
            spans.append((times[0],times[-1],r.route,read.kind))
    groups = []
    for a,b,route,kind in sorted(spans):
        if (not groups or a>groups[-1][1]+2 or
                any(t not in local for t in range(groups[-1][1],a+1))):
            groups.append([a,b,set(),set()])
        last = groups[-1]
        last[1] = max(last[1], b)
        last[2].add(route)
        if kind and kind != "tipo incerto":
            last[3].add(kind)
    for a,b,routes,kinds in groups:
        interval = (start+timedelta(seconds=a)).strftime("%H:%M:%S")
        if a!=b:
            interval += " a " + (start+timedelta(seconds=b)).strftime("%H:%M:%S")
        kind = next(iter(kinds)) if len(kinds)==1 else "tipo incerto"
        yield f"{interval} | {kind} | " + ", ".join(sorted(routes))


def timeline(results):
    from reportlab.graphics.shapes import Drawing, Rect, String
    start,size,indexed,local,valid,transport = coverage(results)
    width = 16*cm
    drawing = Drawing(width,53)
    palette = ("#DDE3EA","#D98B37","#6297CD","#0E736C","#953759")
    for t in range(size):
        code = 4 if t in transport else 3 if t in valid else 2 if t in local else int(t in indexed)
        drawing.add(Rect(t*width/size,28,width/size+.05,10,
                         fillColor=colors.HexColor(palette[code]),strokeColor=None))
    for t in range(0,size+1,60):
        anchor = "start" if not t else "end" if t == size else "middle"
        drawing.add(String(t*width/size,41,(start+timedelta(seconds=t)).strftime("%H:%M:%S"),
                           fontSize=8, textAnchor=anchor))
    labels = ("Sem amostra","Falha com índice","Só imagem","IA válida","Transporte citado")
    for i,label in enumerate(labels):
        x = (0,89,192,273,350)[i]
        drawing.add(Rect(x,9,7,7,strokeColor=None,fillColor=colors.HexColor(palette[i])))
        drawing.add(String(x+11,9,label,fontSize=8))
    return drawing


def _details(story, styles, r):
    """Label each sampled detail independently. Never duplicate a missing ID."""
    views = sorted((r.reading.focus or r.reading.local_frames).items())
    for j in range(0, len(views), 12):
        block = views[j:j+12]
        rows = []
        for i in range(0, len(block), 4):
            cells = []
            for n, path in block[i:i+4]:
                t = (r.start + timedelta(seconds=n)).strftime("%H:%M:%S")
                cells.append([Image(str(path), width=3.8*cm, height=3*cm, kind="proportional"),
                              Paragraph(t + (" *" if n in r.reading.cited else " +" if n in r.reading.sent else ""), styles["Small"])])
            rows.append(cells + [""]*(4-len(cells)))
        grid = Table(rows, colWidths=[4*cm]*4, style=TableStyle([
            ("VALIGN", (0,0), (-1,-1), "TOP"),
            ("LEFTPADDING", (0,0), (-1,-1), 2),
            ("RIGHTPADDING", (0,0), (-1,-1), 2),
            ("BACKGROUND", (0,0), (-1,-1), colors.HexColor("#F3F7FA")),
        ]))
        title = (f"Detalhes de {r.start:%H:%M:%S} a {r.end:%H:%M:%S} | "
                 "Horários estimados. * citado. + instante com resposta associada.")
        story.append(KeepTogether([Paragraph(title, styles["Small"]), grid]))


def add_pages(story, styles, camera, results, summary, status_label, event_block):
    story.extend([PageBreak(), Paragraph("Reanálise do DVR | " + escape(camera), styles["Section"]),
                  Paragraph(escape(summary), styles["BodyReport"]),
                  timeline(results), Paragraph(escape(diagnostics(results)),styles["BodyReport"]),
                  *[Paragraph(escape(line),styles["BodyReport"]) for line in episodes(results)],
                  Paragraph("Comparação posterior. Os totais originais permanecem intactos. "
                            "A coluna de origem distingue a reprodução do fluxo automático da busca "
                            "complementar, que inclui os trechos sem evento salvo ou barrados pelo filtro. "
                            "Recuperação tenta alinhar a leitura aos arquivos do DVR ou preencher lacunas. "
                            "Quadros mostra capturados / com resposta / com classificação válida. "
                            "Os totais contam cada segundo amostrado uma vez, sem preencher lacunas. "
                            "Os horários são estimados. Citações próximas são agrupadas para revisão, sem atribuir "
                            "identidade ou origem. Reuso indica uma classificação anterior das mesmas imagens.",
                            styles["BodyReport"])])
    table = [["Início", "Fim", "Origem", "Antes", "Agora", "Quadros"]]
    for r in results:
        reading = r.reading
        after = "Sem avaliação"
        if reading:
            after = reading.transport or status_label(reading.final.status).capitalize()
            if reading.reused:
                after += " (reuso)"
            if not reading.evaluated:
                after = "Resposta inválida" if reading.sent else "Apenas local"
        table.append([r.start.strftime("%H:%M:%S"), r.end.strftime("%H:%M:%S"), r.route,
                      status_label(r.old).capitalize() if r.old else "-", after,
                      (f"{len(reading.seconds)} / {0 if reading.reused else len(reading.sent)} / "
                       f"{len(reading.sent) if reading.evaluated else 0}") if reading else "-"])
    table = [[Paragraph(escape(value), styles["Small"]) for value in row] for row in table]
    story.append(Table(table, colWidths=[n*cm for n in (1.8,1.8,3.45,3.1,4.0,1.85)],
                       repeatRows=1, style=TableStyle([
                           ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white, colors.HexColor("#F3F7FA")]),
                           ("BACKGROUND",(0,0),(-1,0),colors.HexColor("#E1EAF2")),
                           ("VALIGN",(0,0),(-1,-1),"MIDDLE"),
                           ("LEFTPADDING",(0,0),(-1,-1),3), ("RIGHTPADDING",(0,0),(-1,-1),3),
                       ])))
    models = sorted({str(r.reading.model) for r in results if r.reading and r.reading.model})
    if models:
        story.append(Paragraph("Modelo(s): " + escape(", ".join(models)), styles["Small"]))
    for r in results:
        if r.failure:
            story.append(Paragraph(f"{r.start:%H:%M:%S} a {r.end:%H:%M:%S} - {escape(r.failure)}",
                                   styles["Small"]))
    # Always include the original intervals, even when the verdict is still normal.
    for r in results:
        if not r.reading:
            continue
        if (not r.old and r.reading.final.status == "normal"
                and r.reading.final.category == "background_motion"):
            continue
        reading = r.reading
        def clock(n):
            return (r.start + timedelta(seconds=n)).strftime("%H:%M:%S")
        moments = ", ".join(clock(n) for n in reading.shown)
        cited = ", ".join(clock(n) for n in reading.cited) or "nenhum"
        zoom = ", ".join(clock(n) for n in reading.zoom)
        extra = f" Detalhes ampliados em {zoom}." if zoom else ""
        if reading.reused:
            extra += " Classificação reutilizada sem nova chamada."
        row = reading.final.model_dump()
        row.update(started_at=r.start.isoformat(), camera_name=r.route, final_status=reading.final.status,
                   display_time=f"{r.start:%H:%M:%S} a {r.end:%H:%M:%S}",
                   rule_reference=f"Quadros: {moments}. Citados pela IA: {cited}. "
                                  "Se houver menos de quatro, o mosaico repete o último." + extra,
                   description=row["description"][:350])
        if not row["confidence"]:
            row["confidence"] = None
        story.append(event_block(row, reading.sheet, styles))
        if reading.local_frames or (reading.focus and (r.old or reading.final.category != "background_motion" or reading.transport)):
            _details(story, styles, r)
