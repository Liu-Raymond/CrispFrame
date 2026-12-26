"""Regression coverage for decode/mux separation. No user files or audio fixtures."""
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch, MagicMock

import sys
if Path(__file__).parent.name == "tests":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crispframe import verify as v
from crispframe.audio_dts import _prove_pairs, NULL_DTS

reported = "[null @ 0000018a87f12e40] Application provided invalid, non monotonically increasing dts to muxer in stream 1: 321696392 >= 321696384"
corrupt = "[aac @ 123abc] Error decoding AAC frame header."

def proof(a=None, b=None, events=None, cancel=None):
    a = [(0, 1024, 'a'), (1024, 1, 'b'), (1025, 1007, 'c'), (2032, 1024, 'd')] if a is None else a
    b = [(0, 21, 'a'), (21, 21, 'b'), (21, 21, 'c'), (42, 22, 'd')] if b is None else b
    return _prove_pairs(a, b, [(1016, 1008)] if events is None else events, 48000, cancel)

class Regression(unittest.TestCase):
    def test_proof(self): self.assertEqual(proof(), 4)
    def test_mismatch(self):
        for b in ([(0,21,'x')], [(0,21,'a')], [(0,21,'a'),(21,800,'b'),(21,21,'c'),(42,22,'d')], [(0,21,'a'),(21,21,'b'),(20,21,'c'),(42,22,'d')], [(0,21,'a'),(21,21,'b'),(23,21,'c'),(42,22,'d')]):
            with self.subTest(b=b), self.assertRaises(ValueError): proof(b=b)
    def test_alarm_bounds(self):
        for w in ([(1057,1008)], [(1008,1008)], [(1050,1048)], [(200,192)], [(1016,1008)]*2):
            with self.subTest(w=w), self.assertRaises(ValueError): proof(events=w)
    def test_cancel_proof(self):
        with self.assertRaises(InterruptedError):proof(cancel=lambda:True)
    def test_invalid_source(self):
        for a in ([(0,1024,'a'),(1024,1,'b'),(1024,1007,'c'),(2032,1024,'d')],[(0,800,'a'),(1024,1,'b'),(1025,1007,'c'),(2032,1024,'d')]):
            with self.assertRaises(ValueError):proof(a=a)
    def decode(self, msgs=(), rc=0, src=Path('src'), err=None, cancel=None):
        r = v.VerifyResult()
        proc = MagicMock(stdout=io.StringIO('out_time_ms=1000\n'),stderr=io.StringIO('\n'.join(msgs)),returncode=rc)
        with patch.object(v.subprocess, 'Popen', return_value=proc) as spawn, patch.object(v, 'ffmpeg', return_value='ffmpeg'), patch.object(v, 'prove_audio_collisions', return_value={1:4},side_effect=err) as evidence:
            v._decode_check(Path('out'),1,None,cancel,r,src)
        self.assertIn('0:a?', spawn.call_args.args[0])
        self.assertIn('0:V:0', spawn.call_args.args[0])
        return r, evidence
    def test_matching(self):
        r, e = self.decode([reported,reported.replace('stream 1','stream 2')])
        self.assertTrue(r.ok); self.assertFalse(r.decode_errors)
        self.assertIn("1 毫秒",r.lines[-1]); self.assertEqual(set(e.call_args.args[2]),{1,2})
    def test_rejected(self):
        for msgs, rc, src, err in [
                ([corrupt],0,Path('src'),None), ([reported,corrupt],0,Path('src'),None),
                ([reported],0,None,None), ([reported],1,Path('src'),None),
                ([],1,None,None), ([reported],0,Path('src'),ValueError('bad proof')),
                ([reported.replace('[null @','[aac @')],0,Path('src'),None),
                ([reported]*33,0,Path('src'),None)]:
            with self.subTest(rc=rc,src=src,err=err,num=len(msgs)):
                r,e=self.decode(msgs,rc,src,err)
                self.assertFalse(r.ok)
                if err is None: e.assert_not_called()
                if corrupt in msgs:self.assertIn(corrupt,r.decode_errors)
    def test_cancel_decode(self):
        r, e = self.decode([reported], cancel=lambda:True)
        self.assertFalse(r.ok); self.assertTrue(r.canceled);e.assert_not_called()
    def test_canceled_during_proof(self):
        r,e=self.decode([reported],err=InterruptedError())
        self.assertFalse(r.ok);self.assertTrue(r.canceled)
    def test_real_video(self):
        with tempfile.TemporaryDirectory(prefix='video-only-',dir=Path(__file__).parent) as d:
            path=Path(d,'signal.mkv')
            subprocess.run([v.ffmpeg(),'-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=64x64:rate=24:duration=2','-an','-c:v','libx264','-preset','ultrafast',str(path)],check=True)
            self.assertTrue(v.verify_output(path,path).ok)
            short=Path(d,'damaged.mkv')
            raw=path.read_bytes()
            short.write_bytes(raw[:len(raw)//2])
            result=v.verify_output(short,None)
            self.assertFalse(result.ok)
            self.assertTrue(result.decode_errors or result.failures)
            self.assertFalse(any("全片解码零错误" in x for x in result.lines))
if __name__ == '__main__':
    unittest.main(verbosity=2)
