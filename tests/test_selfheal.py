"""存档自愈逻辑测试：run_segmented 的段级重试（SVT 8K 升档 / 静默终止）。

monkeypatch archive_job.run_passthrough，无真实编码（GUI/CLI 共用该编排）。"""
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QCoreApplication

APP = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])

from crispframe.codec import CodecSettings
from crispframe.ffutils import StreamInfo, VideoInfo
from crispframe.pipeline import SilentTermination
from crispframe.archive_job import parts_dir
import crispframe.archive_job as aj

SRC = Path("dummy_src.mp4")
OUT = Path("dummy_out.cf.archive-crf30.mkv")
INFO = VideoInfo(SRC, 640, 360, 24.0, 240, 10.0)   # 10s 源 → 默认 1 段
# 真 8K 拒绝的失败文本：SVT 专属行 + ffmpeg 包装行（pipeline 保留 Svt[error] 行）
SVT_8K_ERR = ("Svt[error]: 8k+ resolution support is limited to M5 and faster presets.\n"
              "[libsvtav1 @ x] Error setting encoder parameters: bad parameter (0x80001005)")
# 2026-12-22 用户实证：封面图轨 90000/1 被 SVT 拒绝——包装行与 8K 一字不差
SVT_FPS_ERR = ("直通编码失败:\nSvt[error]: The maximum allowed frame rate is 240 fps\n"
               "[libsvtav1 @ x] Error setting encoder parameters: bad parameter (0x80001005)")

fails = []


def check(name, cond):
    print(f"{'✓' if cond else '✗'} {name}")
    if not cond:
        fails.append(name)


def patch_run(scheduler):
    """scheduler(attempt) -> None(成功) | Exception；记录每次 encode 的 preset。

    同时接管合并步骤（subprocess.run）：重试逻辑单测不需要真编码/真 concat，
    fake 只落一个占位段文件让编排流程走通。"""
    calls = {"presets": [], "stream_args": None, "n": 0, "merge": 0, "merge_cmd": [],
             "merge_cmds": [], "manifest": "", "parts_txt": "", "precheck": 0,
             "grid": 0, "grid_cmd": [], "ranges": [], "audio_args": None, "precheck_cmds": [],
             "stb": []}   # grid*：量时间网格的干跑；ranges：各段 (起点, -t, -itsoffset)；
                          # stb：各段 run_passthrough 收到的 stream_time_base（编码器时基跟随源流时基的视频轨）

    class _R:
        returncode = 0
        stderr = ""

    def fake(info, out_path, encode=None, **kw):
        args = encode.args
        calls["presets"].append(args[args.index("-preset") + 1])
        calls["stream_args"] = list(encode.stream_args or [])
        calls["audio_args"] = list(encode.audio_args or [])
        calls["ranges"].append((kw.get("start"), kw.get("duration"), kw.get("offset"),
                                kw.get("seek"), list(kw.get("trim") or [])))
        calls["stb"].append(list(kw.get("stream_time_base") or []))
        e = scheduler(calls["n"])
        calls["n"] += 1
        if e is not None:
            raise e
        Path(out_path).write_bytes(b"fake-part")

    real_run = aj.subprocess.run

    def fake_run(cmd, *a, **k):
        if cmd and str(cmd[0]).lower().endswith("ffmpeg.exe"):
            if "-debug_ts" in cmd:          # 开工前量编码器时间网格的干跑（多段任务才有）
                calls["grid"] += 1
                calls["grid_cmd"] = list(cmd)
                r = _R()
                r.stderr = calls.get("grid_debug") or ""     # 默认量不到 → 按名义时长切
                return r
            if "concat" in cmd:
                calls["merge"] += 1
                calls["merge_cmd"] = list(cmd)
                calls["merge_cmds"].append(list(cmd))
                # 合并成功后分片目录会被清掉：趁现在把 manifest 与分片清单留一份
                try:
                    calls["manifest"] = (Path(k.get("cwd") or ".") / "manifest.json").read_text(
                        encoding="utf-8")
                    calls["parts_txt"] = (Path(k.get("cwd") or ".") / "parts.txt").read_text(
                        encoding="utf-8")
                except OSError:
                    pass
                if calls.get("merge_fail_once") and calls["merge"] == 1:
                    bad = _R()
                    bad.returncode, bad.stderr = 1, "Stream specifier :a:1 matches no streams"
                    return bad
                return _R()
            if "null" in cmd:                # 转码干跑（合并前从源片转一遍的字幕 / 音轨）
                calls["precheck"] += 1
                calls["precheck_cmds"].append(list(cmd))
                if calls.get("precheck_fail"):
                    bad = _R()
                    bad.returncode, bad.stderr = 1, "Error encoding subtitle"
                    return bad
                return _R()
        return real_run(cmd, *a, **k)

    aj.run_passthrough = fake
    aj.subprocess.run = fake_run
    calls["restore"] = (fake, real_run)
    return calls


