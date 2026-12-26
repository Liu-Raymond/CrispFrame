"""verify.py 三项验证的独立单测（运行时 ffmpeg 合成媒体，不依赖 tests/ 素材）。

运行：.venv/Scripts/python.exe tests/test_verify.py
前提：ffmpeg/ffprobe 在 PATH 或 winget Gyan.FFmpeg 位置（ffutils 自动定位）。
"""
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crispframe.ffutils import ffmpeg
from crispframe.verify import fps_match, probe_stream_meta, verify_output


def _make_src(dirpath: Path) -> Path:
    """合成 1 视频 + 2 音轨 + 1 字幕 + 章节的 ~4 秒 MKV。

    字幕必须写满片长：-shortest 会以最短流截断整片（曾致截断用例无偏差可检）。"""
    srt = dirpath / "subs.srt"
    srt.write_text(
        "1\n00:00:00,500 --> 00:00:01,500\n第一条\n\n"
        "2\n00:00:02,000 --> 00:00:03,800\n第二条\n",
        encoding="utf-8")
    base = dirpath / "base.mkv"
    subprocess.run(
        [ffmpeg(), "-y", "-v", "error",
         "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25:duration=4",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
         "-f", "lavfi", "-i", "sine=frequency=880:duration=4",
         "-map", "0:v", "-map", "1:a", "-map", "2:a",
         "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
         "-c:a", "aac", "-shortest", str(base)],
        check=True)
    src = dirpath / "src.mkv"
    subprocess.run(
        [ffmpeg(), "-y", "-v", "error", "-i", str(base), "-i", str(srt),
         "-map", "0", "-map", "1", "-c:v", "copy", "-c:a", "copy",
         "-c:s", "srt", "-shortest", str(src)],
        check=True)
    return src


def _transcode(src: Path, dst: Path, *extra) -> Path:
    subprocess.run(
        [ffmpeg(), "-y", "-v", "error", "-i", str(src), *extra, str(dst)],
        check=True)
    return dst


