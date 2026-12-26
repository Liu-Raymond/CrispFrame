"""Fast encoder telemetry and resume-proof regressions. Uses only temporary/synthetic data."""
from pathlib import Path
import io
import json
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from crispframe.encode_metrics import RecentRate
from crispframe.segment_receipts import PartReceipt, _binary_digest, context_key, decode_resume_stream, file_id
from crispframe.archive_job import _segment_done, _migrate_tail
from crispframe.pipeline import EncodeConfig, run_passthrough


class Rates(unittest.TestCase):
    def test_resumed_position_not_counted(self):
        r = RecentRate(500)
        self.assertIsNone(r.update(501, 24))
        self.assertEqual(r.update(502, 48), 24)
        self.assertIsNone(r.update(503, 72))
        self.assertEqual(r.update(504, 96), 24)

    def test_rate_follows_current_not_session_average(self):
        r = RecentRate(0)
        for s in range(1, 101):
            fps = r.update(s, 1000 + (s-10)*5 if s > 10 else s*100)
        self.assertAlmostEqual(fps, 5)
        self.assertLessEqual(len(r.samples), 10)

    def test_attempt_restart_and_bad_progress(self):
        r = RecentRate(80)
        self.assertEqual(r.update(82, 12), 6)
        self.assertIsNone(r.update(81, 30))
        self.assertIsNone(r.update(83, 2))
        self.assertEqual(r.update(84, 24), 6)

    def test_real_frame_control_and_bounded_errors(self):
        class Proc:
            returncode = 1
            def wait(self): return self.returncode
        p = Proc();p.stdout = io.StringIO("frame=11\nout_time_ms=1\nframe=34\nprogress=end\n")
        special = "Svt[error]: authentication-not-used synthetic missing parameter"
        p.stderr = io.StringIO("\n".join(["head"] + ["noise "*1100]*120 + [special]+["end"]*5))
        frames = []
        with patch("crispframe.pipeline.ffmpeg",return_value="fake"), patch("crispframe.pipeline.subprocess.Popen",return_value=p):
            with self.assertRaises(RuntimeError) as exc:
                run_passthrough(SimpleNamespace(path=Path("src"),duration=4),Path("output.mkv"),
                                encode=EncodeConfig(),frame_callback=frames.append)
        self.assertEqual(frames,[11,34])
        self.assertIn(special,str(exc.exception))
        self.assertLess(len(str(exc.exception)), 100000)