def run_one(cs: CodecSettings):
    cs = cs or CodecSettings()          # 与调用方（worker/cli）同款：基线+调参
    logs: list[str] = []
    r = aj.run_segmented(INFO, SRC, OUT, cs, seg_secs=600,
                         log_cb=logs.append)
    return r, logs


def main() -> int:
    orig = aj.run_passthrough
    # 假源片过不了 ffprobe：流布局探测默认给空表（逐流修正的场景里再单独换）
    orig_probe_streams = aj.probe_streams
    aj.probe_streams = lambda p, **k: []
    OUT.unlink(missing_ok=True)
    SRC.write_bytes(b"fake")   # fingerprint 需要 stat 源文件（真实调用方保证存在）

    # 1. 静默终止 → 自动重试本段 → 成功
    calls = patch_run(lambda n: SilentTermination("外部终止") if n == 0 else None)
    r, logs = run_one(None)
    check("静默终止重试后 ok", r == "ok")
    check("共 2 次调用", calls["n"] == 2)
    check("有自动重试日志", any("外部终止" in s and "重试" in s for s in logs))
    OUT.unlink(missing_ok=True)

    # 2. 静默终止 ×2 → fail（分片清理在编排内）
    calls = patch_run(lambda n: SilentTermination("外部终止"))
    r, logs = run_one(None)
    check("两次静默终止 → fail", r == "fail")
    check("只重试一次（2 次调用）", calls["n"] == 2)
    check("报错含人话", any("外部终止" in s for s in logs))
    OUT.unlink(missing_ok=True)

    # 3. SVT 8K 拒绝 → preset 升 5 重试
    calls = patch_run(lambda n: Exception(SVT_8K_ERR) if n == 0 else None)
    r, logs = run_one(None)
    check("SVT 8K 升档重试后 ok", r == "ok")
    check("第二次 preset=5", calls["presets"] == ["4", "5"])
    OUT.unlink(missing_ok=True)

    # 3b. SVT 其他参数拒绝（帧率超限；2026-12-22 封面图轨实证）：包装行与 8K 相同，
    #     但没有 SVT 的 8K 专属行 → 不升档、不重试、不报误导性的 8K 原因
    calls = patch_run(lambda n: RuntimeError(SVT_FPS_ERR))
    r, logs = run_one(None)
    check("SVT 帧率超限 → 不重试（1 次调用）", r == "fail" and calls["n"] == 1)
    check("帧率超限不出现误导性的 8K 升档日志", not any("8K" in s for s in logs))
    OUT.unlink(missing_ok=True)

    # 3c. 流布局 → 逐流修正透传到编码配置（用户实证布局：封面图 copy + tx3g 字幕
    #     剔除出分片、合并时从源片转 srt）
    aj.probe_streams = lambda p, **k: [
        StreamInfo(0, "video", "h264", frozenset({"default"})),
        StreamInfo(1, "audio", "aac", frozenset({"default"})),
        StreamInfo(3, "subtitle", "mov_text", frozenset({"default"})),
        StreamInfo(4, "video", "mjpeg", frozenset({"attached_pic"}))]
    calls = patch_run(lambda n: None)
    r, logs = run_one(None)
    check("逐流修正透传到 EncodeConfig.stream_args",
          r == "ok" and calls["stream_args"] == ["-c:v:1", "copy", "-map", "-0:s:0"])
    check("编码器时基跟随源流时基的只有重编码的主视频轨（copy 的封面图不给）", calls["stb"] == [[0]])
    merge_cmd = calls["merge_cmd"]
    i = merge_cmd.index("-c:s:0")
    check("合并命令从源片（输入 1）取字幕并转 srt，排在 -c copy 之后",
          "-map" in merge_cmd and "1:s:0" in merge_cmd and merge_cmd[i + 1] == "srt"
          and i > merge_cmd.index("copy") and calls["merge"] == 1)
    check("流布局说明行进日志",
          any("封面图" in s for s in logs) and any("转为 srt" in s for s in logs))
    check("逐流计划进了指纹（处理方式一变旧分片就作废）", '"plan": "' in calls["manifest"])
    check("分片清单每段写明名义时长（concat 偏移不再把音轨预滚多算进每段）",
          calls["parts_txt"] == "file 'part0000.mkv'\nduration 10.000000\n")
    check("单段任务不切边界，不跑量网格的干跑", calls["grid"] == 0)
    check("开工前干跑过一次字幕转码", calls["precheck"] == 1)
    OUT.unlink(missing_ok=True)

    # 3e. 字幕转码干跑失败（如位图字幕转文本）→ 开工前就 fail，一次编码都不跑：
    #     否则要等全部段编完才在合并时失败，还得把分片清掉
    aj.probe_streams = lambda p, **k: [
        StreamInfo(0, "video", "h264"), StreamInfo(1, "subtitle", "hdmv_pgs_subtitle")]
    calls = patch_run(lambda n: None)
    calls["precheck_fail"] = True
    r, logs = run_one(CodecSettings(container="mp4", bit_depth=8))
    check("字幕转不了 → 开工前 fail、不编码、不合并",
          r == "fail" and calls["n"] == 0 and calls["merge"] == 0 and calls["precheck"] == 1)
    check("报错点名哪路字幕、带 ffmpeg 原因",
          any("第 1 路字幕" in s and "无法转为 mov_text" in s and "Error encoding subtitle" in s
              for s in logs))
    check("开工前失败不留下分片目录", not parts_dir(SRC, CodecSettings(container="mp4")).exists())
    aj.probe_streams = lambda p, **k: []

    # 3f. 多段任务的分片清单：每段写段长（concat 偏移不再把音轨预滚多算进每段），
    #     不写 inpoint（concat 见 inpoint 要等所有流到位才出包，会丢音频）。
    #     干跑量不到时间网格（调试行格式变了 / 解不出画面）→ 按名义时长切，末段照留一帧余量
    calls = patch_run(lambda n: None)
    logs: list[str] = []
    r = aj.run_segmented(INFO, SRC, OUT, CodecSettings(), seg_secs=4, log_cb=logs.append)
    check("3 段任务 ok", r == "ok" and calls["merge"] == 1)
    check("量不到网格：开工前干跑过一次、有说明、按名义时长切",
          calls["grid"] == 1 and any("量不到源片的编码器时间网格" in s for s in logs)
          and calls["ranges"][0][0] == 0.0 and calls["ranges"][1][0] == 4.0
          and calls["ranges"][2][0] == 8.0 and calls["ranges"][2][2] == 0.0)
    check("量不到网格：前两段 -t = 段长，末段不挂 -t（编到源片结尾）",
          all(abs(calls["ranges"][i][1] - d) < 1e-9 for i, d in enumerate((4.0, 4.0)))
          and calls["ranges"][2][1] is None)
    check("分片清单：每段只写段长，不写 inpoint",
          calls["parts_txt"] == "file 'part0000.mkv'\nduration 4.000000\n"
          "file 'part0001.mkv'\nduration 4.000000\n"
          "file 'part0002.mkv'\nduration 2.000000\n")
    OUT.unlink(missing_ok=True)

    # 3f2. 量到网格（下面照 ffmpeg 9 -debug_ts 的真实行序：音轨转码时音频链的行先出来，
    #      时基是采样率——视频网格/时基只能取 [vf#…] 的行；视频流是毫秒时基）。首帧相位
    #      0.5566 格 → 时间轴平移量化到流时基后的 18ms；头几帧 23/65/107ms 每帧 41.67ms 就近
    #      取整到毫秒 → 4s 之后的第一帧是第 96 帧（源片 4.023s，平移后 4.041s），边界贴在它前 1µs
    GRID_DEBUG = (
        "[af#0:1 @ 000001c4bed5c3c0] filter_raw -> pts:0 pts_time:0 time_base:1/44100\n"
        "[vf#0:0 @ 000001c4bcc949c0] filter_raw -> pts:23 pts_time:0.023 time_base:1/1000\n"
        "[vf#0:0 @ 000001c4bee24940] filter -> pts:0 pts_time:0.0231934 exact:0.556600 time_base:1/24\n"
        "[vf#0:0 @ 000001c4bcc949c0] filter_raw -> pts:65 pts_time:0.065 time_base:1/1000\n"
        "[vf#0:0 @ 000001c4bee24940] filter -> pts:1 pts_time:0.0648599 exact:1.556600 time_base:1/24\n"
        "[vf#0:0 @ 000001c4bcc949c0] filter_raw -> pts:107 pts_time:0.107 time_base:1/1000\n"
        "[vf#0:0 @ 000001c4bee24940] filter -> pts:2 pts_time:0.1065266 exact:2.556600 time_base:1/24\n")

    class _G:
        returncode = 0
        stderr = GRID_DEBUG

    real_grid_run = aj.subprocess.run
    try:
        aj.subprocess.run = lambda *a, **k: _G()
        from crispframe.codec import build_encode_config_kwargs
        from crispframe.pipeline import EncodeConfig
        enc_g = EncodeConfig(**build_encode_config_kwargs(CodecSettings(), map_all=True))
        grid_g = aj._video_grid(SRC, enc_g)
        check("_video_grid 只读视频链的行：(每秒格数, 第 3 帧格位置, 视频流时基一格的秒数)",
              grid_g is not None and grid_g[:3] == (24.0, 2.5566, 0.001))
        check("_video_grid 记下头几帧在视频流时基上的 pts 与两个时基（预测边界旁的帧用）",
              grid_g is not None and grid_g.frames == (23, 65, 107) and grid_g.enc_tb == (1, 24)
              and grid_g.tb == (1, 1000))
        _G.stderr = "[af#0:1 @ 000001c4bed5c3c0] filter_raw -> pts:0 pts_time:0 time_base:1/44100\n"
        check("没有视频链的行 → None（调用方按名义时长切）", aj._video_grid(SRC, enc_g) is None)
    finally:
        aj.subprocess.run = real_grid_run

    calls = patch_run(lambda n: None)
    calls["grid_debug"] = GRID_DEBUG
    logs: list[str] = []
    r = aj.run_segmented(INFO, SRC, OUT, CodecSettings(), seg_secs=4, log_cb=logs.append)
    (s0, d0, o0, _, trim0), (s1, d1, o1, _, trim1), (s2, d2, o2, _, trim2) = calls["ranges"]
    check("量到网格：3 段 ok、干跑一次、不带「量不到」说明",
          r == "ok" and calls["grid"] == 1 and not any("量不到" in s for s in logs))
    check("干跑与正式分段同一套映射（-map 0）、只跑 16 帧、不动时间轴、不带编码器时基（要量的就是默认的 1/帧率 网格）",
          calls["grid_cmd"][calls["grid_cmd"].index("-map") + 1] == "0"
          and calls["grid_cmd"][calls["grid_cmd"].index("-frames:v") + 1] == "16"
          and "-itsoffset" not in calls["grid_cmd"] and "-debug_ts" in calls["grid_cmd"]
          and "-enc_time_base" not in calls["grid_cmd"])
    # 首帧相位 0.5566 格 → 理想平移 (1-0.5566)/24 = 18.475ms；-itsoffset 会被 ffmpeg 量化到
    # 视频流时基（毫秒），这里先自己量化成 18ms，帧落在整格旁哪里才是确定的
    check("各段都带同一个 -itsoffset = 理想平移量量化到流时基（18.475ms → 18ms）",
          abs(o0 - 0.018) < 1e-12 and o1 == o0 and o2 == o0)
    check("边界贴着下一段首帧（4.041s / 8.041s 的帧，切点在它前 1µs；没有流拷贝的流要照顾就不让）、"
          "相邻段首尾相接",
          abs(s1 - 4.040999) < 1e-9 and abs(s2 - 8.040999) < 1e-9
          and abs(s1 + d1 - s2) < 1e-9 and abs(d0 - s1) < 1e-9)
    check("末段不挂 -t（编到源片结尾；源片时长与末帧位置常常对不上，挂了就裁片尾）", d2 is None)
    check("分片清单时长 = 各段段长（含平移后的末段，不含余量）",
          calls["parts_txt"] == f"file 'part0000.mkv'\nduration {d0:.6f}\n"
          f"file 'part0001.mkv'\nduration {d1:.6f}\n"
          f"file 'part0002.mkv'\nduration {INFO.duration + o0 - s2:.6f}\n")
    check("流布局探测不到时基 → 段尾不挂 trim（退回只靠 -t），编码器时基仍跟随主视频轨（第 0 路）",
          trim0 == [] and trim1 == [] and trim2 == [] and calls["stb"] == [[0], [0], [0]])
    OUT.unlink(missing_ok=True)

    # 3f3. 量到网格 + 知道各路流时基（视频 1/1000、音频 1/44100，公共周期 1/100 秒）：
    #      非末段的视频链挂 trim=end_pts（阈值 = 下一段起点取整到视频时基，微秒值与寻址点
    #      相减后再取整），寻址点取公共周期的整数倍且在本段起点之前
    aj.probe_streams = lambda p, **k: [
        StreamInfo(0, "video", "h264", frozenset({"default"}), (1, 1000)),
        StreamInfo(1, "audio", "aac", frozenset({"default"}), (1, 44100))]
    try:
        calls = patch_run(lambda n: None)
        calls["grid_debug"] = GRID_DEBUG
        info_long = VideoInfo(SRC, 640, 360, 24.0, 960, 40.0)
        r = aj.run_segmented(info_long, SRC, OUT, CodecSettings(), seg_secs=12, log_cb=lambda m: None)
        rg = calls["ranges"]
        check("3f3 四段任务 ok", r == "ok" and len(rg) == 4)
        check("3f3 寻址点：15s 内的分段从头读（寻址点 0）、其余都是公共周期（0.01s）的整数倍、都在本段起点之前",
              all(0 <= rg[i][3] < rg[i][0]
                  and abs(rg[i][3] / 0.01 - round(rg[i][3] / 0.01)) < 1e-6
                  for i in (1, 2, 3)) and rg[2][3] > 0 and rg[3][3] > 0)
        check("3f3 非末段挂 trim=end_pts、末段不挂",
              [len(x[4]) for x in rg] == [1, 1, 1, 0] and all(x[4][0][0] == 0 for x in rg[:3]))
        check("3f3 trim 阈值 = (下一段起点 − 寻址点) 取整到视频时基",
              all(rg[i][4][0][1] == aj._ticks(round(rg[i + 1][0] * 1e6) - round(rg[i][3] * 1e6), (1, 1000))
                  for i in range(3)))
        check("3f3 每段都把编码器时基设成源流时基（重编码的视频轨 0）", calls["stb"] == [[0]] * 4)

        # 3f4. 音轨转码模式：成品音轨在合并时直接从源片整条转码（-map 1:a:0），分片里的音轨
        #      只是流拷贝。流拷贝的分片个个带着源片的 CodecDelay，解复用器给每个分片首包挂
        #      「跳过 1024 采样」——在合并里重编分片那份每个段边界少一帧（2026-12-23 实测）
        cs_a = CodecSettings(audio_mode="aac")
        calls = patch_run(lambda n: None)
        calls["grid_debug"] = GRID_DEBUG
        r = aj.run_segmented(info_long, SRC, OUT, cs_a, seg_secs=12, log_cb=lambda m: None)
        m_a = calls["merge_cmd"]
        check("3f4 音轨转码：任务 ok、分片里的音轨原样拷贝",
              r == "ok" and calls["audio_args"] == ["-c:a", "copy"])
        check("3f4 音轨转码：开工前先干跑一遍音轨转码（合并时才转，解不了/编不了要现在就知道）",
              any("-c:a" in c and c[c.index("-c:a") + 1] == "aac" for c in calls["precheck_cmds"]))
        check("3f4 音轨转码：合并时按源片顺序逐流映射，音轨取自源片（1:a:0）、整条 aac",
              len(calls["merge_cmds"]) == 1 and m_a[m_a.index("-map") + 1::2][:2] == ["0:v:0", "1:a:0"]
              and "0:a:0" not in m_a and m_a[m_a.index("-c:a") + 1] == "aac")
        # 退回通用合并：第一次合并失败后第二次命令是通用的 -map 0，音轨仍然从源片取
        calls = patch_run(lambda n: None)
        calls["grid_debug"] = GRID_DEBUG
        calls["merge_fail_once"] = True
        r = aj.run_segmented(info_long, SRC, OUT, cs_a, seg_secs=12, log_cb=lambda m: None)
        g_a = calls["merge_cmds"][-1]
        check("3f4 音轨转码：退回通用合并时音轨仍从源片取（-map -0:a + -map 1:a + aac）",
              r == "ok" and len(calls["merge_cmds"]) == 2 and "-0:a" in g_a and "1:a" in g_a
              and g_a[g_a.index("-c:a") + 1] == "aac")
        # 源音轨放不进分片容器：分片里转码（audio_in_parts），合并时取分片那份原样拷贝
        calls = patch_run(lambda n: Exception("Could not find tag for codec x in stream #1, codec not currently supported in container matroska") if n == 0 else None)
        calls["grid_debug"] = GRID_DEBUG
        logs_a: list[str] = []
        r = aj.run_segmented(info_long, SRC, OUT, cs_a, seg_secs=12, log_cb=logs_a.append)
        m_b = calls["merge_cmd"]
        check("3f4 源音轨放不进分片：第一次分片失败后退回在分片里转码（有说明）、分片音轨 aac",
              r == "ok" and calls["n"] == 5 and calls["audio_args"][:2] == ["-c:a", "aac"]
              and any("改为在分片里转码" in s for s in logs_a))
        check("3f4 源音轨放不进分片：合并时音轨取分片那份（0:a:0）、原样拷贝",
              "0:a:0" in m_b and "1:a:" not in " ".join(m_b) and m_b[m_b.index("-c:a") + 1] == "copy")
        calls = patch_run(lambda n: None)
        calls["grid_debug"] = GRID_DEBUG
        calls["precheck_fail"] = True
        logs_p: list[str] = []
        r = aj.run_segmented(info_long, SRC, OUT, cs_a, seg_secs=12, log_cb=logs_p.append)
        check("3f4 音轨转码干跑失败 → 开工前 fail、一段都不编、不合并",
              r == "fail" and calls["n"] == 0 and calls["merge"] == 0
              and any("音轨无法解码" in s for s in logs_p))
    finally:
        aj.probe_streams = lambda p, **k: []
    OUT.unlink(missing_ok=True)

    # 3g. 成品布局参数（逐流映射 / 封面附件 / 处置位）被 ffmpeg 拒了：不该让几小时的
    #     分片陪葬——去掉布局参数再合并一次，退回通用合并
    aj.probe_streams = lambda p, **k: [
        StreamInfo(0, "video", "h264", frozenset({"default"})),
        StreamInfo(1, "audio", "aac", frozenset({"default"})),
        StreamInfo(3, "subtitle", "mov_text", frozenset({"default"})),
        StreamInfo(4, "video", "mjpeg", frozenset({"attached_pic"}))]
    real_extract = aj._extract_cover
    try:
        aj._extract_cover = lambda src, n, img: bool(img.write_bytes(b"jpg")) or True
        calls = patch_run(lambda n: None)
        calls["merge_fail_once"] = True
        r, logs = run_one(None)
        first, last = calls["merge_cmds"][0], calls["merge_cmds"][-1]
        check("布局合并失败 → 退回通用合并后 ok（合并共 2 次）",
              r == "ok" and calls["merge"] == 2)
        check("第一次合并带布局参数（逐流映射 + 封面附件 + 处置位）",
              "-attach" in first and "0:v:0" in first and "-disposition:a:0" in first)
        check("退回后的合并命令 = 通用 -map 0 + 挂回字幕，不带布局参数",
              last[last.index("-map") + 1] == "0" and "1:s:0" in last and "-c:s:0" in last
              and "-attach" not in last and not any(a.startswith("-disposition") for a in last))
        check("退回有日志、点名 ffmpeg 的原因",
              any("改用通用合并" in s and "matches no streams" in s for s in logs))
        OUT.unlink(missing_ok=True)

        # 3h. 封面图原样抽不出来：整单退回通用合并，封面按视频轨保留（不失败）
        aj._extract_cover = lambda src, n, img: False
        calls = patch_run(lambda n: None)
        r, logs = run_one(None)
        check("封面抽不出来 → 退回通用合并 ok、封面按视频轨保留",
              r == "ok" and calls["merge"] == 1 and "-attach" not in calls["merge_cmd"]
              and any("封面" in s and "视频轨" in s for s in logs))
        OUT.unlink(missing_ok=True)
    finally:
        aj._extract_cover = real_extract
    aj.probe_streams = lambda p, **k: []

    # 3i. 计划为空（流布局探测失败）时首次合并就是通用命令：失败不再原样重跑一遍
    calls = patch_run(lambda n: None)
    calls["merge_fail_once"] = True
    r, logs = run_one(None)
    check("空计划的合并失败：不重复重跑、直接 fail",
          r == "fail" and calls["merge"] == 1 and not any("改用通用合并" in s for s in logs))
    OUT.unlink(missing_ok=True)

    # 3d. 流布局探测失败 → 退回通用策略，照常编码（增强路径不该挡住存档）
    def probe_boom(p, **k):
        raise ValueError("暂时无法读取视频流（已重试）")

    aj.probe_streams = probe_boom
    calls = patch_run(lambda n: None)
    r, logs = run_one(None)
    check("流布局探测失败 → 按通用策略照常编码",
          r == "ok" and calls["n"] == 1 and calls["stream_args"] == []
          and calls["merge_cmd"][calls["merge_cmd"].index("-map") + 1] == "0")
    check("探测失败有日志", any("流布局探测失败" in s for s in logs))
    check("无修正时指纹不带 plan 键（与旧版分片通用）", '"plan"' not in calls["manifest"])
    OUT.unlink(missing_ok=True)
    aj.probe_streams = lambda p, **k: []

    # 4. 其他错误 → 不重试
    calls = patch_run(lambda n: RuntimeError("磁盘满了"))
    r, logs = run_one(None)
    check("其他错误不重试", r == "fail" and calls["n"] == 1)
    OUT.unlink(missing_ok=True)

    # 5. 暂停分支：编码中 terminate（GUI pause 按钮 → proc.terminate →
    #    SilentTermination）+ pause_check → 残段丢、不重试、直接 pause
    calls = patch_run(lambda n: SilentTermination("外部终止"))
    state = {"go": False}

    def pause_during_encode():
        return state["go"]

    def log_pause_watch(m: str):
        if "段 1/1" in m:      # 编码开始后（GUI 时间线：用户此刻点暂停）
            state["go"] = True

    logs = []
    r = aj.run_segmented(INFO, SRC, OUT, CodecSettings(), seg_secs=600,
                         pause_check=pause_during_encode,
                         log_cb=log_pause_watch)
    check("terminate 暂停分支（不重试直接 pause）",
          r == "pause" and calls["n"] == 1)
    check("暂停分支残段已删（不冒充完成段）", not any("part0000" in m and "完成" in m
                                                for m in logs))
    OUT.unlink(missing_ok=True)
    # 暂停路径按设计保留分片目录——测试收尾自己清，防仓库根遗留
    shutil.rmtree(parts_dir(SRC, CodecSettings()), ignore_errors=True)

    # 6/7. 验证未过 / 放弃验证 → 成品保留（2026-12-06 用户定版：校验误报
    #      不该销毁已编码成品）、分片清理（内容已合并进成品）。monkeypatch
    #      archive_page 层：run_segmented 直回 ok（落占位成品）、verify_output
    #      注入失败/取消结论。
    import archive_page as ap
    from archive_page import ArchiveWorker
    from crispframe.verify import VerifyResult

    worker_out = Path("dummy_src.cf.archive-crf30.mkv")
    worker_pd = parts_dir(SRC, CodecSettings())
    saved = (ap.run_segmented, ap.verify_output, ap.probe_stream_meta)
    try:
        ap.run_segmented = lambda *a, **k: (
            worker_out.write_bytes(b"fake-product"), "ok")[1]
        ap.probe_stream_meta = lambda p: {"pix_fmt": "yuv420p"}
        worker_pd.mkdir(parents=True, exist_ok=True)
        (worker_pd / "part0000.mkv").write_bytes(b"x")

        def fail_verify(*a, **k):
            r = VerifyResult()
            r.fail("✗ 解码错误 11388 行")
            return r

        ap.verify_output = fail_verify
        w = ArchiveWorker([(SRC, INFO)], 30, "matroska")
        done: list[tuple[bool, str]] = []
        w.fileDone.connect(lambda name, ok, msg: done.append((ok, msg)))
        ok_one = w._process_one(SRC, INFO)
        check("验证未过：返回失败", ok_one is False)
        check("验证未过：成品保留", worker_out.exists())
        check("验证未过：分片已清理（内容已合并）", not worker_pd.exists())
        check("验证未过：消息注明成品保留",
              done and "成品已保留" in done[0][1])
        worker_out.unlink(missing_ok=True)

        def cancel_verify(*a, **k):
            r = VerifyResult()
            r.canceled = True
            r.fail("✗ 验证被用户取消")
            return r

        ap.verify_output = cancel_verify
        worker_pd.mkdir(parents=True, exist_ok=True)
        w2 = ArchiveWorker([(SRC, INFO)], 30, "matroska")
        done2: list[tuple[bool, str]] = []
        w2.fileDone.connect(lambda name, ok, msg: done2.append((ok, msg)))
        w2._process_one(SRC, INFO)
        check("放弃验证：成品保留", worker_out.exists())
        check("放弃验证：分片已清理", not worker_pd.exists())
        check("放弃验证：消息注明成品保留",
              done2 and "成品已保留" in done2[0][1])
        worker_out.unlink(missing_ok=True)
    finally:
        ap.run_segmented, ap.verify_output, ap.probe_stream_meta = saved
        worker_out.unlink(missing_ok=True)
        shutil.rmtree(worker_pd, ignore_errors=True)

    fake, real_run = calls["restore"]
    aj.run_passthrough = orig
    aj.probe_streams = orig_probe_streams
    aj.subprocess.run = real_run
    SRC.unlink(missing_ok=True)
    print()
    print("全部通过" if not fails else f"失败 {len(fails)} 项: {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
