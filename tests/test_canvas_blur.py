import subprocess
import tempfile
import unittest
from pathlib import Path

from crispframe.codec import CodecSettings, canvas_size
from crispframe.archive_job import parts_dir
from crispframe.ffutils import ffmpeg
from crispframe.codec import video_codec_args
from crispframe.pipeline import EncodeConfig, encode_cmd


class CanvasBlurTests(unittest.TestCase):
    def test_auto_canvas(self):
        for width, height in [(1280, 720), (1920, 1080), (3840, 2160), (7680, 4320)]:
            out_w, out_h = canvas_size(height, width)
            self.assertEqual(out_h, width)
            self.assertLessEqual(abs(out_w - width * 16 / 9), 2)
            self.assertEqual((out_w - height) % 4, 0)
            self.assertEqual(canvas_size(width, height, -90), (out_w, out_h))
            self.assertEqual(canvas_size(width, height), (width, height))

    def test_trim_before_split_only_on_main_video(self):
        config = EncodeConfig(canvas_blur=3, canvas=(6828, 3840), main_video=1, bit_depth=10, map_all_streams=True)
        cmd = encode_cmd(Path("in.mkv"), config, trim=[(1, 9000)])
        self.assertEqual(cmd.count("-filter:v:1"), 1)
        chain = cmd[cmd.index("-filter:v:1") + 1]
        self.assertTrue(chain.startswith("trim=end_pts=9000,split"))
        self.assertIn("scale=6828:3840", chain)
        self.assertIn("[bg][subject]overlay", chain)
        self.assertIn("format=yuv420p10", chain)
        self.assertNotIn("-filter:v:0", cmd)

    def test_roi_only_on_main_video(self):
        src = Path("portrait.mp4")
        cs = CodecSettings(canvas_blur=2, container="mp4", bit_depth=8)
        cfg = EncodeConfig(args=video_codec_args(cs), canvas_blur=2, main_video=1,
                           canvas=canvas_size(2160, 3840), roi_width=2160, map_all_streams=True)
        cmd = encode_cmd(src, cfg, trim=[(0, 42), (1, 42)])
        self.assertIn("libx264", cmd)
        self.assertIn("aq-mode=1", cmd)
        self.assertEqual(cmd[cmd.index("-filter:v:0") + 1], "trim=end_pts=42")
        chain = cmd[cmd.index("-filter:v:1") + 1]
        self.assertIn("addroi=2334:0:2160:ih:-6/51:clear=1,addroi=0:0:iw:ih:8/51", chain)
        self.assertNotEqual(parts_dir(src, cs), parts_dir(src, CodecSettings(container="mp4")))
        cs.container = "avi"
        with self.assertRaises(ValueError):
            video_codec_args(cs)

    def test_high_fidelity_round_trip(self):
        def run(*args):
            return subprocess.check_output([ffmpeg(), "-v", "error", *args])

        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "source.mkv"
            out = Path(folder) / "canvas.mkv"
            for depth, fmt in [(8, "yuv420p"), (10, "yuv420p10le")]:
                run("-y", "-f", "lavfi", "-i", f"testsrc2=s=180x320:r=3:d=1,format={fmt}",
                    "-c:v", "ffv1", str(src))
                cs = CodecSettings(canvas_blur=2, bit_depth=depth)
                cfg = EncodeConfig(args=video_codec_args(cs), canvas_blur=2,
                                   canvas=canvas_size(180, 320), bit_depth=depth, roi_width=180)
                subprocess.check_call(encode_cmd(src, cfg, log_options=["-v", "error"],
                                                 output=[str(out)]))
                frames = run("-i", str(out), "-pix_fmt", fmt, "-f", "rawvideo", "-")
                self.assertEqual(len(frames), 568 * 320 * 3 // 2 * 3 * (1 if depth == 8 else 2))

    def test_default_and_resume_isolation(self):
        src = Path("in.mkv")
        self.assertNotIn("-filter:v:0", encode_cmd(src, EncodeConfig()))
        self.assertEqual(len({parts_dir(src, CodecSettings(canvas_blur=i))
                              for i in range(5)}), 5)
