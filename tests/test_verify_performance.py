"""Real-binary and fail-closed tests for reusing full-decoder input counters."""
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from crispframe import verify as v
from crispframe.verify_stats import DecodeCounts, DecodeLog

SUMMARY = "[in#0/matroska,webm @ 0012ab] [verbose]   Input stream #0:1 (video): 80 packets read (21093 bytes); 80 frames decoded; 0 decode errors;"

class VerifyPerformance(unittest.TestCase):
    def test_counter_parser(self):
        bucket = DecodeLog(1)
        for line in [SUMMARY.replace("#0:1", "#0:0"),
                     "[info] " + SUMMARY, SUMMARY.replace("in#0/", "out#0/")]:
            self.assertIsNone(bucket.consume(line))
        self.assertIsNone(bucket.usable())
        bucket.consume(SUMMARY)
        self.assertEqual(bucket.usable(), DecodeCounts(80,80))
        bucket.consume(SUMMARY)
        self.assertIsNone(bucket.usable())

    def test_malformed_and_severity(self):
        bucket = DecodeLog(1)
        bucket.consume(SUMMARY)
        bucket.consume(SUMMARY.replace("packets read","packets???"))
        self.assertIsNone(bucket.usable())
        for level in ("error","fatal","panic"):
            self.assertEqual(bucket.consume("[v#0 @ 12] [dec @ af] ["+level+"] prefixed [info] fake"),
                             "[v#0 @ 12] [dec @ af] prefixed [info] fake")
        self.assertTrue(bucket.consume("an unclassified line"))
        self.assertTrue(bucket.consume(SUMMARY.replace("0 decode errors","1 decode errors")))
        a=SUMMARY.replace("(video)", "(audio)").replace("80 frames decoded","80 frames decoded (300 samples)")
        self.assertTrue(bucket.consume(a.replace("0 decode errors","2 decode errors")))

    def test_missing_or_cut_log_uses_fallback(self):
        for stderr,stdout in [("", "progress=end\n"),(SUMMARY, "progress=continue\n"),
                              (SUMMARY.replace("#0:1","#0:0"),"progress=end\n")]:
            proc=MagicMock(stdout=io.StringIO(stdout),stderr=io.StringIO(stderr),returncode=0)
            with patch.object(v.subprocess,"Popen",return_value=proc),patch.object(v,"ffmpeg",return_value="ffmpeg"):
                r=v.VerifyResult()
                self.assertIsNone(v._decode_check(Path("out"),1,None,None,r,expected_index=1))
                self.assertTrue(r.ok)
        called=[]
        def count(p, *, decoded, cancel_check):
            called.append((p,decoded)); return 80
        with patch.object(v,"_stream_count",side_effect=count):
            r=v.VerifyResult();v._check_frame_count("src","out",None,r)
            self.assertTrue(r.ok);self.assertEqual(called,[("src",False),("out",False)])

    def test_unclassified_verbose_diagnostic_runs_strict_decoder(self):
        for baseline, ok in [("raw decoder failure",False),("",True)]:
            def proc(err):
                return MagicMock(stdout=io.StringIO("progress=end\n"),stderr=io.StringIO(err),returncode=0)
            r=v.VerifyResult()
            with patch.object(v.subprocess,"Popen",side_effect=[proc(SUMMARY+"\nraw decoder failure"),proc(baseline)]) as call,patch.object(v,"ffmpeg",return_value="ffmpeg"):
                self.assertIsNone(v._decode_check(Path("out"),1,None,None,r,expected_index=1))
                self.assertEqual(r.ok,ok); self.assertEqual(call.call_count,2)
                args=call.call_args_list[1].args[0];self.assertEqual(args[args.index("-v")+1],"error")

    def test_mismatch_checked_with_decoded_frames(self):
        for wanted,ok in [(80,True),(79,False)]:
            with patch.object(v, "_stream_count",side_effect=(81,wanted)) as count:
                r=v.VerifyResult()
                v._check_frame_count("src","out",None,r,counts=DecodeCounts(80,80))
                self.assertEqual(r.ok,ok)
                self.assertEqual([(c.args[0],c.kwargs["decoded"]) for c in count.call_args_list],
                                 [("src",False),("src",True)])
        with patch.object(v,"_stream_count",side_effect=InterruptedError):
            r=v.VerifyResult();v._check_frame_count("src","out",None,r,counts=DecodeCounts(80,80))
            self.assertFalse(r.ok);self.assertTrue(r.canceled)

    def test_tagged_errors_still_require_audio_proof(self):
        line = "[null @ 018a] [error] Application provided invalid, non monotonically increasing dts to muxer in stream 1: 321696392 >= 321696384"
        for extra,code,proof_fails,ok,call in [("",0,False,True,True),("",0,True,False,True),
                                   ("\n[aac @ 128a] [error] bad frame",0,False,False,False),
                                   ("",1,False,False,False)]:
            r=v.VerifyResult()
            stream=io.StringIO(line+extra+"\n"+SUMMARY)
            proc=MagicMock(stdout=io.StringIO("progress=end\n"),stderr=stream,returncode=code)
            with patch.object(v.subprocess,"Popen",return_value=proc),patch.object(v,"ffmpeg",return_value="ffmpeg"),patch.object(v,"prove_audio_collisions",return_value={1:554140},side_effect=ValueError("unproven") if proof_fails else None) as proof:
                v._decode_check(Path("out"),1,None,None,r,Path("src"),expected_index=1)
            self.assertEqual(r.ok,ok);self.assertEqual(proof.called,call)

    def test_multistream_actual_count_and_fallback(self):
        with tempfile.TemporaryDirectory(prefix="cf-perf-") as d:
            a,b=Path(d)/"a.mkv",Path(d)/"b.mkv"
            def ff(*args):
                subprocess.run([v.ffmpeg(),"-nostdin","-v","error",*map(str,args)],check=True)
            srt=Path(d)/"s.srt";srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nA\n",encoding="utf-8")
            cover=Path(d)/"cover.bin";cover.write_bytes(b"attachment fixture")
            ff("-f","lavfi","-i","testsrc2=size=32x32:rate=25:duration=2",
               "-f","lavfi","-i","color=size=32x32:rate=5:duration=1",
               "-f","lavfi","-i","anullsrc=r=48000:cl=mono:d=2","-i",srt,
               "-map","2:a","-map","0:v","-map","1:v","-map","2:a","-map","3:s",
               "-c:v","libx264","-threads","1","-preset","ultrafast","-c:a","aac",
               "-c:s","srt","-attach",cover,"-metadata:s:t:0","mimetype=application/octet-stream",a)
            ff("-i",a,"-map","0","-c","copy",b)
            info=v.probe_stream_meta(b)
            self.assertEqual(info["index"],1)
            self.assertEqual(v._stream_count(b,decoded=False,cancel_check=None),50)
            self.assertEqual(v._stream_count(b,decoded=True,cancel_check=None),50)
            stages=[]
            for fallback in [False,True]:
                with patch.object(v.DecodeLog,"usable",return_value=None) if fallback else patch.object(v,"DecodeLog",wraps=DecodeLog):
                    with patch.object(v,"_stream_count",wraps=v._stream_count) as counter:
                        r=v.verify_output(b,a,stage_callback=stages.append)
                        self.assertTrue(r.ok, r.failures)
                        self.assertEqual(counter.call_count,2 if fallback else 1)
                        self.assertTrue(any("50" in line and "包数一致" in line for line in r.lines))
            self.assertTrue(any("全部音轨" in n for n in stages))
            self.assertTrue(any("独立读取成品" in n for n in stages))

    def test_attached_picture_not_counted_or_used_for_progress(self):
        with tempfile.TemporaryDirectory(prefix="cf-cover-") as d:
            d=Path(d); src=d/"cover.mp4"; picture=d/"cover.jpg"
            def ff(*args):
                subprocess.run([v.ffmpeg(),"-nostdin","-v","error",*map(str,args)],check=True)
            ff("-f","lavfi","-i","color=size=32x32:duration=0.1","-frames:v","1","-c:v","mjpeg","-threads","1","-update","1",picture)
            ff("-f","lavfi","-i","testsrc2=size=48x48:rate=25:duration=3",
               "-f","lavfi","-i","anullsrc=r=48000:cl=mono:d=3","-i",picture,
               "-map","1:a","-map","2:v","-map","0:v","-c:a","aac","-c:v:0","copy",
               "-c:v:1","libx264","-threads","1","-disposition:v:0","attached_pic",
               "-disposition:v:1","default",src)
            import json
            info=json.loads(subprocess.check_output([v.ffprobe(),"-v","error","-show_streams","-of","json",str(src)]))["streams"]
            self.assertTrue(any(tr["disposition"].get("attached_pic") for tr in info))
            prog=[]; stage=[]
            with patch.object(v,"_stream_count",wraps=v._stream_count) as count:
                r=v.verify_output(src,src,progress_callback=lambda x,t: prog.append((x,t)),
                                  stage_callback=stage.append)
                self.assertTrue(r.ok,(r.failures,r.decode_errors))
                self.assertEqual(count.call_count,1)
            self.assertGreaterEqual(max(x for x,_ in prog),2.90)
            self.assertTrue(all(x<=total and total==r.duration for x,total in prog))
            self.assertTrue(any("75" in line and "包数一致" in line for line in r.lines))

if __name__ == "__main__":
    unittest.main(verbosity=2)
