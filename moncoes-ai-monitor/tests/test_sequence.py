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
                  frame_ids=[1, 2], object_motion="moves_with_person", status="critical", description="Trajetória de teste.")


def fixture(host, channel, start, end, dest, rotate, *, audit=False):
    dest.mkdir(exist_ok=True, parents=True)
    out = {}
    for i in range(int((end-start).total_seconds())):
        f = dest / f"{i}.jpg"
        Image.new("RGB", (160, 90), (25, 60, i*10)).save(f)
        out[i] = f
    return out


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
        self.lookup = patch.object(daily_review,"indexed_ranges",return_value=[])
        self.lookup.start()
        self.addCleanup(self.lookup.stop)
        with common.db() as conn:
            conn.execute("DELETE FROM events")
            conn.execute("DELETE FROM ai_usage")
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
        response=client.responses.parse.return_value
        response.service_tier = None
        response.model="test"
        response.output_parsed=positive()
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
            req=client.responses.parse.call_args.kwargs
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
        client.responses.parse.side_effect = error
        with patch.object(sequence, "capture", fixture), patch.object(
                sequence, "inspect_frames", return_value=self.gate), patch.object(
                sequence, "OpenAI", return_value=client):
            summary, parts = daily_review.run(self.request, [], monitor.CAMERAS, self.root)
        self.assertEqual(client.responses.parse.call_count, 1)
        self.assertIn("IA / HTTP 429", summary)
        self.assertNotIn("SECRET", summary + str(parts))
        self.assertNotIn("RTSP", summary)

    def test_detail_is_not_another_instant_and_carrying_is_not_exit(self):
        end = self.start+timedelta(seconds=5)
        client = Mock()
        response = client.responses.parse.return_value
        response.service_tier = None
        response.model = "test"
        response.output_parsed = answer(category="normal_activity", movement="carrying",
            object_motion="moves_with_person", frame_ids=[1,2])
        with patch.object(sequence, "capture", fixture), patch.object(
                sequence, "inspect_frames", return_value=self.gate), patch.object(
                sequence, "OpenAI", return_value=client):
            reading = sequence.review(self.cam, "test", "101", 1, self.start, end, self.root, audit=True)
        self.assertEqual(reading.final.status, "uncertain")
        self.assertIn("origem incerta", reading.transport)
        self.assertEqual(len(reading.seconds), 5)
        self.assertEqual(len(reading.focus), 5)
        self.assertEqual(sequence.focus_views(self.cam, "101", 2, reading.focus, self.root), {})
        req = client.responses.parse.call_args.kwargs["input"][1]["content"]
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
        images=fixture("",3,self.start,self.start+timedelta(seconds=12),self.root,0)
        client=Mock()
        response=client.responses.parse.return_value
        response.service_tier=None
        response.output_parsed=self.crossing(after=11)
        with patch.object(monitor,"MODE","observe"),patch.object(monitor,"capture_live_frames",
             return_value=list(images.values())) as capture,patch.object(monitor,"inspect_frames",
             side_effect=[sequence.PrefilterDecision(False)]*2+[self.gate]),patch.object(
             crossings,"OpenAI",return_value=client),patch.object(monitor,"publish_portal_event",
             return_value=True) as post,patch.object(monitor,"notify_if_critical") as webhook:
            self.assertTrue(monitor.process_event("100",3,when))
            self.assertEqual(capture.call_args.kwargs["count"],12)
            self.assertEqual(client.responses.parse.call_count,1)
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
        hit=positive().model_copy(update=dict(frame_ids=[2,3]))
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
        client.responses.parse.return_value.output_parsed=None
        client.responses.parse.return_value.service_tier=None
        with patch.object(sequence,"OpenAI",return_value=client):
            with self.assertRaises(sequence.AnalysisError):
                sequence.classify(self.cam,fixture("",1,self.start,self.start+timedelta(seconds=4),
                    self.root,0),audit=True)
        self.assertEqual(client.responses.parse.call_count,1)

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
        response=client.responses.parse.return_value
        response.service_tier="default"
        response.model="gpt-6-luna"
        response.usage=Mock(input_tokens=2100,output_tokens=200,input_tokens_details=None,output_tokens_details=None)
        response.output_parsed=result
        return client

    def test_live_gate_push_and_usage_despite_history_overrun(self):
        import crossings, allowance
        self._exhaust_reference()
        when=common.now_local().replace(microsecond=0)
        common.set_state("gate_admin_from",str(when.timestamp()-10))
        self.addCleanup(common.set_state,"gate_admin_from","off")
        frames=fixture("",3,self.start,self.start+timedelta(seconds=12),self.root,0)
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
            client.responses.parse.assert_called_once()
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
            self.assertEqual(client.responses.parse.call_count,2)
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
            client.responses.parse.assert_called_once()

    def test_live_no_budget_dependency_and_no_extra_replay_when_history_missing(self):
        import allowance
        with patch.object(allowance,"db",side_effect=AssertionError("budget lookup on live path")):
            with allowance.reserve("new",*allowance.ROOM):
                pass
        for kwargs in [dict(audit=True),dict(supplemental=True)]:
            with self.assertRaises(allowance.Limit):
                with allowance.reserve("new",*allowance.ROOM,**kwargs):
                    self.fail()