def main() -> int:
    cases = []
    with tempfile.TemporaryDirectory(prefix="cf_verify_") as td:
        d = Path(td)
        src = _make_src(d)
        out = _transcode(src, d / "out.mkv", "-c:v", "libx264",
                         "-preset", "ultrafast", "-crf", "30", "-c:a", "copy",
                         "-c:s", "copy")

        # 1. 正常：三项全过
        r = verify_output(out, src, strict_metadata=True)
        cases.append(("正常产物全过", r.ok and not r.canceled))

        # 2. 时长篡改（截断 >0.5s 被检出）
        trunc = _transcode(src, d / "trunc.mkv", "-t", "2", "-c", "copy")
        r = verify_output(out, trunc, strict_metadata=True)
        cases.append(("时长篡改检出", not r.ok
                      and any("时长" in f for f in r.failures)))

        # 3. 损坏码流（截断字节 → 解码错误/非零退出）
        corrupt = d / "corrupt.mkv"
        data = out.read_bytes()
        corrupt.write_bytes(data[: len(data) // 3])
        r = verify_output(corrupt, None)
        cases.append(("损坏码流检出", not r.ok))

        # 4. strict 拒绝增强产物 / 宽松通过
        enh = _transcode(src, d / "enh.mkv", "-vf", "scale=640x480", "-r", "50",
                         "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
                         "-c:a", "copy")
        cases.append(("strict 拒绝元数据漂移",
                      not verify_output(enh, src, strict_metadata=True).ok))
        cases.append(("宽松模式通过",
                      verify_output(enh, src, strict_metadata=False).ok))

        # 5. 取消路径
        r = verify_output(out, None, cancel_check=lambda: True)
        cases.append(("取消路径", r.canceled and not r.ok))

        # 6. 59.94fps 源 → MKV 产物：容器帧率估算伪差不误判。
        #    源用精确时基的 MP4（显示精确 60000/1001，对应用户被外部 muxer 封装的
        #    源片）；MKV 产物经毫秒时间戳往返只能读出 19001/317（纯 remux 亦然）——
        #    字符串全等必然误杀（旧代码下本用例失败），2026-11-23 用户源片验证不过的根因
        ntsc_mp4 = d / "ntsc_src.mp4"
        subprocess.run(
            [ffmpeg(), "-y", "-v", "error",
             "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=60000/1001:duration=4",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
             "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast",
             "-crf", "28", "-c:a", "aac", "-shortest", str(ntsc_mp4)],
            check=True)
        cases.append(("59.94 源显示精确分数（前提）",
                      probe_stream_meta(ntsc_mp4)["r_frame_rate"] == "60000/1001"))
        out_ntsc = _transcode(ntsc_mp4, d / "ntsc.mkv", "-c:v", "libx264",
                              "-preset", "ultrafast", "-crf", "30",
                              "-c:a", "copy")
        cases.append(("59.94fps 容器伪差不误判",
                      verify_output(out_ntsc, ntsc_mp4, strict_metadata=True).ok))

        # 7. 真实帧率变化（59.94 → 60）仍被 strict 检出
        out60 = _transcode(ntsc_mp4, d / "fps60.mkv", "-r", "60",
                           "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
                           "-c:a", "copy")
        cases.append(("真实帧率变化检出",
                      not verify_output(out60, ntsc_mp4, strict_metadata=True).ok))

        # 8. fps_match 数值语义：伪差分数放行 / 真实差异拒绝 / 未知值回退
        cases.append(("fps_match 数值比对",
                      fps_match("19001/317", "60000/1001")
                      and fps_match("29011/242", "120000/1001")
                      and not fps_match("60/1", "60000/1001")
                      and not fps_match("24000/1001", "30000/1001")
                      and fps_match("0/0", "0/0")))

        # 9. VFR 后半段加速：默认 null 输出的 1/fps 时基把相邻帧舍入成
        #    相同 DTS，健康视频也报 non monotonically increasing dts。
        #    生成时显式用毫秒时基，保证样本的原始时间戳严格递增。
        vfr = d / "vfr.mkv"
        subprocess.run(
            [ffmpeg(), "-y", "-v", "error", "-f", "lavfi", "-i",
             "testsrc2=size=64x64:rate=25:duration=12", "-vf",
             "settb=1/1000,setpts='if(lt(N,200),N*40,8000+(N-200)*20)'",
             "-fps_mode", "passthrough", "-enc_time_base:v", "1:1000",
             "-c:v", "libx264", "-preset", "ultrafast", str(vfr)],
            check=True)
        legacy = subprocess.run(
            [ffmpeg(), "-v", "error", "-i", str(vfr), "-f", "null", "-"],
            capture_output=True, text=True, check=True)
        cases.append(("VFR 样本复现旧校验 DTS 误报",
                      "non monotonically increasing dts" in legacy.stderr))
        progress = []
        r = verify_output(vfr, vfr,
                          progress_callback=lambda done, total: progress.append(done))
        cases.append(("VFR 全量解码不误报且进度正常",
                      r.ok and not r.decode_errors and bool(progress)
                      and max(progress) >= r.duration - 0.1))

        # 10. 去帧型 VFR（动漫常见）：相邻帧 DTS 完全相等（重复帧=hold 语义）。
        #     旧校验（passthrough）下 null muxer 直接拒收——2026-12-06 用户
        #     动漫片验证恒败的根因；vfr 模式全帧解码、输出层去重，不误报。
        dup = d / "dup.mkv"
        subprocess.run(
            [ffmpeg(), "-y", "-v", "error", "-f", "lavfi", "-i",
             "testsrc2=size=64x64:rate=25:duration=8", "-vf",
             "settb=1/1000,setpts='floor(N/2)*40'", "-fps_mode", "passthrough",
             "-enc_time_base:v", "1:1000", "-c:v", "libx264",
             "-preset", "ultrafast", str(dup)],
            check=True)
        legacy = subprocess.run(
            [ffmpeg(), "-v", "error", "-i", str(dup), "-fps_mode", "passthrough",
             "-enc_time_base:v", "demux", "-f", "null", "-"],
            capture_output=True, text=True)
        cases.append(("重复 DTS 样本复现旧校验误报",
                      "non monotonically increasing dts" in legacy.stderr))
        progress = []
        r = verify_output(dup, dup,
                          progress_callback=lambda done, total: progress.append(done))
        cases.append(("重复 DTS 全量解码不误报且进度正常",
                      r.ok and not r.decode_errors and bool(progress)
                      and max(progress) >= r.duration - 0.1))

        # 少一帧的片子仍然可解码，时长也在 0.5s 容差内，必须单独检出。
        one_short = _transcode(ntsc_mp4, d / "one_short.mkv", "-vf", "select=gt(n\\,0)",
                               "-fps_mode", "passthrough", "-c:v", "libx264",
                               "-preset", "ultrafast", "-c:a", "copy")
        missing = verify_output(one_short, ntsc_mp4, strict_metadata=True)
        cases.append(("少一帧不能报告归档成功",
                      not missing.ok and any("帧数不一致" in f for f in missing.failures)))

    failed = [name for name, ok in cases if not ok]
    for name, ok in cases:
        print(f"  {'✓' if ok else '✗'} {name}")
    if failed:
        print(f"FAILED: {failed}")
        return 1
    print(f"全部 {len(cases)} 项通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