class Receipts(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.addCleanup(self.t.cleanup)
        self.part = Path(self.t.name)/"part0000.mkv"
        self.part.write_bytes(b"temporary fake part, not media")
        self.receipt = PartReceipt(self.part,context_key({"job":1}))
        self.running = lambda:False
    def mint(self):
        self.receipt.record(file_id(self.part),self.running)
    def test_first_deep_then_approved_hash_only(self):
        ok = SimpleNamespace(returncode=0,stderr=b"",stdout=b"")
        meta = SimpleNamespace(returncode=0,stderr="",stdout='{"format":{"duration":600}}')
        with patch("crispframe.verify.probe_stream_meta",return_value={}),patch("crispframe.archive_job.ffmpeg",return_value="encoder"),patch("crispframe.ffutils.ffprobe",return_value="probe"),patch("crispframe.archive_job.decode_resume_stream",return_value=(0,True)) as decode,patch("crispframe.archive_job.subprocess.run",return_value=meta) as subprocess_run:
            self.assertTrue(_segment_done(self.part,600,receipt=self.receipt))
            self.assertEqual((decode.call_count,subprocess_run.call_count),(1,1))
            self.assertTrue(_segment_done(self.part,600,receipt=self.receipt))
            self.assertEqual((decode.call_count,subprocess_run.call_count),(1,1))
    def test_same_size_tamper_rejected(self):
        self.mint()
        self.part.write_bytes(b"x"*self.part.stat().st_size)
        self.assertIs(self.receipt.lookup(self.running),False)
        self.assertFalse(self.receipt.path.exists())
    def test_malformed_and_different_context_must_recheck(self):
        self.mint()
        self.assertIsNone(PartReceipt(self.part,"new-params").lookup(self.running))
        for data in ("{","[]",'{"sha256":"ABBA"}',"a"*2049):
            self.receipt.path.write_text(data)
            self.assertIsNone(self.receipt.lookup(self.running))
    def test_cancel_never_mints_and_preserves_previous_proof(self):
        self.receipt.record(file_id(self.part),lambda:True)
        self.assertFalse(self.receipt.path.exists())
        self.mint()
        self.assertIs(self.receipt.lookup(lambda:True),False)
        self.assertTrue(self.receipt.path.exists())
    def test_interleaved_mutation_not_minted(self):
        initial = file_id(self.part)
        self.part.write_bytes(b"updated")
        self.receipt.record(initial,self.running)
        self.assertFalse(self.receipt.path.exists())
    def test_tool_change_produces_new_identity(self):
        one = _binary_digest(self.part,self.running)
        self.part.write_bytes(b"replacement tool")
        self.assertNotEqual(_binary_digest(self.part,self.running),one)
    def test_source_changed_at_publish_does_not_mint(self):
        from unittest.mock import Mock
        receipt = PartReceipt(self.part, "key", Mock(side_effect=[True,False]))
        receipt.record(file_id(self.part),self.running)
        self.assertFalse(receipt.path.exists())

    def test_reparse_receipt_never_read_or_written(self):
        with patch("crispframe.segment_receipts.is_linklike",side_effect=lambda p:p == self.receipt.path):
            self.mint()
            self.assertFalse(self.receipt.path.exists())
            self.assertIsNone(self.receipt.lookup(self.running))

    def test_nonzero_decode_or_warning_never_mints(self):
        for ret,err,expected in [(1,b"error",False),(0,b"warning",True)]:
            r = SimpleNamespace(returncode=ret,stderr=err,stdout='{"format":{"duration":600}}')
            with patch("crispframe.verify.probe_stream_meta",return_value={}),patch("crispframe.archive_job.ffmpeg",return_value="encoder"),patch("crispframe.ffutils.ffprobe",return_value="probe"),patch("crispframe.archive_job.decode_resume_stream",return_value=(ret,not err)), patch("crispframe.archive_job.subprocess.run",return_value=r):
                self.assertEqual(_segment_done(self.part,600,receipt=self.receipt),expected)
                self.assertFalse(self.receipt.path.exists())
    def test_cancel_interrupts_quiet_owned_decoder(self):
        start = time.monotonic()
        code, clean = decode_resume_stream([sys.executable,"-c","import time; time.sleep(15)"],
                                            lambda:time.monotonic() - start > .1, {})
        self.assertLess(time.monotonic()-start, 4)
        self.assertNotEqual(code,0)
        self.assertFalse(clean)
    def test_decoder_warning_large_stderr_is_drained(self):
        code, clean = decode_resume_stream([sys.executable,"-c","import sys; sys.stderr.write('x'*800000)"],
                                           lambda:False, {})
        self.assertEqual(code,0)
        self.assertFalse(clean)

    def test_tail_migration_durable_before_immediate_second_pause(self):
        d = self.part.parent
        old = d / "part0002.mkv"
        old.write_bytes(b"obsolete tail")
        proof = old.with_name(old.name + ".checked.json")
        proof.write_text("obsolete receipt")
        _migrate_tail(d, {"total_segments":3, "unchanged": "yes"}, 3, ".mkv")
        self.assertFalse(old.exists())
        self.assertFalse(proof.exists())
        self.assertTrue(self.part.exists())
        m = json.loads((d / "manifest.json").read_bytes())
        self.assertGreater(m["tail_rev"], 0)
        self.assertEqual(m["unchanged"], "yes")

    def test_short_duration_not_cached(self):
        r = SimpleNamespace(returncode=0,stderr=b"",stdout='{"format":{"duration":595}}')
        with patch("crispframe.verify.probe_stream_meta",return_value={}),patch("crispframe.archive_job.ffmpeg",return_value="encoder"),patch("crispframe.ffutils.ffprobe",return_value="probe"),patch("crispframe.archive_job.decode_resume_stream",return_value=(0,True)), patch("crispframe.archive_job.subprocess.run",return_value=r):
            self.assertFalse(_segment_done(self.part,600,receipt=self.receipt))
            self.assertFalse(self.receipt.path.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
