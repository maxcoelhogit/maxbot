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
                needs_human_review=False, movement="none", object_motion="none", frame_ids=[])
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
        with common.db() as conn:
            conn.execute("DELETE FROM events")
            conn.execute("DELETE FROM ai_usage")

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
        self.assertEqual(len([e for e in req if e["type"] == "input_image"]), 10)
        self.assertEqual([e["text"] for e in req if e["type"] == "input_text"][1:],
                         [label for n in range(5) for label in (f"ID {n}", f"Detalhe do mesmo ID {n}")])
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
