"""Offline regression tests. No DVR, API, portal or live database."""
import os
import shutil
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))


def answer(**overrides):
    data = dict(status="normal", category="background_motion", confidence=.96,
                description="Cena vazia.", reasons=[], rule_reference="Nenhuma",
                needs_human_review=False, door_id=-1, door="none", object_kind="unknown", movement="none", object_motion="none", frame_ids=[])
    return sequence.SequenceAnalysis(**{**data, **overrides})


def positive():
    return answer(category=sequence.REMOVAL, movement="exit_with_object",
                  door="open_or_access", door_id=1, frame_ids=[1, 2], object_motion="moves_with_person", status="critical", description="Trajetória de teste.")


def respond(response, result):
    response.status = "completed"
    response.output = []
    response.output_text = result.model_dump_json(exclude={"rule_reference","reasons"}) if result else ""


def fixture(host, channel, start, end, dest, rotate, *, audit=False, catalog=(), anchor=None):
    dest.mkdir(exist_ok=True, parents=True)
    out = {}
    for i in range(int((end-start).total_seconds())):
        f = dest / f"{i}.jpg"
        im = Image.new("RGB", (160, 90), (25, 60, i*10))
        # Positive fixtures cite seconds 1 and 2. Give them actual local motion.
        if i in (1, 2):
            im.paste((220, 160, 100), (i*8, 8, i*8+10, 29))
        im.save(f)
        out[i] = f
    return out


def gate_scene(folder, *, bars=False, side=False, inward=False):
    """Synthetic 100/3. Person boxes are the prefilter's normalized detections."""
    frames,people = {},[]
    folder.mkdir(parents=True,exist_ok=True)
    for n in range(12):
        im = Image.new("RGB",(640,360),"lightgrey")
        im.paste("grey",(0,95,640,120))
        x = 235 if side else 410
        y = 156+9*n if inward else 255-9*n
        im.paste("navy",(x-18,y-104,x+18,y))
        if bars:
            for column in range(328,570,10):
                im.paste("black",(column,64,column+4,188))
        path = folder/f"{n}.jpg"
        im.save(path)
        frames[n] = path
        people.append((path,(((x-18)/640,(y-104)/360,(x+18)/640,y/360),)))
    return frames,sequence.PrefilterDecision(True,labels=("person",),people=tuple(people))


class ReplayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global sequence, daily_review, monitor, report, common
        cls.tmp = TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        base = Path(cls.tmp.name)
        shutil.copytree(ROOT/"config", base/"config")
        env = patch.dict(os.environ, MONCOES_BASE=str(base), DVR_PASS="test",
                         MONCOES_SEQUENCE="1", OPENAI_API_KEY="test",
                         PORTAL_BASE_URL="", PORTAL_INGEST_TOKEN="")
        env.start()
        cls.addClassCleanup(env.stop)
        import common, sequence, daily_review, monitor, report
        assert common.BASE == base

    def setUp(self):
        self.start = datetime.now().astimezone().replace(hour=6,minute=0,second=0,microsecond=0)-timedelta(days=2)
        self.end = self.start + timedelta(minutes=5)
        self.cam = monitor.CAMERAS["101"]["channels"]["1"]
        self.request = ("101",1,self.start,self.end)
        self.gate = sequence.PrefilterDecision(True, labels=("person",))
        self.args = ["101/1", self.start.date().isoformat(), "06:00", "06:05"]
        self.root = Path(self.tmp.name)/self._testMethodName
        self.root.mkdir()
        import door_watch
        door_watch._cues.clear()
        self.lookup = patch.object(daily_review,"indexed_ranges",return_value=[])
        self.lookup.start()
        self.addCleanup(self.lookup.stop)
        with common.db() as conn:
            conn.execute("DELETE FROM events")
            conn.execute("DELETE FROM ai_usage")
            conn.execute("DROP TABLE IF EXISTS replay_cache")
            import allowance
            allowance._setup(conn)
            conn.execute("DELETE FROM vision_limits")
            conn.execute("DELETE FROM vision_reservations")
            for model in {"gpt-6-luna","gpt-5.6-terra",os.getenv("MONCOES_AI_TRIAGE_MODEL"),os.getenv("MONCOES_AI_REVIEW_MODEL")} - {None}:
                conn.execute("INSERT INTO vision_limits VALUES(?,?,?,?,?)",(model,1000000,1000000,1000000,"test"))

    def test_split_and_no_lost_tail(self):
        for n in range(1,301):
            end = self.start+timedelta(seconds=n)
            windows = list(sequence.spans(self.start,end))
            self.assertEqual(windows[-1][1],end)
            self.assertTrue(all(0<(b-a).total_seconds()<=sequence.MAX_SPAN for a,b in windows))
            self.assertTrue(all(windows[j][0] <= windows[j-1][1] for j in range(1,len(windows))))

    def test_no_false_confirmation(self):
        frames = fixture("",1,self.start,self.start+timedelta(seconds=6),self.root,0)
        for a in [answer(),positive().model_copy(update={"frame_ids":[0]}),
                  positive().model_copy(update={"frame_ids":[1, 34]}),
                  positive().model_copy(update={"movement":"carrying"})]:
            result,_=sequence.check(a,frames,self.gate,6)
            self.assertEqual(result.status,"uncertain")
            self.assertNotEqual(result.category,sequence.REMOVAL)
        result,ids=sequence.check(positive(),frames,self.gate,6)
        self.assertTrue(result.needs_human_review)
        self.assertEqual(ids,[1,2])
        frames[1]=frames[2]
        self.assertEqual(sequence.check(positive(),frames,self.gate,6)[0].status,"uncertain")

    def test_guardrails(self):
        self.assertEqual(daily_review.parse_request(self.args,monitor.CAMERAS,self.end),self.request)
        for args in (self.args[:-1]+["06:06"],["100/1"]+self.args[1:],self.args[:-1]+["05:59"]):
            with self.assertRaises(ValueError):
                daily_review.parse_request(args,monitor.CAMERAS,self.end)
        self.assertFalse(sequence.enabled(monitor.CAMERAS["100"]["channels"]["1"]))

    def test_poll_uses_late_frames_and_saves_evidence(self):
        end=self.start+timedelta(seconds=12)
        with patch.object(sequence,"capture",fixture), patch.object(sequence,"inspect_frames",
              side_effect=[sequence.PrefilterDecision(False)]*2+[self.gate]), \
              patch.object(sequence,"classify",return_value=positive()) as classify, \
              patch.object(monitor,"publish_portal_event") as post,patch.object(monitor,"notify_if_critical"):
            self.assertTrue(monitor.process_event("101",1,self.start,end,"poll"))
            self.assertEqual(len(classify.call_args.args[1]),12)
            self.assertEqual(post.call_args.args[0]["status"],"critical")
            with common.db() as conn:
                row=conn.execute("SELECT * FROM events").fetchone()
                self.assertTrue(Path(row["evidence_path"]).is_file())
            self.assertTrue(monitor.process_event("101",1,self.start,end,"poll"))
            self.assertEqual(post.call_count,1)

    def test_supplemental_is_not_live_detection(self):
        event=dict(dvr="101",channel=1,started_at=self.start.isoformat(),
                   ended_at=(self.start+timedelta(seconds=10)).isoformat(),final_status="normal")
        with patch.object(sequence,"capture",fixture), patch.object(sequence,"inspect_frames",
            return_value=sequence.PrefilterDecision(False)), patch.object(sequence,"classify",return_value=positive()):
            summary,parts=daily_review.run(self.request,[event],monitor.CAMERAS,self.root)
            self.assertIn("somente na busca complementar",summary)
            self.assertEqual(parts[0].route,"Filtro barraria")
            self.assertEqual(parts[1].route,"Fora dos eventos")
            self.assertIn("300/300",summary)

    def test_lost_stream_not_normal(self):
        with patch.object(sequence,"capture",side_effect=RuntimeError):
            summary,_=daily_review.run(self.request,[],monitor.CAMERAS,self.root)
            self.assertIn("0/300",summary)
            self.assertIn("Inconclusivo",summary)

    def test_report_checks_originals_and_does_not_rewrite_events(self):
        a=self.start+timedelta(seconds=40)
        b=a+timedelta(seconds=27)
        monitor.save_record("fixture","101",1,self.cam,a,b,"poll",answer(),answer(),None)
        def snapshot():
            with common.db() as conn:
                return [tuple(row) for row in conn.execute("SELECT * FROM events")]
        old=snapshot()
        client=Mock()
        response=client.responses.create.return_value
        response.service_tier = None
        response.model="test"
        respond(response,positive())
        with patch.object(report,"_event_image",return_value=None),patch.object(sequence,"capture",fixture),patch.object(sequence,"inspect_frames",return_value=self.gate), \
             patch.object(sequence,"OpenAI",return_value=client),patch.object(report.requests,"post") as post, \
             patch.object(monitor,"save_record") as save,patch.object(monitor,"notify_if_critical") as notify:
            out=report.build("daily",self.args)
            self.assertTrue(out.read_bytes().startswith(b"%PDF"))
            self.assertIn("reanalise",out.name)
            self.assertEqual(old,snapshot())
            post.assert_not_called()
            save.assert_not_called()
            notify.assert_not_called()
            req=client.responses.create.call_args.kwargs
            self.assertIs(req["store"],False)
            self.assertTrue(any(e.get("detail")=="high" for e in req["input"][1]["content"]))
            self.assertFalse(list(common.TMP_DIR.iterdir()))
            self.assertTrue(report.build("weekly").exists())
            self.assertTrue(report.build("daily").exists())

    def test_gaps_do_not_block_later_windows_and_retry_halves(self):
        attempts = []
        def with_gaps(host, channel, start, end, dest, rotate, **kwargs):
            attempts.append((start, end))
            if len(attempts) <= 3:
                raise sequence.PlaybackError("DVR / RTSP 404")
            return fixture(host, channel, start, end, dest, rotate)
        request = (*self.request[:3], self.start+timedelta(seconds=80))
        with patch.object(sequence, "capture", with_gaps), patch.object(
                sequence, "inspect_frames", return_value=self.gate), patch.object(
                sequence, "classify", return_value=answer(movement="passage", category="normal_activity")):
            summary, parts = daily_review.run(request, [], monitor.CAMERAS, self.root)
        self.assertEqual(len(attempts), 10)
        self.assertEqual(attempts[3][0], self.start+timedelta(seconds=57))
        self.assertEqual(len([r for r in parts if r.retry]), 6)
        self.assertTrue(all(b-a == timedelta(seconds=10) for a,b in attempts[4:]))
        self.assertIn("80/80", summary)
        self.assertTrue(all(not r.skipped for r in parts))

    def test_retry_is_complementary_even_for_recorded_period(self):
        end = self.start+timedelta(seconds=10)
        event = dict(dvr="101", channel=1, started_at=self.start.isoformat(),
                     ended_at=end.isoformat(), final_status="normal")
        def short_only(host, channel, start, end, dest, rotate, **kwargs):
            if end-start > timedelta(seconds=5):
                raise sequence.PlaybackError("DVR / RTSP 404")
            return fixture(host, channel, start, end, dest, rotate)
        with patch.object(sequence, "capture", short_only), patch.object(
                sequence, "inspect_frames", return_value=self.gate), patch.object(
                sequence, "classify", return_value=positive()):
            summary, parts = daily_review.run((*self.request[:3], end), [event], monitor.CAMERAS, self.root)
        self.assertIn("somente na busca complementar", summary)
        self.assertIn("10/10", summary)
        self.assertEqual([r.route for r in parts], ["Falha","Recuperação","Recuperação"])

    def test_partial_reads_retry_only_missing_intervals(self):
        end = self.start+timedelta(seconds=10)
        r = daily_review.Result(self.start, end, None, reading=Mock(seconds=[1,2,6,7,8,9]))
        parts = list(daily_review.recovery_windows(r))
        self.assertEqual(sorted((int((p.start-self.start).total_seconds()),
                                 int((p.end-self.start).total_seconds())) for p in parts),
                         [(0,1), (3,6)])

    def test_dvr_error_does_not_disclose_url_or_keep_retrying_auth(self):
        result = Mock(returncode=1, stderr=b"rtsp://admin:SECRET@example/ DESCRIBE failed: 401 Unauthorized")
        with patch.object(sequence.subprocess, "run", return_value=result) as decode:
            summary, parts = daily_review.run(self.request, [], monitor.CAMERAS, self.root)
        self.assertEqual(decode.call_count, 1)
        self.assertIn("RTSP 401", summary)
        self.assertNotIn("SECRET", summary + str(parts))
        self.assertEqual(parts[1].route, "Não consultado")
        self.assertIn("0/300", summary)

    def test_api_failure_is_distinct_and_redacted(self):
        client = Mock()
        error = RuntimeError("SECRET")
        error.status_code = 429
        client.responses.create.side_effect = error
        with patch.object(sequence, "capture", fixture), patch.object(
                sequence, "inspect_frames", return_value=self.gate), patch.object(
                sequence, "OpenAI", return_value=client):
            summary, parts = daily_review.run(self.request, [], monitor.CAMERAS, self.root)
        self.assertEqual(client.responses.create.call_count, 1)
        self.assertIn("IA / HTTP 429", summary)
        self.assertNotIn("SECRET", summary + str(parts))
        self.assertNotIn("RTSP", summary)

    def test_detail_is_not_another_instant_and_carrying_is_not_exit(self):
        end = self.start+timedelta(seconds=5)
        client = Mock()
        response = client.responses.create.return_value
        response.service_tier = None
        response.model = "test"
        respond(response, answer(category="normal_activity", movement="carrying",
            object_motion="moves_with_person", frame_ids=[1,2]))
        with patch.object(sequence, "capture", fixture), patch.object(
                sequence, "inspect_frames", return_value=self.gate), patch.object(
                sequence, "OpenAI", return_value=client):
            reading = sequence.review(self.cam, "test", "101", 1, self.start, end, self.root, audit=True)
        self.assertEqual(reading.final.status, "uncertain")
        self.assertIn("origem incerta", reading.transport)
        self.assertEqual(len(reading.seconds), 5)
        self.assertEqual(len(reading.focus), 5)
        self.assertEqual(sequence.focus_views(self.cam, "101", 2, reading.focus, self.root), {})
        req = client.responses.create.call_args.kwargs["input"][1]["content"]
        self.assertEqual(len([e for e in req if e["type"] == "input_image"]), 2)
        self.assertEqual([e["text"] for e in req if e["type"] == "input_text"][1:],
                         ["Detalhe cronológico da porta","Contexto geral"])
        for change in [dict(object_motion="ambiguous"),dict(frame_ids=[2,2]),dict(object_motion="none")]:
            result, _ = sequence.check(positive().model_copy(update=change),reading.focus,self.gate,5)
            self.assertEqual(result.status, "uncertain")
            self.assertNotEqual(result.category, sequence.REMOVAL)
        result,_ = sequence.check(answer(category="normal_activity", movement="passage",
            object_motion="ambiguous", frame_ids=[2]), reading.focus, self.gate, 5)
        self.assertEqual(result.status, "uncertain")

    def test_focus_can_rescue_a_missed_person_on_live_poll(self):
        end = self.start+timedelta(seconds=4)
        with patch.object(sequence, "capture", fixture), patch.object(
                sequence, "inspect_frames", side_effect=[sequence.PrefilterDecision(False), self.gate]
                ) as inspect, patch.object(sequence, "classify", return_value=answer(
                    movement="passage", category="normal_activity", frame_ids=[1, 2])) as classify:
            reading = sequence.review(self.cam, "test", "101", 1, self.start, end, self.root)
        self.assertTrue(reading.decision.should_analyze)
        self.assertEqual(inspect.call_count, 2)
        self.assertEqual(list(reading.focus.values()), inspect.call_args.args[0])
        classify.assert_called_once()
        self.assertEqual(reading.final.status, "normal")

    def crossing(self,**changes):
        import crossings
        values = dict(status="potential_occurrence",category=crossings.PED,confidence=.94,
                      description="Travessia de teste",rule_reference="",reasons=[],
                      needs_human_review=True,opening="vehicle",direction="out",before=0,
                      after=3,foot_crossing=True,vehicle_open_visible=True)
        return crossings.Crossing(**{**values,**changes})

    def test_side_passage_is_regular_and_unknown_never_notifies(self):
        import crossings
        frames = fixture("",3,self.start,self.start+timedelta(seconds=5),self.root,0)
        side = crossings.check(self.crossing(opening="side"),frames)
        self.assertEqual((side.category,side.status),("normal_activity","normal"))
        for diff in [dict(opening="unknown"),dict(before=3),dict(after=12),
                     dict(direction="unknown"),dict(foot_crossing=False),dict(vehicle_open_visible=False)]:
            bad = crossings.check(self.crossing(**diff),frames)
            self.assertEqual(bad.status,"uncertain")
            self.assertNotEqual(bad.category,crossings.PED)
        risk = crossings.check(self.crossing(opening="side",status="critical",category="forced_access_attempt"),frames)
        self.assertEqual(risk.category,"forced_access_attempt")
        self.assertIn("Entrada a pé",crossings.check(self.crossing(direction="in"),frames).description)
        self.assertIn("Saída a pé",crossings.check(self.crossing(),frames).description)
        frames[3]=frames[0]
        self.assertEqual(crossings.check(self.crossing(),frames).status,"uncertain")

    def test_new_gate_notification_is_admin_only_and_idempotent(self):
        import crossings
        when = common.now_local().replace(microsecond=0)
        common.set_state("gate_admin_from",str(when.timestamp()-15))
        with common.db() as con:
            crossings.queue(con)
            con.execute("DELETE FROM gate_queue")
            con.execute("DROP TABLE IF EXISTS gate_notices")
        images,self.gate=gate_scene(self.root)
        client=Mock()
        response=client.responses.create.return_value
        response.service_tier=None
        respond(response,self.crossing(after=11))
        with patch.object(monitor,"MODE","observe"),patch.object(monitor,"capture_live_frames",
             return_value=list(images.values())) as capture,patch.object(monitor,"inspect_frames",
             side_effect=[sequence.PrefilterDecision(False)]*2+[self.gate]),patch.object(
             crossings,"OpenAI",return_value=client),patch.object(monitor,"publish_portal_event",
             return_value=True) as post,patch.object(monitor,"notify_if_critical") as webhook:
            self.assertTrue(monitor.process_event("100",3,when))
            self.assertEqual(capture.call_args.kwargs["count"],12)
            self.assertEqual(client.responses.create.call_count,1)
            payload = post.call_args.args[0]
            self.assertTrue(payload["notify_external"])
            self.assertEqual(payload["status"],"potential_occurrence")
            self.assertEqual(payload["category"],crossings.PED)
            webhook.assert_not_called()
            self.assertTrue(monitor.process_event("100",3,when))
            self.assertEqual(post.call_count,1)
            self.assertFalse(crossings.admin_push(self.crossing(),when,"second-camera"))
            self.assertFalse(crossings.admin_push(self.crossing(),self.start,"old"))
            self.assertFalse(crossings.admin_push(self.crossing(opening="side"),when,"side"))
        common.set_state("gate_admin_from","off")
        self.assertFalse(crossings.admin_push(self.crossing(direction="in"),when,"disabled"))

    def test_retry_portal_and_deduplication(self):
        import crossings
        with common.db() as con:
            crossings.queue(con)
            con.execute("DELETE FROM gate_queue")
        payload=dict(event_key="gate-test",category=crossings.PED,notify_external=True)
        crossings.enqueue(payload)
        crossings.enqueue(payload)
        send=Mock(side_effect=[False,True])
        crossings.flush(send)
        crossings.flush(send)
        self.assertEqual(send.call_count,1)
        with common.db() as con:
            con.execute("UPDATE gate_queue SET due=0")
        crossings.flush(send)
        crossings.flush(send)
        self.assertEqual(send.call_count,2)
        self.assertEqual(send.call_args.args[0],payload)

    def test_supplemental_cost_admission_is_atomic_and_model_specific(self):
        import allowance
        model="test-budget"
        with common.db() as con:
            con.execute("INSERT INTO ai_usage(created_at,model,stage,input_tokens,cached_input_tokens,output_tokens) "
                        "VALUES(?,?,?,?,?,?)",(self.start.isoformat(),model,"triage",25000,5000,4000))
            con.execute("INSERT INTO ai_usage(created_at,model,stage,input_tokens,output_tokens) "
                        "VALUES(?,?,?,?,?)",(self.start.isoformat(),model,"daily_recheck",1000000,60000))
        with allowance.reserve(model,15000,1800,supplemental=True):
            with self.assertRaises(allowance.Limit):
                with allowance.reserve(model,6000,600,supplemental=True):
                    self.fail()
        with allowance.reserve(model,18000,3000,supplemental=True):
            pass
        with self.assertRaises(allowance.Limit):
            with allowance.reserve("absent",500,100,supplemental=True):
                self.fail()
        common.record_ai_usage(stage="gate_recheck",model=model,service_tier=None,input_tokens=19500,
                               cached_input_tokens=500,output_tokens=3000)
        with self.assertRaises(allowance.Limit):
            with allowance.reserve(model,1500,100,supplemental=True):
                self.fail()

    def test_replay_limits_preserve_evidence_without_claiming_analysis(self):
        import allowance
        req=(*self.request[:3],self.start+timedelta(seconds=8))
        with patch.object(sequence,"capture",fixture),patch.object(sequence,"inspect_frames",return_value=self.gate),\
                patch.object(sequence,"classify",side_effect=allowance.Limit("Limite preventivo de tokens")):
            summary,results=daily_review.run(req,[],monitor.CAMERAS,self.root)
            self.assertIn("0/8",summary)
            self.assertIn("8 s com imagens apenas",summary)
            self.assertTrue(results[0].reading.sheet.is_file())
            self.assertFalse(results[0].reading.evaluated)

    def test_open_door_tracks_only_same_camera_within_three_minutes(self):
        import door_watch
        with common.db() as con:
            door_watch.setup(con)
            con.execute("DELETE FROM door_windows")
        until=self.start+timedelta(seconds=20)
        door_watch.remember("101",1,self.start,until,Mock(door=True,door_id=4,evaluated=True))
        self.assertIsNone(door_watch.recent("101",2,until))
        self.assertIsNone(door_watch.recent("101",1,self.end))
        opened=door_watch.recent("101",1,until)
        self.assertEqual(opened,self.start+timedelta(seconds=4))
        process=Mock()
        door_watch.follow("101",1,self.end,process,lambda *_:[])
        count=process.call_count
        self.assertGreater(count,1)
        self.assertEqual(process.call_args.args[3],opened+timedelta(minutes=3))
        door_watch.follow("101",1,self.end,process,lambda *_:[])
        self.assertEqual(process.call_count,count)
        with patch.object(sequence,"capture",fixture),patch.object(sequence,"inspect_frames",return_value=self.gate),\
                patch.object(sequence,"classify",return_value=answer(movement="carrying",frame_ids=[1,2],
                object_motion="moves_with_person",object_kind="bench_or_stool")):
            read=sequence.review(self.cam,"test","101",1,self.start,until,self.root,audit=True)
        self.assertFalse(door_watch.correlate(read,opened,self.end))
        self.assertTrue(door_watch.correlate(read,opened,until))
        self.assertIn("banco ou banqueta",read.final.description)
        self.assertIn("Origem não demonstrada",read.final.description)
        self.assertNotEqual(read.final.category,sequence.REMOVAL)

    def test_index_and_timeout_recovery(self):
        import subprocess
        end=self.start+timedelta(seconds=20)
        a=self.start+timedelta(seconds=8)
        r=daily_review.Result(self.start,end,None)
        smaller=list(daily_review.indexed_retry(r,[(a,end)]))
        self.assertEqual([(x.start,x.end) for x in smaller],[(a,end)])
        err=subprocess.TimeoutExpired("ffmpeg",25,stderr=b"showinfo n: 0 pts: 0 pts_time:0.0\n")
        with patch.object(sequence.subprocess,"run",side_effect=err):
            with self.assertRaises(sequence.PlaybackError) as failure:
                sequence._decode(b"mock",self.root,8,0)
            self.assertTrue(failure.exception.splittable)
            Image.new("RGB",(100,50)).save(self.root/"f0001.jpg")
            self.assertEqual(list(sequence._decode(b"mock",self.root,8,0)),[0])

    def test_report_includes_all_gate_candidates_no_retroactive_notifications(self):
        import crossings
        with patch.object(report,"_event_image",return_value=None),patch.object(
                sequence,"capture",fixture),patch.object(sequence,"inspect_frames",return_value=self.gate),\
                patch.object(sequence,"classify",return_value=answer()),patch.object(
                crossings,"classify",return_value=self.crossing()),patch.object(
                monitor,"publish_portal_event") as post,patch.object(crossings,"enqueue") as enqueue:
            sheet = self.root/"saved.jpg"
            Image.new("RGB",(400,200)).save(sheet)
            for j in range(9):
                monitor.save_record(str(j),"100",3,monitor.CAMERAS["100"]["channels"]["3"],
                    self.start+timedelta(seconds=j*24),None,"poll",self.crossing(),self.crossing(),str(sheet))
            with common.db() as con:
                rows=con.execute("SELECT * FROM events").fetchall()
            self.assertEqual(len(crossings.candidates(rows,monitor.CAMERAS)),9)
            self.assertEqual(len(crossings.recheck(rows,monitor.CAMERAS,self.root)),6)
            pdf=report.build("daily",self.args)
            self.assertTrue(pdf.read_bytes().startswith(b"%PDF"))
            post.assert_not_called()
            enqueue.assert_not_called()

    def test_no_combined_exit_over_a_split_recording(self):
        frames=fixture("",1,self.start,self.start+timedelta(seconds=6),self.root,0)
        err=sequence.PlaybackError("DVR / RTSP 404")
        def decode(feed, dest, count, rotate):
            if count==6:
                raise err
            return fixture("",1,self.start,self.start+timedelta(seconds=count),dest,0)
        with patch.object(sequence,"_decode",side_effect=decode):
            frames=sequence.capture("test",1,self.start,self.start+timedelta(seconds=6),self.root,0)
        self.assertEqual(sorted(frames),list(range(6)))
        hit=positive().model_copy(update=dict(frame_ids=[2,3],door_id=2))
        self.assertEqual(sequence.check(hit,frames,self.gate,6)[0].status,"uncertain")

    def test_portal_switch_does_not_enable_general_production(self):
        import crossings
        with patch.dict(os.environ,MONCOES_MODE="observe",PORTAL_BASE_URL="https://portal.invalid",
                        PORTAL_INGEST_TOKEN="test"):
            with patch.object(monitor.requests,"post") as post:
                crossings.admin_config("on")
                self.assertEqual(os.environ["MONCOES_MODE"],"observe")
                self.assertFalse(crossings.admin_push(self.crossing(),self.start,"old-replay"))
                self.assertTrue(float(common.get_state("gate_admin_from"))>0)
                crossings.admin_config("off")
                self.assertEqual(common.get_state("gate_admin_from"),"off")
                post.assert_not_called()

    def test_gate_recheck_uses_dvr_for_normal_candidate_without_evidence(self):
        import crossings
        rows=[dict(event_key="gate",dvr="100",channel=3,started_at=self.start.isoformat(),
                   ended_at=None,description="Pessoa sai pelo portão.",category="normal_activity",
                   evidence_path=None,error=None)]
        with patch.object(sequence,"capture",fixture),patch.object(crossings,"classify",
             return_value=self.crossing()),patch.object(crossings,"enqueue") as push:
            results=crossings.recheck(rows,monitor.CAMERAS,self.root)
        self.assertIn("DVR",results["gate"])
        push.assert_not_called()

    def test_preflight_real_usage_rollover_and_duplicate(self):
        import allowance
        model = "gpt-6-luna"
        with patch.dict(os.environ, MONCOES_AI_TRIAGE_MODEL=model, MONCOES_AI_REVIEW_MODEL=model):
            with common.db() as con:
                con.execute("""UPDATE vision_limits SET allowance_in=2405465,
                    allowance_full=1129842,allowance_out=300526 WHERE model=?""",(model,))
            common.record_ai_usage(stage="triage",model=model,service_tier=None,
                input_tokens=4544307,cached_input_tokens=994214,output_tokens=253777)
            common.record_ai_usage(stage="daily_recheck",model=model,service_tier=None,
                input_tokens=142663,cached_input_tokens=7306,output_tokens=7920)
            output=self.root/"report.pdf"
            with patch.object(report,"build",return_value=output) as build:
                self.assertIn("entrada sem cache",allowance.preflight()[0])
                self.assertTrue(any("sem bloqueio pelo limite diário" in s for s in allowance.snapshot()))
                self.assertTrue(any("reanálise sem margem" in s for s in allowance.snapshot()))
                self.assertEqual(report.recheck_once(self.args),75)
                build.assert_not_called()
                tomorrow=common.now_local()+timedelta(days=1)
                with patch.object(allowance,"now_local",return_value=tomorrow):
                    self.assertFalse(allowance.preflight())
                    self.assertEqual(report.recheck_once(self.args),0)
                    output.touch()
                    self.assertEqual(report.recheck_once(self.args),0)
                    build.assert_called_once_with("daily",self.args)

    def test_audit_competes_with_itself_and_stays_inside_total(self):
        import allowance
        model="gpt-6-luna"
        # Frozen test limit 1M each. The audit may use up to 100k from it.
        with allowance.reserve(model,95000,1000,audit=True):
            with self.assertRaises(allowance.Limit):
                with allowance.reserve(model,*allowance.GATE,audit=True):
                    self.fail()
            with allowance.reserve(model,*allowance.GATE):
                pass
        common.record_ai_usage(stage="daily_recheck",model=model,service_tier=None,input_tokens=95000)
        with self.assertRaises(allowance.Limit):
            with allowance.reserve(model,*allowance.GATE,audit=True):
                self.fail()
        with allowance.reserve(model,*allowance.GATE):
            pass
        common.record_ai_usage(stage="triage",model=model,service_tier=None,input_tokens=904999)
        with self.assertRaises(allowance.Limit):
            with allowance.reserve(model,2,1,audit=True):
                self.fail()

    def test_no_fallback_spending_for_audit(self):
        client=Mock()
        respond(client.responses.create.return_value,None)
        client.responses.create.return_value.service_tier=None
        with patch.object(sequence,"OpenAI",return_value=client):
            with self.assertRaises(sequence.AnalysisError):
                sequence.classify(self.cam,fixture("",1,self.start,self.start+timedelta(seconds=4),
                    self.root,0),audit=True)
        self.assertEqual(client.responses.create.call_count,1)

    def test_no_gate_alarm_from_unrelated_room_view(self):
        ans=answer(category="garage_gate_open",status="critical",frame_ids=[0,15])
        result,_=sequence.check(ans,{0:None,15:None},self.gate,16)
        self.assertEqual(result.status,"uncertain")
        self.assertNotEqual(result.category,"garage_gate_open")

    def test_review_rank_prefers_crossing_over_vehicle_or_routine_side(self):
        import crossings
        def rank(text):
            return crossings.priority(dict(description=text,category=crossings.PED,dvr="100",channel=3))
        self.assertGreater(rank("Uma pessoa atravessa a abertura do portão entre os quadros."),
                           rank("Uma pessoa caminha e sai do campo de visão."))
        self.assertGreater(rank("Pessoa sai pelo portão de veículos para a rua."),
                           rank("Uma pessoa atravessa a abertura do portão entre os quadros."))
        self.assertLess(rank("Uma pessoa atravessa a passagem estreita. O portão está fechado."),
                        rank("Pessoa em pé junto à abertura do portão."))
        self.assertEqual(rank("Portão de veículos sem pessoas ou veículos visíveis."),0)
        self.assertEqual(crossings.priority(dict(description="Um veículo sai do enquadramento.",
                         dvr="100",channel=4,category="normal_activity")),0)
        frames=fixture("",1,self.start,self.start+timedelta(seconds=4),self.root,0)
        out=crossings.check(self.crossing(opening="side",category="background_motion"),frames)
        self.assertEqual((out.category,out.status),("normal_activity","normal"))

    def test_gate_media_preserved_when_budget_blocks_call(self):
        import crossings, allowance
        rows=[dict(event_key="gate",dvr="100",channel=3,started_at=self.start.isoformat(),
                   ended_at=None,description="Pessoa sai pelo portão.",category="normal_activity",
                   evidence_path=None,error=None)]
        evidence=[]
        with patch.object(sequence,"capture",fixture),patch.object(crossings,"classify",
             side_effect=allowance.Limit("Limite preventivo de tokens")),patch.object(crossings,"enqueue") as push:
            reviews=crossings.recheck(rows,monitor.CAMERAS,self.root,evidence)
        self.assertIn("sem avaliação",reviews["gate"])
        self.assertEqual(len(evidence),1)
        self.assertTrue(evidence[0][2].is_file())
        self.assertFalse(isinstance(evidence[0][1],crossings.Crossing))
        push.assert_not_called()

    def _exhaust_reference(self):
        import allowance
        model="gpt-6-luna"
        env=patch.dict(os.environ,MONCOES_AI_TRIAGE_MODEL=model,MONCOES_AI_REVIEW_MODEL=model)
        env.start()
        self.addCleanup(env.stop)
        with common.db() as con:
            con.execute("""UPDATE vision_limits SET allowance_in=2405465,
                allowance_full=1129842,allowance_out=300526 WHERE model=?""",(model,))
        for stage, incoming, cached, outgoing in [
                ("triage",4556628,999954,254937), ("daily_recheck",142663,7306,7920)]:
            common.record_ai_usage(stage=stage,model=model,service_tier=None,
                input_tokens=incoming,cached_input_tokens=cached,output_tokens=outgoing)
        self.assertTrue(allowance.preflight())

    def _client(self,result):
        client=Mock()
        response=client.responses.create.return_value
        response.service_tier="default"
        response.model="gpt-6-luna"
        response.usage=Mock(input_tokens=2100,output_tokens=200,input_tokens_details=None,output_tokens_details=None)
        respond(response,result)
        return client

    def test_live_gate_push_and_usage_despite_history_overrun(self):
        import crossings, allowance
        self._exhaust_reference()
        when=common.now_local().replace(microsecond=0)
        common.set_state("gate_admin_from",str(when.timestamp()-10))
        self.addCleanup(common.set_state,"gate_admin_from","off")
        frames,self.gate=gate_scene(self.root)
        with common.db() as con:
            crossings.queue(con)
            con.execute("DELETE FROM gate_queue")
            con.execute("DROP TABLE IF EXISTS gate_notices")
        client=self._client(self.crossing(after=11))
        with patch.object(monitor,"MODE","observe"),patch.object(monitor,"capture_live_frames",
                return_value=list(frames.values())),patch.object(monitor,"inspect_frames",return_value=self.gate),\
                patch.object(crossings,"OpenAI",return_value=client),patch.object(monitor,
                "publish_portal_event",return_value=True) as post:
            self.assertTrue(monitor.process_event("100",3,when))
            self.assertTrue(post.call_args.args[0]["notify_external"])
            self.assertEqual(post.call_args.args[0]["category"],crossings.PED)
            post.assert_called_once()
            replay=crossings.inspect(monitor.CAMERAS["100"]["channels"]["3"],
                     list(frames.values()),self.root/"review.jpg",audit=True)
            self.assertIn("Limite preventivo",replay.description)
            client.responses.create.assert_called_once()
        with common.db() as con:
            row=con.execute("SELECT input_tokens,output_tokens FROM ai_usage WHERE stage='gate'").fetchone()
            self.assertEqual(tuple(row),(2100,200))
        self.assertTrue(any("Monitor do portão" in s for s in allowance.snapshot()))

    def test_room_poll_and_person_in_gap_continue_but_replay_stays_limited(self):
        self._exhaust_reference()
        client=self._client(positive())
        end=self.start+timedelta(seconds=12)
        with patch.object(sequence,"capture",fixture),patch.object(sequence,"inspect_frames",
                return_value=self.gate),patch.object(sequence,"OpenAI",return_value=client),\
                patch.object(monitor,"publish_portal_event"),patch.object(monitor,"notify_if_critical") as alert:
            self.assertTrue(monitor.process_event("101",1,self.start,end,"poll"))
            alert.assert_called_once()
            gap=sequence.review(self.cam,"test","101",1,self.start,end,self.root,watch=True,gap=True)
            self.assertTrue(gap.evaluated)
            replay=sequence.review(self.cam,"test","101",1,self.start,end,self.root,audit=True)
            self.assertFalse(replay.evaluated)
            self.assertEqual(client.responses.create.call_count,2)
        with common.db() as con:
            self.assertEqual(con.execute("SELECT SUM(input_tokens) FROM ai_usage WHERE stage='sequence'").fetchone()[0],4200)

    def test_optional_gap_does_not_hide_later_dvr_event(self):
        import door_watch
        self._exhaust_reference()
        end=self.start+timedelta(seconds=8)
        client=self._client(positive())
        with patch.object(sequence,"capture",fixture),patch.object(sequence.vision,"changes",return_value=True),\
                patch.object(sequence,"inspect_frames",return_value=sequence.PrefilterDecision(False)),\
                patch.object(door_watch,"recent",return_value=self.start),patch.object(monitor,"publish_portal_event"):
            self.assertTrue(monitor.process_event("101",1,self.start,end,"door_watch"))
            with common.db() as con:
                row=con.execute("SELECT * FROM events").fetchone()
                self.assertEqual(row["ai_model"],"local_only")
                self.assertTrue(Path(row["evidence_path"]).is_file())
        with patch.object(sequence,"capture",fixture),patch.object(sequence,"inspect_frames",
                return_value=self.gate),patch.object(sequence,"OpenAI",return_value=client),\
                patch.object(monitor,"publish_portal_event"),patch.object(monitor,"notify_if_critical") as alert:
            self.assertTrue(monitor.process_event("101",1,self.start,end,"poll"))
            alert.assert_called_once()
            client.responses.create.assert_called_once()

    def test_live_no_budget_dependency_and_no_extra_replay_when_history_missing(self):
        import allowance
        with patch.object(allowance,"db",side_effect=AssertionError("budget lookup on live path")):
            with allowance.reserve("new",*allowance.ROOM):
                pass
        for kwargs in [dict(audit=True),dict(supplemental=True)]:
            with self.assertRaises(allowance.Limit):
                with allowance.reserve("new",*allowance.ROOM,**kwargs):
                    self.fail()

    def test_incomplete_preserves_all_samples_and_records_usage_before_validation(self):
        import allowance
        client = self._client(positive())
        response = client.responses.create.return_value
        response.status = "incomplete"
        response.incomplete_details = Mock(reason="max_output_tokens")
        response.output_text = '{"description":"SECRET'
        response.usage.output_tokens = 1800
        response.usage.output_tokens_details = Mock(reasoning_tokens=1799)
        when = self.start+timedelta(minutes=21)
        req = (*self.request[:2], when, when+timedelta(seconds=8))
        with patch.object(sequence,"capture",fixture), patch.object(sequence,"inspect_frames",
                return_value=self.gate), patch.object(sequence,"OpenAI",return_value=client):
            summary, rows = daily_review.run(req, [], monitor.CAMERAS, self.root)
        reading = rows[0].reading
        self.assertFalse(reading.evaluated)
        self.assertTrue(reading.sheet.is_file())
        self.assertEqual(len(reading.local_frames),8)
        self.assertIn("max_output_tokens",reading.failure)
        self.assertNotIn("SECRET",str(rows))
        self.assertIn("8/8 segundos com imagem recuperada",summary)
        self.assertIn("0/8 com classificação válida",summary)
        self.assertGreater(len(reading.sent),0)
        self.assertEqual(client.responses.create.call_count,1)
        self.assertIn("1799 de raciocínio",allowance.run_totals(0)[0])
        self.assertIn("3900 tokens",allowance.run_totals(0)[0])
        self.assertEqual(len(list(common.EVIDENCE_DIR.glob(
            f"*/101_1_{when:%Y%m%d%H%M%S}_recheck/*.jpg"))),8)
        self.assertEqual(reading.final.status,"uncertain")

    def test_partial_failure_live_saves_frames_no_rebill_no_critical(self):
        client = self._client(positive())
        response = client.responses.create.return_value
        response.output_text = '{"incomplete":'
        when = self.start+timedelta(minutes=33)
        with patch.object(sequence,"capture",fixture),patch.object(sequence,"inspect_frames",
                return_value=self.gate),patch.object(sequence,"OpenAI",return_value=client),\
             patch.object(monitor,"publish_portal_event"),patch.object(monitor,"notify_if_critical") as push:
            self.assertTrue(monitor.process_event("101",1,when,when+timedelta(seconds=9),"poll"))
            client.responses.create.assert_called_once()
            push.assert_not_called()
        with common.db() as con:
            row = con.execute("SELECT * FROM events").fetchone()
            self.assertEqual(row["final_status"],"uncertain")
            self.assertTrue(row["needs_human_review"])
            self.assertIn("JSON inválido",row["description"])
            self.assertTrue(Path(row["evidence_path"]).is_file())
        samples=list(common.EVIDENCE_DIR.glob(f"*/101_1_{when:%Y%m%d%H%M%S}_monitor/*.jpg"))
        self.assertEqual(len(samples),9)
        self.assertTrue(all(p.stat().st_mode & 0o077 == 0 for p in samples))

    def test_refusal_truncation_and_bad_fields_are_distinct_and_redacted(self):
        from types import SimpleNamespace as Obj
        import visual_api
        cases = [
            (dict(output=[Obj(content=[Obj(type="refusal",refusal="SECRET")])]), "recusada"),
            (dict(status="incomplete",incomplete_details=Obj(reason="content_filter")), "content_filter"),
            (dict(status="incomplete",incomplete_details=Obj(reason="SECRET")), "motivo não informado"),
            (dict(status="failed",error=Obj(code="SECRET")), "sem código"),
            (dict(output_text=""), "vazia"),
            (dict(output_text='{"a": "SECRET"}'), "campos incompatíveis"),
            (dict(output_text="SECRET"), "JSON inválido")]
        for changes,reason in cases:
            r = Obj(**{**dict(status="completed", output=[],output_text=""), **changes})
            with self.subTest(reason=reason), self.assertRaises(sequence.AnalysisError) as error:
                visual_api.decode(r,sequence.SequenceAnalysis)
            self.assertIn(reason,str(error.exception))
            self.assertNotIn("SECRET",str(error.exception))

    def test_real_sdk_mock_transport_and_compact_schema(self):
        import json
        try:
            import httpx2 as httpx  # OpenAI SDK 3
        except ImportError:
            import httpx
        from openai import OpenAI
        received = []
        def serve(request):
            received.append(json.loads(request.content))
            item = positive().model_dump_json(exclude={"rule_reference","reasons"})
            return httpx.Response(200, json=dict(id="resp_mock",object="response",created_at=1,
                model="offline",status="completed",output=[dict(type="message",id="msg_mock",
                status="completed",role="assistant",content=[dict(type="output_text",text=item,
                annotations=[])])],usage=dict(input_tokens=300,output_tokens=100,total_tokens=400,
                input_tokens_details=dict(cached_tokens=42),output_tokens_details=dict(reasoning_tokens=10))))
        with OpenAI(api_key="test",base_url="https://example.invalid/v1",
                http_client=httpx.Client(transport=httpx.MockTransport(serve), trust_env=False)) as api,\
             patch.object(sequence,"OpenAI",return_value=api),patch.dict(os.environ,MONCOES_SEQUENCE_REASONING="low"):
            f = fixture("",1,self.start,self.start+timedelta(seconds=5),self.root,0)
            hit = sequence.classify(self.cam, f, audit=True, focus=f)
        self.assertEqual(hit.category,sequence.REMOVAL)
        self.assertEqual(len(received),1)
        data = received[0]
        self.assertEqual(data["max_output_tokens"],1800)
        self.assertEqual(data["reasoning"]["effort"],"low")
        self.assertFalse(data["store"])
        fmt = data["text"]["format"]
        self.assertTrue(fmt["strict"])
        self.assertFalse(fmt["schema"]["additionalProperties"])
        self.assertNotIn("reasons",fmt["schema"]["properties"])
        self.assertNotIn("rule_reference",fmt["schema"]["properties"])
        with common.db() as con:
            usage=con.execute("SELECT input_tokens,cached_input_tokens,output_tokens,reasoning_tokens FROM ai_usage").fetchone()
            self.assertEqual(tuple(usage),(300,42,100,10))

    def test_motion_sampling_keeps_both_sides_not_credited_for_unseen_ids(self):
        import vision
        frames = {}
        for k in range(20):
            img=Image.new("RGB",(180,100),"grey")
            if 13 <= k <= 16:
                img.paste("white",(12*(k-12),20,12*(k-12)+10,36))
            f=self.root/f"sample-{k}.jpg"
            img.save(f)
            frames[k]=f
        keep = vision.detail_ids(frames)
        self.assertTrue({0,12,13,14,15,16,17,19}.issubset(keep))
        self.assertLess(len(keep),20)
        _,sent = sequence.panels(frames,frames,self.root)
        hidden = next(k for k in frames if k not in sent)
        client = self._client(positive().model_copy(update={"frame_ids":[hidden,13],"door_id":13}))
        with patch.object(sequence,"OpenAI",return_value=client), self.assertRaises(
                sequence.AnalysisError) as err:
            sequence.classify(self.cam,frames,focus=frames)
        self.assertIn("referência",str(err.exception))
        self.assertNotIn(hidden,err.exception.sent)
        self.assertEqual(client.responses.create.call_count,1)

    def test_no_exit_without_visible_door_evidence(self):
        frames = fixture("",1,self.start,self.start+timedelta(seconds=6),self.root,0)
        for d in [dict(door="unclear"),dict(door_id=5),dict(door_id=-1)]:
            result,_=sequence.check(positive().model_copy(update=d),frames,self.gate,6)
            self.assertEqual(result.status,"uncertain")
            self.assertNotEqual(result.category,sequence.REMOVAL)

    def test_anchored_404_clips_preroll_and_end_and_no_double_count(self):
        end = self.start + timedelta(seconds=10)
        left = self.start - timedelta(seconds=3)
        right = end + timedelta(seconds=1)
        attempts = []
        def indexed(feed, dest, seconds, rotate):
            attempts.append(seconds)
            if left.strftime("%Y_%m_%d_%H_%M_%S").encode() not in feed:
                raise sequence.PlaybackError("DVR / RTSP 404")
            return fixture("",1,left,right,dest,0)
        with patch.object(daily_review,"indexed_ranges",return_value=[(left,right)]*2),\
             patch.object(sequence,"_decode",side_effect=indexed),patch.object(
             sequence,"inspect_frames",return_value=self.gate),patch.object(
             sequence,"classify",return_value=answer()) as call:
            summary,results = daily_review.run((*self.request[:3],end),[],monitor.CAMERAS,self.root)
        self.assertEqual(attempts,[10,14])
        self.assertEqual(call.call_count,1)
        self.assertEqual([f.name for f in call.call_args.args[1].values()],[f"{n}.jpg" for n in range(3,13)])
        self.assertEqual(results[-1].reading.seconds,list(range(10)))
        self.assertIn("10/10 segundos com imagem recuperada",summary)
        self.assertIn("1 retorno(s) RTSP 404",summary)

    def test_indexed_missing_gap_no_blind_404_halves(self):
        end = self.start+timedelta(seconds=20)
        r = daily_review.Result(self.start,end,None,failure="DVR / RTSP 404")
        files=[(end+timedelta(seconds=30),end+timedelta(seconds=41))]
        self.assertEqual(list(daily_review.indexed_retry(r,files)),[])
        self.assertEqual(len(list(daily_review.indexed_retry(r,[]))),2)
        with patch.object(sequence,"_decode") as decode, self.assertRaises(ValueError):
            sequence.capture("test",1,self.start,end,self.root,0,audit=True,
                             anchor=(self.start-timedelta(seconds=30),end))
        decode.assert_not_called()

    def test_gate_local_priority_wide_motion_over_side_and_dedup(self):
        import crossings
        def row(i,side=False):
            path=self.root/f"gate-{i}.jpg"
            sheet=Image.new("RGB",(640,360),"gray")
            x=100 if side else 210
            for j in range(4):
                left=x+320*(j%2)+j*10
                y=30+180*(j//2)
                sheet.paste("white",(left,y,left+18,y+50))
            sheet.save(path)
            return dict(dvr="100",channel=3,event_key=str(i),
                        started_at=(self.start+timedelta(seconds=i)).isoformat(),
                        description="Uma pessoa atravessa a abertura no portão.",
                        category="uncertain_context",evidence_path=str(path),error=None)
        side,wide,duplicate = row(60,True),row(20),row(22)
        sel = crossings.select([side,wide,duplicate])
        self.assertIn(sel[0][0]["event_key"],{"20","22"})
        self.assertEqual(sum(r["event_key"] in ("20","22") for r,_ in sel),1)
        self.assertGreater(crossings.local_rank(Path(wide["evidence_path"])),
                           crossings.local_rank(Path(side["evidence_path"])))
        neg = dict(side, description="Não há pessoa atravessando o portão.")
        self.assertFalse(crossings.select([neg]))
        self.assertFalse(crossings.select([dict(side,description="Uma pessoa atravessa a passagem estreita.")]))
        self.assertLessEqual(len(crossings.select([row(i*20) for i in range(12)])),6)

    def test_gate_invalid_result_saves_media_and_stops_further_api_on_429(self):
        import crossings
        rows = [dict(event_key=f"g{i}", dvr="100",channel=3,category="normal_activity",
                     description="Uma pessoa sai pelo portão para a rua.",error=None,
                     started_at=(self.start+timedelta(seconds=i*30)).isoformat(),ended_at=None,
                     evidence_path=None) for i in range(4)]
        evidence=[]
        error=RuntimeError("SECRET")
        error.status_code=429
        client=Mock()
        client.responses.create.side_effect=error
        with patch.object(sequence,"capture",fixture),patch.object(crossings,"OpenAI",return_value=client),\
             patch.object(crossings,"admin_push") as push:
            results=crossings.recheck(rows, monitor.CAMERAS, self.root,evidence)
        self.assertEqual(len(results),2)
        self.assertEqual(len(evidence),2)
        self.assertTrue(all(sheet.is_file() for _,_,sheet,_ in evidence))
        self.assertTrue(all("429" in value and "SECRET" not in value for value in results.values()))
        client.responses.create.assert_called_once()
        push.assert_not_called()

    def test_live_local_second_look_requires_person_not_just_motion(self):
        import crossings
        when = common.now_local().replace(microsecond=0)
        paths = []
        for n in range(12):
            p = self.root/f"gate{n}.jpg"
            img = Image.new("RGB", (320,180), "grey")
            if n in (7,8):
                img.paste("white", (210,35,228,99))
            img.save(p)
            paths.append(p)
        no = sequence.PrefilterDecision(False)
        with patch.object(monitor,"capture_live_frames",return_value=paths),patch.object(
                monitor,"inspect_frames",side_effect=[no]*4+[no]*3+[self.gate]) as detect,patch.object(
                monitor,"publish_portal_event"),patch.object(crossings,"admin_push",return_value=False),patch.object(
                crossings,"classify",return_value=self.crossing(after=11)) as paid:
            self.assertTrue(monitor.process_event("100",3,when))
            paid.assert_not_called()
            self.assertTrue(monitor.process_event("100",3,when+timedelta(seconds=60)))
            self.assertFalse(detect.call_args.args[1]["prefilter_gate_watch"])
            self.assertLessEqual(len(detect.call_args.args[0]),4)
            paid.assert_called_once()
            self.assertLessEqual(len(paid.call_args.args[1]),6)
            self.assertTrue({6,7}.issubset(paid.call_args.args[1]))

    def test_gate_missing_interior_seconds_cannot_confirm_exit(self):
        import crossings
        frames=fixture("",3,self.start,self.start+timedelta(seconds=4),self.root,0)
        del frames[2]
        with patch.object(crossings,"classify",return_value=self.crossing()):
            result=crossings.inspect({},frames,self.root/"contact.jpg",audit=True)
        self.assertEqual(result.status,"uncertain")
        self.assertNotEqual(result.category,crossings.PED)
        self.assertTrue(result.needs_human_review)

    def test_distinct_counts_when_valid_and_invalid_reads_overlap(self):
        when = self.start
        def review(*args,**kw):
            first = args[4] == when
            return sequence.Reading(self.gate,answer(),list(range(20)),[],[],self.root/"mock",
                evaluated=not first,sent=(0,1,19),failure="IA / resposta vazia" if first else "")
        with patch.object(sequence,"review",side_effect=review):
            summary,_ = daily_review.run((*self.request[:3],when+timedelta(seconds=39)),[],
                                         monitor.CAMERAS,self.root)
        self.assertIn("39/39 segundos com imagem recuperada",summary)
        self.assertIn("5/39 com imagem enviada",summary)
        self.assertIn("3/39 com classificação válida",summary)
        self.assertIn("36 s com imagens apenas",summary)

    def test_live_404_uses_original_catalogue_without_extra_http_requests(self):
        a = self.start
        b = a + timedelta(seconds=10)
        c = b + timedelta(seconds=1)
        d = a + timedelta(seconds=20)
        raw=[]
        reply="found=2\n" + "".join(
            f"items[{j}].StartTime={x:%Y-%m-%d %H:%M:%S}\nitems[{j}].EndTime={y:%Y-%m-%d %H:%M:%S}\n"
            for j,(x,y) in enumerate([(a,b),(c,d)]))
        with patch.object(monitor,"api_get",side_effect=["result=1","OK",reply,"OK","OK"]) as api:
            merged=monitor.search_motion("test",1,a,d,raw_files=raw)
        self.assertEqual(len(merged),1)
        self.assertEqual(raw,[(a,b),(c,d)])
        def decoder(feed,dest,n,rotate):
            if n==20:
                raise sequence.PlaybackError("DVR / RTSP 404")
            return fixture("",1,a,a+timedelta(seconds=n),dest,0)
        with patch.object(sequence,"_decode",side_effect=decoder) as decode:
            frames=sequence.capture("test",1,a,d,self.root,0,catalog=raw)
            self.assertEqual(len(frames),19)
            self.assertNotIn(10,frames)
            self.assertFalse(sequence.supported_motion(frames,[9,11]))
        self.assertEqual(api.call_count,5)
        self.assertEqual(decode.call_count,3)

    def test_token_subtotal_counts_each_stage_once(self):
        import allowance
        for stage in ["daily_recheck","gate_recheck","sequence","gate"]:
            common.record_ai_usage(model="mock",stage=stage,service_tier=None,input_tokens=100,
                                   cached_input_tokens=35,output_tokens=20,reasoning_tokens=6)
        lines=allowance.run_totals(0)
        self.assertEqual(len(lines),3)
        self.assertIn("2 chamadas | 240 tokens",lines[-1])

    def test_frontal_claim_requires_lanes_direction_and_a_path(self):
        import crossings
        for i,(bars,side,inward,direction,expected) in enumerate([
                (True,False,False,"out",False),
                (False,True,True,"in",False),
                (False,False,True,"out",False),
                (False,False,True,"in",True),
                (False,False,False,"out",True)]):
            folder = self.root/str(i)
            frames,decision = gate_scene(folder,bars=bars,side=side,inward=inward)
            with patch.object(crossings,"classify",return_value=self.crossing(
                    direction=direction,after=11)) as classify:
                actual = crossings.inspect({},frames,folder/"sheet.jpg",frontal=True,
                                           people=dict(decision.people))
                self.assertEqual(actual.category==crossings.PED,expected)
                self.assertTrue(actual.needs_human_review)
                classify.assert_called_once()
                if not expected:
                    self.assertFalse(crossings.admin_push(actual,common.now_local(),"test"))
        # No detection must never be promoted by text or direction alone.
        with patch.object(crossings,"classify",return_value=self.crossing(after=11)):
            result = crossings.inspect({},frames,folder/"sheet.jpg",frontal=True,people={})
            self.assertEqual(result.category,"uncertain_context")

    def test_frontal_replay_screen_is_local_and_live_keeps_independent_risks(self):
        import crossings
        frames,decision = gate_scene(self.root,bars=True)
        with patch.object(crossings,"classify") as classify:
            answer = crossings.inspect({},frames,self.root/"sheet.jpg",frontal=True,audit=True)
            self.assertIsInstance(answer,crossings.LocalGate)
            saved = dict(dvr="100",channel=3,description="Pessoa sai a pé pelo portão.",
                         category=crossings.PED,event_key="a",evidence_path=str(self.root/"sheet.jpg"))
            local = {}
            self.assertEqual(crossings.select([saved],local),[])
            self.assertIn("Grade contínua",local["a"])
            classify.assert_not_called()
            classify.return_value = self.crossing(category="forced_access_attempt",status="critical")
            risk = crossings.inspect({},frames,self.root/"sheet.jpg",frontal=True,
                                     people=dict(decision.people))
            self.assertEqual(risk.category,"forced_access_attempt")
            self.assertEqual(risk.status,"critical")
            classify.assert_called_once()

    def test_prefilter_reuses_original_ssd_boxes_without_extra_forward(self):
        import numpy as np
        import prefilter
        frames,_ = gate_scene(self.root)
        net = Mock()
        net.forward.return_value = np.array([[[[0,1,.90,.55,.18,.70,.69],
                                                [0,1,.10,.2,.1,.3,.2],
                                                [0,3,.90,.1,.2,.4,.5]]]])
        with patch.object(prefilter,"_load_net",return_value=net):
            decision = prefilter.inspect_frames([frames[1]],{"prefilter_classes":["person"]})
        self.assertEqual(net.forward.call_count,1)
        self.assertEqual(len(dict(decision.people)[frames[1]]),1)
        self.assertAlmostEqual(dict(decision.people)[frames[1]][0][3],.69,delta=.004)

    def test_weak_door_cue_starts_bounded_follow_without_faking_access(self):
        import door_watch
        with common.db() as con:
            door_watch.setup(con)
            con.execute("DELETE FROM door_windows")
        end = self.start+timedelta(seconds=10)
        near = sequence.Reading(self.gate,answer(),list(range(10)),[],[],self.root/"test.jpg",
                               follow_motion=True,sent=(2,7,9))
        door_watch.remember("101",1,self.start,end,near)
        door_watch.remember_context("101",1,self.start,end,near)
        self.assertIsNone(door_watch.recent("101",1,end))
        self.assertIn("movimento",door_watch.hint("101",1,end))
        self.assertFalse(door_watch.hint("101",2,end))
        self.assertFalse(door_watch.hint("101",1,end+timedelta(seconds=3)))
        process = Mock()
        door_watch.follow("101",1,self.end,process,lambda *_:[])
        self.assertEqual(process.call_count,2)
        self.assertEqual(process.call_args.args[3],end+timedelta(seconds=39))
        self.assertEqual(process.call_args.args[4],"door_probe")
        door_watch.follow("101",1,self.end,process,lambda *_:[])
        self.assertEqual(process.call_count,2)

    def test_probe_limit_never_prevents_live_call_or_consumes_replay_slice(self):
        import allowance
        model = "gpt-6-luna"
        with allowance.reserve(model,15000,1000,probe=True):
            with self.assertRaises(allowance.Limit):
                with allowance.reserve(model,6000,1000,probe=True):
                    self.fail()
        common.record_ai_usage(stage="door_probe",model=model,service_tier=None,input_tokens=19500)
        with self.assertRaises(allowance.Limit):
            with allowance.reserve(model,1000,100,probe=True):
                self.fail()
        with allowance.reserve(model,*allowance.ROOM,audit=True):
            pass
        with allowance.reserve(model,*allowance.ROOM):
            pass

    def test_context_never_infers_removal_or_connects_a_gap(self):
        start=self.start
        def part(a,ids):
            sec = list(range(5))
            read = sequence.Reading(self.gate,answer(),sec,ids,ids,self.root/"contact.jpg",
                    sent=tuple(sec),transport="Possível transporte",kind="banco ou banqueta")
            return daily_review.Result(start+timedelta(seconds=a),start+timedelta(seconds=a+5),
                                       None,reading=read)
        parts=[part(0,[1,4]),part(4,[0,4]),part(10,[0,3])]
        events=list(daily_review.episodes(parts))
        self.assertEqual(len(events),2)
        self.assertIn("06:00:01 a 06:00:08",events[0])
        self.assertTrue(all(r.reading.final.category!=sequence.REMOVAL for r in parts))
        self.assertIn("(1 s)",daily_review.diagnostics(parts))
        parts[0].indexed=tuple(range(5))
        self.assertIn("1 s não constam",daily_review.diagnostics(parts))

    def test_partial_uses_prior_decoded_start_and_never_credits_preroll(self):
        end=self.start+timedelta(seconds=10)
        r=daily_review.Result(self.start,end,None,reading=Mock(seconds=[0,1,2,6,7,8,9]))
        retry,=daily_review.indexed_retry(r,[])
        self.assertEqual(retry.anchor,(self.start,self.start+timedelta(seconds=6)))
        self.assertEqual(retry.start,self.start+timedelta(seconds=3))
        self.assertEqual(retry.end,self.start+timedelta(seconds=6))

    def test_exact_cache_reuses_valid_replay_only_and_invalidates_on_context(self):
        end=self.start+timedelta(seconds=6)
        frames=fixture("",1,self.start,end,self.root,0)
        client=self._client(positive())
        with patch.object(sequence,"OpenAI",return_value=client):
            first=sequence.classify(self.cam,frames,audit=True,scope="same")
            again=sequence.classify(self.cam,frames,audit=True,scope="same")
            self.assertFalse(first._reused)
            self.assertTrue(again._reused)
            client.responses.create.assert_called_once()
            sequence.classify(self.cam,frames,audit=False,scope="same")
            sequence.classify(self.cam,frames,audit=True,scope="same",prior="novo")
            Image.new("RGB",(160,90),"white").save(frames[0])
            sequence.classify(self.cam,frames,audit=True,scope="same")
            with common.db() as con:
                con.execute("UPDATE replay_cache SET expires=0")
            sequence.classify(self.cam,frames,audit=True,scope="same")
            self.assertEqual(client.responses.create.call_count,5)
            with common.db() as con:
                self.assertEqual(con.execute("SELECT count(*) FROM ai_usage").fetchone()[0],5)
                rows=con.execute("SELECT result FROM replay_cache").fetchall()
                self.assertTrue(all("base64" not in row[0] for row in rows))

    def test_quiet_door_has_no_zoom_and_extra_crops_never_inflate_time(self):
        import vision
        details={}
        for n in range(9):
            image=Image.new("RGB",(512,461),"grey")
            path=self.root/f"detail-{n}.jpg"
            image.save(path)
            details[n]=path
        self.assertFalse(vision.hand_detail(details))
        for n in (2,3,4):
            image=Image.new("RGB",(512,461),"grey")
            image.paste("white",(120+20*n,83,240+20*n,171))
            image.paste("black",(140+20*n,99,221+20*n,150))
            image.save(details[n])
        zoom=vision.hand_detail(details)
        self.assertTrue(zoom)
        self.assertLessEqual(len(zoom),3)
        views,ids=sequence.panels(details,details,self.root,zoom)
        self.assertEqual(len(views),2)
        self.assertTrue(set(zoom).issubset(ids))
        self.assertEqual(len(ids),len(set(ids)))
        self.assertLessEqual(len(ids),len(details))

    def test_two_people_on_opposite_sides_cannot_form_one_track(self):
        import front_gate
        frames,detected=gate_scene(self.root)
        boxes = dict(detected.people)
        static = {n:boxes[frames[0]] + boxes[frames[11]] for n in frames}
        views = front_gate.profiles(frames)
        for direction in ("in","out"):
            self.assertFalse(front_gate.supports(views,static,0,11,direction))
        self.assertFalse(front_gate.pairs(views,static))

    def test_bracketed_index_hole_gets_one_alternative_seek(self):
        end = self.start + timedelta(seconds=20)
        read = Mock(seconds=[*range(10),*range(13,20)])
        row = daily_review.Result(self.start,end,None,reading=read)
        attempts=list(daily_review.indexed_retry(row,[(self.start,end)]))
        self.assertEqual(len(attempts),2)
        self.assertNotEqual(attempts[0].anchor,attempts[1].anchor)
        self.assertEqual(attempts[1].anchor,(self.start+timedelta(seconds=9),
                                             self.start+timedelta(seconds=14)))
        self.assertEqual(attempts[1].start,self.start+timedelta(seconds=10))
        self.assertEqual(attempts[1].end,self.start+timedelta(seconds=13))
