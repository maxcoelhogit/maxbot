"""Manual comparison in the regular daily report. No replacement of event history."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import escape

from reportlab.lib import colors
from reportlab.lib.units import cm
from reportlab.platypus import PageBreak, Paragraph, Table, TableStyle

import sequence


@dataclass
class Result:
    start: datetime
    end: datetime
    old: str | None
    reading: sequence.Reading | None = None
    failure: str = ""

    @property
    def route(self):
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


def run(request, rows, cameras, root):
    dvr, channel, start, end = request
    host = cameras[dvr]["host"]
    cam = cameras[dvr]["channels"][str(channel)]
    results = list(plan(request, rows))
    if len(results) > 32:
        raise ValueError("Muitos fragmentos. Reduza a janela de revisão.")
    covered, failures = set(), 0
    # Prioritize the original motion intervals. Never pass old labels to the model.
    for i, r in enumerate(sorted(results, key=lambda x: x.old is None), 1):
        tag = r.start.strftime("%H:%M:%S")
        print(f"[{i}/{len(results)}] {tag} - consultando DVR...", flush=True)
        if failures >= 3:
            r.failure = "Interrompido após falhas consecutivas"
            continue
        try:
            r.reading = sequence.review(cam, host, dvr, channel, r.start, r.end,
                                        root / f"recheck-{i}", audit=True)
            offset = int((r.start-start).total_seconds())
            covered.update(offset+n for n in r.reading.seconds)
            failures = 0
            print(f"  {r.route} | {r.reading.final.status} | {r.reading.final.category}", flush=True)
        except Exception as exc:
            failures += 1
            r.failure = "Sem avaliação: " + type(exc).__name__
            print(f"  {r.failure}", flush=True)

    hits = [r for r in results if r.reading and r.reading.final.category == sequence.REMOVAL]
    total = int((end-start).total_seconds())
    if any(r.route == "Evento original" for r in hits):
        note = "A nova análise sinalizou possível saída com objeto em evento registrado. Confira a porta e a trajetória."
    elif hits:
        note = "Indício somente na busca complementar. O fluxo automático ainda poderia perder a ação."
    elif len(covered) < total or any(r.failure or r.reading.final.status == "uncertain" for r in results):
        note = "Inconclusivo. Há falhas, lacunas ou ambiguidade. Nenhuma saída com objeto foi confirmada pela análise."
    else:
        note = "A nova análise não sinalizou saída com objeto nas imagens examinadas. Isso não exclui a ocorrência."
    summary = f"{len(covered)}/{total} segundos com imagem analisada. {note}"
    print(summary, flush=True)
    return summary, results


def add_pages(story, styles, camera, results, summary, status_label, event_block):
    story.extend([PageBreak(), Paragraph("Reanálise do DVR | " + escape(camera), styles["Section"]),
                  Paragraph(escape(summary), styles["BodyReport"]),
                  Paragraph("Comparação posterior. Os totais originais permanecem intactos. "
                            "A coluna de origem distingue a reprodução do fluxo automático da busca "
                            "complementar, que inclui os trechos sem evento salvo ou barrados pelo filtro. "
                            "Os horários são estimados. Confira o relógio gravado e a sequência original.",
                            styles["BodyReport"])])
    table = [["Início", "Fim", "Origem", "Antes", "Agora", "Quadros"]]
    for r in results:
        reading = r.reading
        after = "Sem avaliação"
        if reading:
            after = ("Possível saída" if reading.final.category == sequence.REMOVAL
                     else status_label(reading.final.status).capitalize())
        table.append([r.start.strftime("%H:%M:%S"), r.end.strftime("%H:%M:%S"), r.route,
                      status_label(r.old).capitalize() if r.old else "-", after,
                      str(len(reading.seconds)) if reading else "-"])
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
            story.append(Paragraph(f"{r.start:%H:%M:%S} - {escape(r.failure)}", styles["Small"]))
    # Always include the original intervals, even when the verdict is still normal.
    for r in results:
        if not r.reading or (not r.old and r.reading.final.status == "normal"):
            continue
        reading = r.reading
        def clock(n):
            return (r.start + timedelta(seconds=n)).strftime("%H:%M:%S")
        moments = ", ".join(clock(n) for n in reading.shown)
        cited = ", ".join(clock(n) for n in reading.cited) or "nenhum"
        row = reading.final.model_dump()
        row.update(started_at=r.start.isoformat(), camera_name=r.route, final_status=reading.final.status,
                   display_time=f"{r.start:%H:%M:%S} a {r.end:%H:%M:%S}",
                   rule_reference=f"Quadros: {moments}. Citados pela IA: {cited}. "
                                  "Se houver menos de quatro, o mosaico repete o último.",
                   description=row["description"][:350])
        if not row["confidence"]:
            row["confidence"] = None
        story.append(event_block(row, reading.sheet, styles))
