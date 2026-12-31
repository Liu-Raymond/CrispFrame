"""全流映射的逐流编码修正（2026-12-22 用户实证的存档失败：带封面图 + tx3g 字幕的 MP4）。

`-map 0` 时 `-c:v libsvtav1` / `-c:s copy` 对同类所有流生效：封面图（attached_pic，
帧率是封装随手给的 90000/1）被当视频送进 SVT-AV1 → 240fps 上限拒绝；tx3g 字幕
MKV 不收。修法 = 只有主视频轨重编：封面图原样 copy（真第二路视频仍重编——copy 在
输出侧 -ss 之后要等关键帧才出包，会丢帧）；要换编码的字幕流不进分片、合并时直接
从源片转码挂回（输出侧 -ss 对重编码的字幕不平移时间戳，进了分段就会把段时长与
concat 偏移带歪——MKV srt → MP4 既有路径字幕错位同此）。合并层遇到负起点（AAC
预滚外露）的分片会整体平移，挂回的字幕按量补齐；分片清单写明名义时长，concat
不再把预滚多算进每段偏移（既有 bug：每个段边界画面/声音各空出预滚那么长），并按
相邻分片的时间基准差微调（VFR 源段首落进画面空洞的段不再整体提前）。成品布局跟
源片对齐：处置位逐路写回（concat 不传递处置位）、挂回的字幕放回源片位置、MKV 目标
的封面转成 Matroska 封面附件（一路单帧视频轨再存档到第三代会失败）。

A. 纯逻辑：stream_overrides / subtitle_transcode_target（无 ffmpeg）
B. 命令行：段编码的逐流参数排在通用参数之后（run_passthrough 实际拼出的命令）
C. 真 ffmpeg：合成"主视频 + 音轨 + tx3g 字幕 + 封面图"MP4（用户实证布局）→ MKV
   分段存档（含 -ss 寻址段）→ 合并 → 严格验证 → 流布局/封面附件/边界连续性/
   字幕对齐/处置位/合并命令/片尾 → 再存档两代（封面附件往返稳定）
D. 真 ffmpeg：MKV 源 srt 字幕 → MP4（mov_text 重编码）分段存档——既有 bug 回归
E. 真 ffmpeg：MKV 源 srt+ass 字幕 → MKV（原样 copy，仍随分片走）分段存档
F. 真 ffmpeg：C 的夹具 → MP4 目标（封面轨处置位写回；mov muxer 不写空封面轨）
G. 真 ffmpeg：VFR 源（每 2 秒丢 1 秒画面）→ MKV 分段存档，帧/音频包不丢、各段
   偏移一致（不写 inpoint——concat 见 inpoint 要等所有流到位才出包，会丢音频）
H. 真 ffmpeg：多音轨 + 多字幕的 MKV 源（default/forced 标记各不相同）→ MKV，
   成品处置位与源片逐路一致（修前 ffmpeg 把每类第一路标 default）
I. 真 ffmpeg：混合字幕（一路转码挂回、一路原样 copy，白盒模拟）→ MKV，挂回的放回
   源片位置、留在分片里的字幕序号不被挤占
J. 真 ffmpeg：带字体附件 + Matroska 封面附件的 MKV 源 → MKV，封面附件序号排在字体
   之后、一次合并成功，字体与封面都原样
D2. 真 ffmpeg：start_time = 5 的 MKV 源 + 挂回字幕 → MP4，时长按内容算（不多切空段、
   验证不误报）、字幕跟画面走、片尾完整
K. 真 ffmpeg：起点为正的 MPEG-TS（1.4s / 小时级）与整体平移的 MP4 → MKV，时长不被
   多减、成品帧数与音频包数都 = 源片（不丢片尾、不丢边界帧）、边界处画面连续
L. 段边界落在 ffmpeg 能精确切开的时刻：L1 仿真（段首 -ss 的值取整到流时基、段尾按编码器时基
   比段内时间卡 -t——编码器时基 = 源流时基时帧时间戳不取整、取默认 1/帧率 时就近取整到整格、
   流拷贝的流同样先取整——各种帧率 × 首帧相位 × 流时基 × 慢漂下每帧恰好属于一段；去掉段尾
   trim 就出事；编码器时基取 1/帧率 时慢漂源在段边界丢帧 = 2026-12-31 的实证 bug）；L2 真
   ffmpeg 多帧率 / 容器 / 相位 → 帧数与音频包数对齐、边界处画面与声音连续；L3 音轨转码 =
   分片拷贝、合并时整条一次编（修前每个段边界约 30ms 编码器预热静音并逐段推后）；L4 粗时基
   （一帧 = 整数个流时基格的 MP4 / AVI / MKV）；L5 真 ffmpeg：头几帧在网格上、之后时间戳
   慢漂的源（4K60 录屏实证）→ 帧数 = 源片，编码器时基取默认值时就少一帧
"""
import json
import math
import re
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import crispframe.archive_job as aj
from crispframe import codec as codec_mod
from crispframe.archive_job import parts_dir, run_segmented
from crispframe.codec import (CodecSettings, CoverFile, StreamPlan, build_encode_config_kwargs,
                              stream_overrides, subtitle_transcode_target)
from crispframe.ffutils import (SUBPROC_FLAGS, StreamInfo, content_duration, ffmpeg, ffprobe,
                                probe, probe_streams)
from crispframe.pipeline import EncodeConfig, encode_cmd, run_passthrough

TMP = Path("tmp")
SRT = TMP / "streamtest_sub.srt"
ASS = TMP / "streamtest_sub.ass"
SRC = TMP / "streamtest_src.mp4"          # C/F：封面图 + tx3g
SRC_MKV_SRT = TMP / "streamtest_src_srt.mkv"   # D/E：srt（+ass）
SRC_VFR = TMP / "streamtest_src_vfr.mp4"       # G：VFR
SRC_MULTI = TMP / "streamtest_src_multi.mkv"   # H：双音轨 + 双字幕
SRC_FONTS = TMP / "streamtest_src_fonts.mkv"   # J：字体附件 + Matroska 封面附件
FONT = TMP / "streamtest_font.ttf"
SRC_COVER = TMP / "streamtest_src_cover.jpg"
SRC_MKV_TS = TMP / "streamtest_src_ts.mkv"     # D2：start_time = 5 的 MKV 源
SRC_TS = TMP / "streamtest_src.ts"             # K：MPEG-TS（muxer 默认起点 1.4s）
SRC_TS_BCAST = TMP / "streamtest_src_bcast.ts"  # K：广播录制式起点（1 小时）
SRC_MP4_SHIFT = TMP / "streamtest_src_shift.mp4"  # K：整体平移 5s 的 MP4
OUT = TMP / "streamtest_out.cf.archive-crf30.mkv"
OUT_GEN = [TMP / f"streamtest_gen{g}.cf.archive-crf30.mkv" for g in (2, 3)]   # C5：成品的成品
SEG = 5
FPS = 24
EVENTS = [(1.0, 2.0), (6.0, 3.0), (11.0, 0.5)]   # 三段各一条，避开 5s 边界；都是整帧时刻
fails = []


def check(name, cond):
    print(f"{'✓' if cond else '✗'} {name}", flush=True)
    if not cond:
        fails.append(name)


def make_cs(container: str = "matroska") -> CodecSettings:
    cs = CodecSettings()
    cs.crf, cs.container, cs.bit_depth = 30, container, 8
    return cs


def V(index=0, codec="h264", cover=False, dispo=None):
    """dispo 默认：普通视频轨带 default，封面不带（真实文件如此）；要别的显式给。"""
    if dispo is None:
        dispo = () if cover else ("default",)
    return StreamInfo(index, "video", codec,
                      frozenset({*dispo, *(("attached_pic",) if cover else ())}))


def A(index=0, codec="aac", dispo=("default",)):
    return StreamInfo(index, "audio", codec, frozenset(dispo))


def S(index=0, codec="mov_text", dispo=("default",)):
    return StreamInfo(index, "subtitle", codec, frozenset(dispo))


def D(index=0, codec="tmcd"):
    return StreamInfo(index, "data", codec, frozenset())


def T(index=0, codec="true_type"):
    return StreamInfo(index, "attachment", codec, frozenset())


def plan(streams, cs):
    """(段编码参数, 合并参数, 说明行)。"""
    p = stream_overrides(streams, cs)
    return p.seg_args, p.merge_args, p.notes


def _num(s: str) -> float:
    try:
        return float(s)
    except ValueError:
        return -1.0


def _packets(path: Path, spec: str) -> list[tuple[float, float, int]]:
    """某路流的包 [(pts_time, duration_time, size)]（没给时间戳的记 -1，如 MP4 里的封面）。"""
    out = subprocess.run(
        [ffprobe(), "-v", "error", "-select_streams", spec, "-show_entries",
         "packet=pts_time,duration_time,size", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True).stdout
    rows = []
    for line in out.splitlines():
        pts, dur, size = line.split(",")[:3]
        if size.strip():
            rows.append((_num(pts), _num(dur), int(size)))
    return rows


def _pts(path: Path, spec: str) -> list[float]:
    """某路流按时间排好的 pts 列表。"""
    return sorted(r[0] for r in _packets(path, spec) if r[0] >= 0)


def _max_gap(path: Path, spec: str) -> tuple[float, float]:
    """相邻包间隙的最大值 (正=最大空洞, 负=最大重叠)：pts[i+1] - (pts[i] + dur[i])。"""
    rows = [r for r in _packets(path, spec) if r[0] >= 0]
    gaps = [b[0] - (a[0] + a[1]) for a, b in zip(rows, rows[1:])]
    return (max(gaps, default=0.0), min(gaps, default=0.0))


def _llrint(x: float) -> int:
    """C 的 llrint：就近取整，半格远离零（ffmpeg 给编码器送帧前的取整）。"""
    return math.floor(x + 0.5) if x >= 0 else math.ceil(x - 0.5)


def _sim_owners(cuts: list[float], shift: float, fr: float, pos, tb,
                probes=None, trim_end: bool = True, enc_tb: str = "stream") -> list[tuple[int, int, list[int]]]:
    """按 ffmpeg 9 的分段判定做仿真：每条边界前后各 3 帧，各自被哪些段留下。

    pos(j) = 帧 j 在 -itsoffset 平移后时间轴上的原始格位置（已按流时基量化；1 格 = 1/fr 秒），
    tb = 流时基 (分子, 分母)；None = 量不到（位置不量化、-ss/-t 的值也不取整）。cuts = 各边界
    秒数（微秒精度）。段 i 的起点 S_i = cuts[i-1]（段 0 为 0），末段不挂 -t：
    - 段首（trim_out）：-ss 的值先取整到流时基，帧的原始位置 ≥ 它才要；
    - trim_out 的时长：-t 的微秒值取整到流时基，原始位置 − 本段首帧原始位置 < 它；
    - 段尾（-t）：段内时间 ≥ 段长（微秒；encode_cmd 把段长写成 6 位小数）即停。enc_tb="stream"
      （2026-12-31 起：编码器时基 = 源流时基）时帧时间戳不取整，段内时间 = 原始位置 − 本段
      段首阈值（-ss 的值取整到流时基后从每帧减掉）；enc_tb="grid"（之前的默认 1/帧率）时帧
      位置与本段起点各自就近取整到整格再相减——离切点不到半格的帧取整后到了界上，被本段
      丢掉，下一段又嫌它早；
    - 非末段视频链上的 trim=end_pts（trim_end）：原始位置 ≥ 下一段的段首阈值就不留在本段。
    比较全用整数格 / 分数算（ffmpeg 是整数比较；浮点噪声会把恰好落在阈值上的帧判到另一边）。
    返回 [(边界序号 k, 帧号 j, [留下它的段号…])]；一帧应当恰好被一段留下。"""
    fr_q = Fraction(fr).limit_denominator(10 ** 6)          # 每秒多少格
    quantum = Fraction(tb[0], tb[1]) if tb and tb[0] > 0 else None   # 流时基一格的秒数
    per_tick = fr_q * quantum if quantum is not None else Fraction(1)   # 一格流时基 = 多少格（帧）

    def ticks(x: float):                           # 格位置 → 流时基整数格（同 ffmpeg 的 av_rescale_q）
        return _llrint(Fraction(x) / per_tick) if quantum is not None else Fraction(x)

    def us(x) -> Fraction:                         # 格位置 → 微秒（精确）
        return Fraction(x) * 10 ** 6 / fr_q

    bounds = [0.0, *(c * fr for c in cuts)]       # 各段起点（格）
    thresh = [ticks(b) for b in bounds]            # 段首阈值：-ss 的值取整到流时基（整数格）
    rec_us = [round((c - p) * 1e6) for p, c in zip([0.0, *cuts], cuts)]   # 各非末段 -t（微秒）
    dur = [ticks(Fraction(r, 10 ** 6) * fr_q) for r in rec_us]   # trim_out 的时长：-t 取整到流时基

    def first(i: int) -> int:                     # 段 i 的首帧帧号（原始位置 ≥ 段首阈值）
        j = max(0, math.floor((thresh[i] - ticks(pos(0))) * per_tick) - 2)
        while ticks(pos(j)) < thresh[i]:
            j += 1
        return j

    out = []
    for k, _ in enumerate(cuts, start=1):
        if probes is not None and k not in probes:
            continue
        n = first(k)
        for j in range(n - 3, n + 4):
            w = ticks(pos(j))
            owners = []
            for i in (k - 1, k):
                if i and w < thresh[i]:
                    continue                                   # 段首：-ss
                if i == len(cuts):                             # 末段：只卡段首
                    owners.append(i)
                    continue
                if trim_end and w >= thresh[i + 1]:
                    continue                                   # 段尾：视频链 trim=end_pts
                if w - ticks(pos(first(i))) >= dur[i]:      # 两边同为流时基格
                    continue                                   # trim_out 的时长
                if enc_tb == "stream":
                    inner = (w - thresh[i]) * per_tick         # 段内时间（格）
                else:
                    inner = _llrint(w * per_tick) - _llrint(bounds[i])
                if us(inner) >= rec_us[i]:
                    continue                                   # 段尾：-t
                owners.append(i)
            out.append((k, j, owners))
    return out


def _audio_gaps(path: Path) -> list[float]:
    """成品音轨相邻包的时间间隔（秒，按时间排好）。"""
    a = _pts(path, "a:0")
    return [y - x for x, y in zip(a, a[1:])]


def _rms_windows(path: Path, win: float = 0.005) -> list[tuple[float, float]]:
    """把第一路音轨解码成 44.1k 单声道 PCM，按 win 秒开窗算 RMS（响度）——查静音空洞。"""
    from array import array
    raw = subprocess.run(
        [ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path),
         "-map", "0:a:0", "-ac", "1", "-ar", "44100", "-f", "s16le", "-"],
        capture_output=True, **SUBPROC_FLAGS).stdout
    pcm = array("h")
    pcm.frombytes(raw[: len(raw) // 2 * 2])
    n = int(44100 * win)
    return [(i * win, math.sqrt(sum(s * s for s in pcm[i * n:(i + 1) * n]) / n))
            for i in range(len(pcm) // n)]


def _dispositions(path: Path) -> list[tuple[str, str, int, int, int]]:
    """各流的 (类型, 编码, default, attached_pic, forced)。"""
    out = subprocess.run(
        [ffprobe(), "-v", "error", "-show_entries",
         "stream=codec_type,codec_name:stream_disposition=default,attached_pic,forced",
         "-of", "json", str(path)], capture_output=True, text=True).stdout
    return [(s["codec_type"], s.get("codec_name", ""),      # 数据流可能没有编码名（实测 MP4 的 tmcd 轨）
             int((d := (s.get("disposition") or {})).get("default", 0)),
             int(d.get("attached_pic", 0)), int(d.get("forced", 0)))
            for s in json.loads(out)["streams"]]


def _packet_bytes(path: Path, spec: str) -> bytes:
    """某路流第一个包的字节（ffprobe -show_data 的十六进制导出）。ffmpeg 9 的格式：
    `00000000: ffd8 ffe0 0010 …  ......JFIF`——地址不带 0x、双字节成组、两个以上空格之后
    是 ASCII 列。调用方必须核对长度（解析失配时返回空字节，空对空恒真）。"""
    out = subprocess.run(
        [ffprobe(), "-v", "error", "-select_streams", spec, "-show_packets", "-show_data",
         "-of", "default", str(path)], capture_output=True, text=True).stdout
    data = bytearray()
    for line in out.splitlines():
        m = re.match(r"^[0-9a-f]{8}: (\S.*)$", line)
        if m:
            data += bytes.fromhex(re.split(r"\s{2,}", m.group(1))[0].replace(" ", ""))
    return bytes(data)


def _attachment_tags(path: Path) -> dict[str, str]:
    """各附件的 mimetype，按文件名索引（带 filename 标签的流就是 Matroska 附件；视频轨没有）。"""
    out = subprocess.run(
        [ffprobe(), "-v", "error", "-show_entries", "stream=codec_type:stream_tags=filename,mimetype",
         "-of", "json", str(path)], capture_output=True, text=True, encoding="utf-8",
         errors="replace").stdout
    return {tags["filename"]: tags.get("mimetype")
            for s in json.loads(out)["streams"] for tags in [s.get("tags") or {}]
            if tags.get("filename")}


def _cover_is_attachment(path: Path) -> bool:
    """封面是 Matroska 的 JPEG 附件（cover.jpg）。"""
    return _attachment_tags(path).get("cover.jpg") == "image/jpeg"


def _same_times(rows, expected, tol: float) -> bool:
    """[(pts, duration)] 与期望逐项对上（容差 tol 秒）。"""
    return (len(rows) == len(expected)
            and all(abs(p - ep) <= tol and abs(d - ed) <= tol
                    for (p, d, _), (ep, ed) in zip(rows, expected)))


def _subtitle_aligned(out: Path, lead: float, nonempty_only: bool, spec: str = "s") -> bool:
    """每条字幕事件都对得上"同一源片时刻的那一帧"：事件时刻（整帧时刻）±2ms 内必须有
    画面帧。不能用"离最近一帧 ≤ 半帧"——CFR 网格上任意时刻都满足，恒真（Reviewer
    突变实验：去掉 duration 后字幕比画面早 38ms 它照样过）。nonempty_only：mov_text
    会保留 srt 解码器补的空清屏事件（2 字节），不算在内。"""
    subs = [r for r in _packets(out, spec) if r[2] > 2] if nonempty_only else _packets(out, spec)
    video = _pts(out, "v:0")
    if not _same_times(subs, [(t + lead, d) for t, d in EVENTS], tol=0.005):
        return False
    return all(any(abs(p - (t + lead)) <= 0.002 for p in video) for t, _ in EVENTS)


def _verify(name: str, out: Path, src: Path) -> None:
    from crispframe.verify import verify_output
    vr = verify_output(out, src, strict_metadata=True)
    for line in vr.lines + vr.failures:
        print("   ", line)
    check(name, vr.ok)


def _boundary_report(out: Path, spec_v: str = "v:0") -> bool:
    """段边界严丝合缝：视频/音频相邻包间隙不超过 3ms（MKV 毫秒取整 + MP4 时基），无重叠。"""
    hole_v, over_v = _max_gap(out, spec_v)
    hole_a, over_a = _max_gap(out, "a:0")
    print(f"    边界间隙 视频 max={hole_v * 1000:.1f}ms min={over_v * 1000:.1f}ms / "
          f"音频 max={hole_a * 1000:.1f}ms min={over_a * 1000:.1f}ms")
    return hole_v <= 0.003 and over_v >= -0.003 and hole_a <= 0.003 and over_a >= -0.003


def _run_capturing_merge(src: Path, out: Path, cs: CodecSettings, **kw):
    """run_segmented 的同时抓下合并命令与分片清单（合并成功后分片目录会被清掉）。"""
    seen: dict = {"cmd": [], "parts_txt": ""}
    real_run = aj.subprocess.run

    def capture_run(cmd, *a, **k):
        if cmd and "concat" in cmd:
            seen["cmd"] = list(cmd)
            seen["parts_txt"] = (Path(k.get("cwd") or ".") / "parts.txt").read_text(
                encoding="utf-8")
        return real_run(cmd, *a, **k)

    aj.subprocess.run = capture_run
    try:
        r = run_segmented(probe(src), src, out, cs, log_cb=lambda m: None, **kw)
    finally:
        aj.subprocess.run = real_run
    return r, seen["cmd"], seen["parts_txt"]


def main() -> int:
    # ================= A. 纯逻辑 =================
    check("A1 单视频 + 音轨：无逐流修正", plan([V(), A()], make_cs()) == ([], [], []))
    check("A1 成品每一路都写回处置位（类型内序号）",
          stream_overrides([V(), A()], make_cs()).dispositions
          == [("-disposition:v:0", "default"), ("-disposition:a:0", "default")])
    p = stream_overrides([V(), A(), V(4, "mjpeg", cover=True)], make_cs())
    check("A2 封面图：第二路视频 copy", p.seg_args == ["-c:v:1", "copy"])
    check("A2 MKV 目标：封面转附件——从轨道里摘出去、不带处置位",
          p.merge_maps == ["-map", "0", "-map", "-0:v:1"] and p.merge_args == []
          and [d[0] for d in p.dispositions] == ["-disposition:v:0", "-disposition:a:0"])
    check("A2 封面附件：类型内序号 / 图片扩展名 / MIME",
          p.cover_files == [CoverFile(1, "mjpeg", "jpg", "image/jpeg")])
    check("A2 封面图：说明行点名封面、流号与附件",
          len(p.notes) == 1 and "封面图" in p.notes[0] and "流 #4" in p.notes[0]
          and "封面附件" in p.notes[0])
    p = stream_overrides([V(), V(1, "hevc"), V(2, "png", cover=True)], make_cs())
    check("A3 真第二路视频不 copy（仍走通用重编——copy 会等关键帧丢帧），只有封面 copy",
          p.seg_args == ["-c:v:2", "copy"] and p.merge_args == []
          and p.cover_files == [CoverFile(2, "png", "png", "image/png")]
          and [d[0] for d in p.dispositions] == ["-disposition:v:0", "-disposition:v:1"]
          and len(p.notes) == 1 and "封面图" in p.notes[0])
    check("A3b 只有真第二路视频、没有封面：完全沿用通用策略（与修前一致）",
          plan([V(), V(1, "hevc")], make_cs()) == ([], [], []))
    p = stream_overrides([V(), A(), V(4, "png", cover=True)], make_cs("mp4"))
    check("A15 MP4 系目标：封面仍是视频轨，处置位写回（concat 之后会丢）",
          p.seg_args == ["-c:v:1", "copy"] and p.merge_args == [] and p.merge_maps == []
          and p.cover_files == [] and len(p.notes) == 1 and "封面图" in p.notes[0]
          and p.dispositions == [("-disposition:v:0", "default"), ("-disposition:a:0", "default"),
                                 ("-disposition:v:1", "attached_pic")])
    p = stream_overrides([V(), V(1, "mjpeg", cover=True)], make_cs("webm"))
    check("A18 非 MKV 目标不转附件（webm 等照旧保留视频轨 + attached_pic 处置位）",
          p.cover_files == [] and p.merge_maps == []
          and ("-disposition:v:1", "attached_pic") in p.dispositions)

    # 字幕：MKV 策略 copy，但 mov_text（tx3g）MKV 不收 → 重编码 → 不进分片、合并时从源片转
    p = stream_overrides([V(), A(), S(3, "mov_text"), V(4, "mjpeg", cover=True)], make_cs())
    check("A4 用户实证布局：tx3g 剔除出分片 + 封面 copy",
          p.seg_args == ["-c:v:1", "copy", "-map", "-0:s:0"])
    check("A4 有挂回的字幕就按源片顺序逐流映射（分片里的按分片内序号、挂回的取自源片输入 1）",
          p.merge_maps == ["-map", "0:v:0", "-map", "0:a:0", "-map", "1:s:0", "-map", "0:t?"])
    check("A4 挂回字幕的编码按成品字幕序号写",
          p.merge_args == ["-c:s:0", "srt"])
    check("A4 退回 -map 0 时的挂回参数：转码字幕追加在最后",
          p.base_sub_args == ["-map", "1:s:0", "-c:s:0", "srt"])
    check("A4 字幕说明行点名流号与目标编码", "流 #3" in p.notes[1] and "srt" in p.notes[1])
    check("A4 subs_from_source 计数", p.subs_from_source == 1)
    check("A4 处置位：主画面 / 音轨 / 挂回的字幕（封面已是附件，不占号）",
          p.dispositions == [("-disposition:v:0", "default"), ("-disposition:a:0", "default"),
                             ("-disposition:s:0", "default")])
    check("A5 MKV + srt/ass/pgs 字幕（原样 copy）：留在分片，无逐流修正",
          plan([V(), S(1, "subrip"), S(2, "ass"), S(3, "hdmv_pgs_subtitle")], make_cs())
          == ([], [], []))
    p = stream_overrides([V(), S(1, "mov_text")], make_cs("mp4"))
    check("A7 MP4 + mov_text 字幕：通用策略是转 mov_text → 同样走合并时转码",
          p.seg_args == ["-map", "-0:s:0"] and p.merge_args == ["-c:s:0", "mov_text"]
          and p.merge_maps == ["-map", "0:v:0", "-map", "1:s:0", "-map", "0:t?"]
          and len(p.notes) == 1 and "mov_text" in p.notes[0])
    check("A7b MP4 + srt 字幕：转 mov_text 走合并",
          plan([V(), S(1, "subrip")], make_cs("mp4"))[:2]
          == (["-map", "-0:s:0"], ["-c:s:0", "mov_text"]))
    p = stream_overrides([V(), S(1, "mov_text")], CodecSettings(subtitle_mode="drop", bit_depth=8))
    check("A8 用户丢弃字幕（subtitle_mode=drop）：不产字幕参数、不写回字幕处置位",
          (p.seg_args, p.merge_args, p.notes, p.merge_maps) == ([], [], [], [])
          and all(":s:" not in d[0] for d in p.dispositions))
    check("A9 容器不收字幕（webm）：不产字幕参数",
          plan([V(), S(1, "mov_text")], make_cs("webm")) == ([], [], []))
    p = stream_overrides([V(), D(1), V(2, "mjpeg", cover=True), D(3), S(4, "mov_text")], make_cs())
    check("A10 数据流不占类型内序号（-dn 丢掉）",
          p.seg_args == ["-c:v:1", "copy", "-map", "-0:s:0"]
          and p.merge_args == ["-c:s:0", "srt"]
          and p.merge_maps == ["-map", "0:v:0", "-map", "1:s:0", "-map", "0:t?"])
    check("A11 空流表：无修正", plan([], make_cs()) == ([], [], []))
    # 混合字幕：只剔除 tx3g；成品里字幕顺序仍按源片（挂回的放回原位）
    p = stream_overrides([V(), S(1, "subrip"), S(2, "mov_text"), S(3, "ass"),
                          S(4, "mov_text")], make_cs())
    check("A12 混合字幕：只剔除 tx3g，挂回的放回源片位置",
          p.seg_args == ["-map", "-0:s:1", "-map", "-0:s:3"]
          and p.merge_maps == ["-map", "0:v:0", "-map", "0:s:0", "-map", "1:s:1", "-map", "0:s:1",
                               "-map", "1:s:3", "-map", "0:t?"]
          and p.merge_args == ["-c:s:1", "srt", "-c:s:3", "srt"]
          and p.base_sub_args == ["-map", "1:s:1", "-c:s:2", "srt", "-map", "1:s:3", "-c:s:3", "srt"])
    check("A13 subtitle_transcode_target",
          subtitle_transcode_target("mov_text", "matroska") == "srt"
          and subtitle_transcode_target("subrip", "matroska") is None
          and subtitle_transcode_target("ass", "mp4") == "mov_text"
          and subtitle_transcode_target("mov_text", "webm") is None)
    check("A14 默认 StreamPlan 为空计划", StreamPlan() == StreamPlan([], [], [], []))
    check("A16 处置位取值：置位标记按清单顺序用 + 连接 / 没有标记是 0 / 清单外的标记不带 / "
          "descriptions（ffmpeg 的键名是复数）",
          [stream_overrides([S(0, "subrip", dispo=d)], make_cs()).dispositions[0][1]
           for d in (("forced", "default"), (), ("non_qt",), ("descriptions",))]
          == ["default+forced", "0", "0", "descriptions"])
    p = stream_overrides([V(), A(), T(3), V(4, "mjpeg", cover=True)], make_cs())
    check("A17 源片自带的附件数进计划（封面附件的序号排在它们之后）、附件本身不写处置位",
          p.n_attach == 1 and [d[0] for d in p.dispositions] == ["-disposition:v:0", "-disposition:a:0"])
    check("A19 内容时长：只有 Matroska 系的 format.duration 是绝对终点才减起点；其余容器已是"
          "相对值不能再减（减了截片尾）；N/A 起点按 0",
          [round(content_duration(f), 3) for f in (
              {"format_name": "matroska,webm", "duration": "17.023", "start_time": "5.000"},
              {"format_name": "webm", "duration": "17.023", "start_time": "5.000"},
              {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "12.023", "start_time": "4.977"},
              {"format_name": "mpegts", "duration": "12.023", "start_time": "3601.377"},
              {"format_name": "mpegts", "duration": "12.023", "start_time": "N/A"},
              {"format_name": "matroska,webm", "duration": "12.000", "start_time": "0.000"})]
          == [12.023, 12.023, 12.023, 12.023, 12.023, 12.0])

    # ================= B. 命令行拼接 =================
    make_src()
    info = probe(SRC)
    cs = make_cs()
    seen: dict = {}

    def grab(proc):
        seen["cmd"] = proc.args
        proc.terminate()          # 只看命令行，起完就停

    try:
        run_passthrough(info, TMP / "streamtest_cmd.mkv",
                        encode=EncodeConfig(**build_encode_config_kwargs(cs, map_all=True),
                                            stream_args=["-map", "-0:s:0", "-c:v:1", "copy"]),
                        duration=1.0, process_hook=grab)
    except Exception:  # noqa: BLE001  被我们终止，异常类型不重要
        pass
    (TMP / "streamtest_cmd.mkv").unlink(missing_ok=True)
    cmd = seen.get("cmd", [])
    check("B1 负映射排在 -map 0 之后、逐流编码参数排在通用编码参数之后",
          bool(cmd) and cmd.index("-map") < cmd.index("-0:s:0")
          and cmd.index("-c:v:1") > cmd.index("-c:v")
          and cmd[cmd.index("-c:v:1") + 1] == "copy")
    # 编码器时基跟随源流时基：只给分段存档的重编码视频轨（类型内序号），排在 -fps_mode passthrough
    # 之后；整片直编与量网格的干跑不带（干跑要量的就是 ffmpeg 默认的 1/帧率 网格）
    enc_b = EncodeConfig(**build_encode_config_kwargs(cs, map_all=True))
    cmd_b = encode_cmd(SRC, enc_b, 0.0, 4.0, 0.0, None, None, seek=0.0, trim=[(0, 4608), (2, 4608)],
                       stream_time_base=[0, 2])
    check("B2 分段命令：重编码的视频轨各带 -enc_time_base:v:N demux，排在 -fps_mode passthrough 之后、输出文件之前",
          cmd_b[cmd_b.index("-enc_time_base:v:0") + 1] == "demux"
          and cmd_b[cmd_b.index("-enc_time_base:v:2") + 1] == "demux"
          and cmd_b.index("-fps_mode") < cmd_b.index("-enc_time_base:v:0") < len(cmd_b) - 1
          and "-enc_time_base:v:1" not in cmd_b)
    check("B3 整片直编与量网格的干跑不带 -enc_time_base",
          not any(a.startswith("-enc_time_base") for a in encode_cmd(SRC, enc_b))
          and not any(a.startswith("-enc_time_base") for a in encode_cmd(
              SRC, enc_b, log_options=["-debug_ts"], output=["-f", "null", "-"])))

    # ================= C. 真 ffmpeg：封面图 + tx3g → MKV =================
    streams = probe_streams(SRC)
    check("C1 夹具流布局 = 主视频/音轨/tx3g 字幕/封面图",
          [(s.codec_type, s.codec_name, s.attached_pic) for s in streams]
          == [("video", "h264", False), ("audio", "aac", False),
              ("subtitle", "mov_text", False), ("video", "mjpeg", True)])
    src_cover = _packets(SRC, "v:1")
    src_cover_bytes = _packet_bytes(SRC, "v:1")
    check("C1 源封面图是单包 JPEG", len(src_cover) == 1 and src_cover[0][2] > 100
          and len(src_cover_bytes) == src_cover[0][2])

    OUT.unlink(missing_ok=True)
    shutil.rmtree(parts_dir(SRC, cs), ignore_errors=True)

    # C2. 段 2 编完即暂停：-ss 寻址出来的分片流布局必须与段 1 一致（concat 的
    #     硬要求）——封面轨只在段 1 有数据包、其余段声明但空；字幕轨整轨不进分片
    state = {"pause": False}

    def pause_after_seg2():
        return state["pause"]

    def watch(m: str):
        if "段 2 完成" in m:
            state["pause"] = True

    r = run_segmented(info, SRC, OUT, cs, seg_secs=SEG, pause_check=pause_after_seg2,
                      log_cb=watch)
    pd = parts_dir(SRC, cs)
    check("C2 两段后暂停，分片保留", r == "pause" and (pd / "part0001.mkv").exists())
    part_layouts = [[s.codec_name for s in probe_streams(pd / f"part{i:04d}.mkv")] for i in (0, 1)]
    check("C2 分片不含字幕轨、封面轨两段都声明（流布局一致）",
          part_layouts == [["av1", "aac", "mjpeg"], ["av1", "aac", "mjpeg"]])
    manifest = (pd / "manifest.json").read_text(encoding="utf-8")
    check("C2 指纹记下逐流计划摘要（处理方式一变旧分片就作废）", '"plan": "' in manifest)

    # C3. 续跑：其余段 → 合并 → 严格验证
    logs: list[str] = []
    real_run = aj.subprocess.run
    merge_seen: dict = {}

    def capture_run(c, *a, **k):
        if c and "concat" in c:
            merge_seen["cmd"] = list(c)
            merge_seen["parts_txt"] = (Path(k.get("cwd") or ".") / "parts.txt").read_text(
                encoding="utf-8")
        return real_run(c, *a, **k)

    aj.subprocess.run = capture_run
    try:
        r = run_segmented(info, SRC, OUT, cs, seg_secs=SEG, log_cb=logs.append)
    finally:
        aj.subprocess.run = real_run
    check("C3 续跑完成 ok", r == "ok")
    check("C3 分片已清", not pd.exists())
    check("C3 日志点名封面图保留与字幕转换",
          any("封面图" in m for m in logs) and any("转为 srt" in m for m in logs))
    _verify("C3 严格验证通过（时长/帧率/像素格式/全量解码）", OUT, SRC)

    durs_c = [float(line.split()[1]) for line in merge_seen["parts_txt"].splitlines()
              if line.startswith("duration")]
    expect_c = (SEG, SEG, probe(SRC).duration - 2 * SEG)
    check("C4 分片清单：3 段各写时长（≈ 段长——边界挪到网格安全位置只差不到 1ms）、不写 inpoint"
          "（concat 见 inpoint 要等所有流到位才出包）",
          merge_seen["parts_txt"].count("file 'part") == 3
          and len(durs_c) == 3 and all(abs(a - b) <= 0.005 for a, b in zip(durs_c, expect_c))
          and "inpoint" not in merge_seen["parts_txt"])
    out_streams = probe_streams(OUT)
    check("C4 成品流布局 = AV1 / 音轨 / srt 字幕（转码挂回的放回源片位置）+ MKV 封面附件"
          "（ffprobe 把封面附件报成带 attached_pic 的 mjpeg 流）",
          [(s.codec_type, s.codec_name) for s in out_streams if not s.attached_pic]
          == [("video", "av1"), ("audio", "aac"), ("subtitle", "subrip")]
          and [(s.codec_type, s.codec_name) for s in out_streams if s.attached_pic]
          == [("video", "mjpeg")])
    check("C4 封面是 Matroska 附件（带 filename/mimetype 标签——视频轨没有）、图像字节与源片逐字节相同",
          _cover_is_attachment(OUT) and len(src_cover_bytes) == src_cover[0][2] > 100
          and _packet_bytes(OUT, "v:1") == src_cover_bytes)
    # concat 不传递处置位；ffmpeg 合并时只给"同类型多于一路"的第一路补 default——不写回
    # 的话单音轨没有 default 标记、多轨时标的不一定是源片标的那路
    check("C4 处置位与源片逐路一致：主画面/音轨/字幕 default、封面 attached_pic",
          [(c[0], c[1], c[2], c[3]) for c in _dispositions(OUT)]
          == [("video", "av1", 1, 0), ("audio", "aac", 1, 0), ("subtitle", "subrip", 1, 0),
              ("video", "mjpeg", 0, 1)])
    lead = _pts(OUT, "v:0")[0]      # 合并层把分片流整体后移到的起点
    check("C4 平移量 = 分片负起点（音轨 AAC 预滚 1024 采样 ≈ 0.023s）", 0.02 <= lead <= 0.03)
    check("C4 段边界严丝合缝（修前每个边界空出 ~0.023s）", _boundary_report(OUT))
    check("C4 三段里的字幕事件时刻都有画面帧（修前第 2 段起逐段提前）",
          _subtitle_aligned(OUT, lead, nonempty_only=False))
    mc = merge_seen["cmd"]
    shift = float(_opt(mc, "-itsoffset"))
    check("C4 合并命令：源片输入按平移量 -itsoffset；尾部钳制 = 源时长 + 平移量 + 两帧"
          "（内容整体后移了，钳制不加会多裁一个预滚的片尾；末帧时间戳 = 时长的源片不留余量会裁掉末帧）",
          abs(shift - lead) <= 0.0015
          and _opt(mc, "-t") == f"{info.duration + shift + 2 / info.fps:.3f}")
    check("C4 合并命令：按源片顺序逐流映射 + 封面附件 + 处置位写回",
          mc[mc.index("0:v:0") - 1] == "-map" and mc[mc.index("1:s:0") - 1] == "-map"
          and "0:a:0" in mc and "0:t?" in mc and "0:v:1" not in mc
          and _opt(mc, "-attach") == "cover0.jpg" and "mimetype=image/jpeg" in mc
          and "filename=cover.jpg" in mc
          and _opt(mc, "-disposition:v:0") == "default"
          and _opt(mc, "-disposition:a:0") == "default")
    check("C4 片尾完整保留（末帧 = 源末帧 + 平移量）",
          abs(_pts(OUT, "v:0")[-1] - _pts(SRC, "v:0")[-1] - lead) <= 0.003)

    # C5. 成品再存档两代：封面是 Matroska 附件 → 读出来带 attached_pic 标记 → 每一代
    #     都认得出来、再转成附件。修前封面留作单帧视频轨：第二代没有标记可认，第三代
    #     把它当视频送进 SVT → 240fps 拒绝，与用户最初报的错一字不差（实测）
    gen_prev = OUT
    for gen, out_gen in zip((2, 3), OUT_GEN):
        out_gen.unlink(missing_ok=True)
        shutil.rmtree(parts_dir(gen_prev, cs), ignore_errors=True)
        logs = []
        r = run_segmented(probe(gen_prev), gen_prev, out_gen, cs, seg_secs=SEG,
                          log_cb=logs.append)
        check(f"C5 成品再存档（第 {gen} 代）ok", r == "ok" and not any("错误" in m for m in logs))
        check(f"C5 第 {gen} 代封面仍是附件、图像字节与源片逐字节相同",
              _cover_is_attachment(out_gen) and _packet_bytes(out_gen, "v:1") == src_cover_bytes)
        _verify(f"C5 第 {gen} 代严格验证通过", out_gen, gen_prev)
        gen_prev = out_gen

    # ================= F. 真 ffmpeg：封面图 + tx3g → MP4 =================
    cs_mp4 = make_cs("mp4")
    out_mp4 = SRC.with_name("streamtest_src.cf.archive-crf30.mp4")
    out_mp4.unlink(missing_ok=True)
    shutil.rmtree(parts_dir(SRC, cs_mp4), ignore_errors=True)
    r, mc_f, _ = _run_capturing_merge(SRC, out_mp4, cs_mp4, seg_secs=SEG)
    check("F1 封面图 + tx3g → MP4 分段存档 ok", r == "ok")
    _verify("F1 严格验证通过", out_mp4, SRC)
    f_disp = _dispositions(out_mp4)
    # mov muxer 会把封面轨排到最后（字幕轨在前）：只核集合与处置位，不核顺序
    check("F1 成品流 = AV1 / 音轨 / 封面 JPEG / mov_text 字幕",
          sorted((c[0], c[1]) for c in f_disp)
          == sorted([("video", "av1"), ("audio", "aac"), ("video", "mjpeg"),
                     ("subtitle", "mov_text")]))
    check("F1 MP4 成品：封面轨 attached_pic 写回、其余处置位与源片一致",
          [(c[1], c[2], c[3]) for c in f_disp if c[0] in ("video", "audio")]
          == [("av1", 1, 0), ("aac", 1, 0), ("mjpeg", 0, 1)])
    check("F1 合并命令：封面留在轨道里（不转附件）、逐流映射保持源片顺序、处置位写回",
          "-attach" not in mc_f and _opt(mc_f, "-disposition:v:1") == "attached_pic"
          and _opt(mc_f, "-disposition:v:0") == "default"
          and mc_f.index("0:v:1") > mc_f.index("1:s:0") > mc_f.index("0:a:0"))
    check("F1 封面 JPEG 逐字节保留",
          [r[2] for r in _packets(out_mp4, "v:1")] == [src_cover[0][2]])
    lead_mp4 = _pts(out_mp4, "v:0")[0]
    check("F1 段边界严丝合缝", _boundary_report(out_mp4))
    check("F1 字幕事件对得上画面（mov_text 多出的空清屏事件不算）",
          _subtitle_aligned(out_mp4, lead_mp4, nonempty_only=True))
    check("F1 片尾完整保留（末帧 = 源末帧 + 平移量）",
          abs(_pts(out_mp4, "v:0")[-1] - _pts(SRC, "v:0")[-1] - lead_mp4) <= 0.003)

    # ================= D. 真 ffmpeg：MKV srt → MP4（mov_text 重编码）既有 bug 回归 =================
    make_src_mkv()
    out_d = SRC_MKV_SRT.with_name("streamtest_src_srt.cf.archive-crf30.mp4")
    out_d.unlink(missing_ok=True)
    shutil.rmtree(parts_dir(SRC_MKV_SRT, cs_mp4), ignore_errors=True)
    r = run_segmented(probe(SRC_MKV_SRT), SRC_MKV_SRT, out_d, cs_mp4, seg_secs=SEG,
                      log_cb=lambda m: None)
    check("D1 MKV srt → MP4 分段存档 ok", r == "ok")
    _verify("D1 严格验证通过", out_d, SRC_MKV_SRT)
    check("D1 成品字幕是 mov_text",
          [s.codec_name for s in probe_streams(out_d) if s.codec_type == "subtitle"]
          == ["mov_text"])
    lead_d = _pts(out_d, "v:0")[0]   # 本夹具音轨是 AC3（无预滚），平移量很小
    subs = _packets(out_d, "s")
    # srt 解码器在每个事件结束后补一条空事件（清屏，2 字节），mov_text 会保留——
    # 正常的 srt→mov_text 转换亦如此；只核非空事件的时间，并确认没有错位的时间戳
    check("D1 字幕事件对得上画面（修前是 0.006/5.015/6.0 与 11.015 一串错位）",
          _subtitle_aligned(out_d, lead_d, nonempty_only=True)
          and all(-0.05 <= p <= 11.5 + lead_d + 0.05 and p + d <= 11.5 + lead_d + 0.05
                  for p, d, _ in subs))
    check("D1 段边界严丝合缝", _boundary_report(out_d))

    # ================= E. 真 ffmpeg：MKV srt+ass → MKV（原样 copy，仍随分片走） =================
    make_src_mkv(ass=True)
    out_e = SRC_MKV_SRT.with_name("streamtest_src_srt.cf.archive-crf30.mkv")
    out_e.unlink(missing_ok=True)
    shutil.rmtree(parts_dir(SRC_MKV_SRT, cs), ignore_errors=True)
    logs = []
    r = run_segmented(probe(SRC_MKV_SRT), SRC_MKV_SRT, out_e, cs, seg_secs=SEG,
                      log_cb=logs.append)
    check("E1 MKV srt+ass → MKV 分段存档 ok", r == "ok")
    check("E1 原样 copy 的字幕不产生逐流修正日志", not any("字幕流" in m for m in logs))
    _verify("E1 严格验证通过", out_e, SRC_MKV_SRT)
    src_layout = probe_streams(SRC_MKV_SRT)
    out_layout = probe_streams(out_e)
    check("E1 流顺序与源一致、字幕轨编码不变（subrip 在前、ass 在后）",
          [s.codec_type for s in src_layout] == [s.codec_type for s in out_layout]
          and [s.codec_name for s in src_layout if s.codec_type == "subtitle"]
          == [s.codec_name for s in out_layout if s.codec_type == "subtitle"])
    e_plan = stream_overrides(src_layout, cs)
    check("E1 无逐流修正时分片与旧版通用（指纹不带 plan 键）、合并仍是 -map 0",
          e_plan.seg_args == [] and e_plan.merge_args == [] and e_plan.merge_maps == [])
    check("E1 处置位与源片逐路一致（修前单路视频没有 default 标记）",
          [(c[0], c[2]) for c in _dispositions(out_e)] == [(c[0], c[2]) for c in _dispositions(SRC_MKV_SRT)])
    lead_e = _pts(out_e, "v:0")[0]   # 合并层平移量（本夹具 6ms）
    check("E1 srt 事件时间精确、三段一致（copy 路径同样受益于清单写时长；修前 1.006/6.021 抖动）",
          _same_times(_packets(out_e, "s:0"), [(t + lead_e, d) for t, d in EVENTS], tol=0.004))
    check("E1 段边界严丝合缝", _boundary_report(out_e))

    # ================= I. 真 ffmpeg：混合字幕（一路转码挂回、一路原样 copy）→ MKV =================
    # 现实里凑不出天然的混合源（tx3g 只在 MP4 系，而 MP4 系的字幕全都要转）。这里把 E 的
    # 夹具当成混合源：只让第一路 srt 走转码挂回（srt→srt 重编码），ass 留在分片里。考的是
    # 挂回的字幕放回源片位置、留在分片里的字幕在分片内的序号不被它挤占（曾数错：把没进
    # 分片的字幕也算了进去，合并只能靠退回通用合并兜底）
    make_src_mkv(ass=True)
    out_i = SRC_MKV_SRT.with_name("streamtest_src_srt.cf.archive-crf30.mix.mkv")
    out_i.unlink(missing_ok=True)
    shutil.rmtree(parts_dir(SRC_MKV_SRT, cs), ignore_errors=True)
    real_target = codec_mod.subtitle_transcode_target
    codec_mod.subtitle_transcode_target = lambda c, container: "srt" if c == "subrip" else None
    try:
        i_logs: list[str] = []
        i_seen: dict = {}
        real_run_i = aj.subprocess.run

        def capture_i(cmd, *a, **k):
            if cmd and "concat" in cmd:
                i_seen["cmd"] = list(cmd)
            return real_run_i(cmd, *a, **k)

        aj.subprocess.run = capture_i
        try:
            r = run_segmented(probe(SRC_MKV_SRT), SRC_MKV_SRT, out_i, cs, seg_secs=SEG,
                              log_cb=i_logs.append)
        finally:
            aj.subprocess.run = real_run_i
    finally:
        codec_mod.subtitle_transcode_target = real_target
    check("I1 混合字幕 MKV 分段存档 ok、没退回通用合并",
          r == "ok" and not any("改用通用合并" in m for m in i_logs))
    mc_i = i_seen.get("cmd", [])
    maps_i = [mc_i[i + 1] for i, a in enumerate(mc_i) if a == "-map"]
    check("I1 合并命令按源片顺序逐流映射（挂回的取自源片 1:s:0；ass 是分片里的第 1 路字幕 0:s:0）",
          maps_i == ["0:v:0", "1:s:0", "0:s:0", "0:a:0", "0:t?"])
    check("I1 成品流顺序与源片一致：AV1 / srt（转码挂回）/ ass（copy）/ 音轨",
          [(s.codec_type, s.codec_name) for s in probe_streams(out_i)]
          == [("video", "av1"), ("subtitle", "subrip"), ("subtitle", "ass"), ("audio", "ac3")])
    lead_i = _pts(out_i, "v:0")[0]
    check("I1 挂回的 srt 事件对得上画面（三段各一条）",
          _subtitle_aligned(out_i, lead_i, nonempty_only=False, spec="s:0"))
    check("I1 留在分片里的 ass 时间不变（事件 2.0–4.0s + 平移量）",
          abs(_pts(out_i, "s:1")[0] - (2.0 + lead_i)) <= 0.005)
    _verify("I1 严格验证通过", out_i, SRC_MKV_SRT)

    # ================= J. 真 ffmpeg：带字体附件 + Matroska 封面附件的 MKV 源 → MKV =================
    # "带字幕字体的 MKV 再存档一代"或 mkvmerge 封过封面的文件长这样。源片自带的附件先随分片
    # 进成品，封面附件的序号排在它们之后（曾按 0 写：ffmpeg 报附件缺 mimetype、退回通用合并）
    make_src_fonts()
    out_j = SRC_FONTS.with_name("streamtest_src_fonts.cf.archive-crf30.mkv")
    out_j.unlink(missing_ok=True)
    shutil.rmtree(parts_dir(SRC_FONTS, cs), ignore_errors=True)
    j_streams = probe_streams(SRC_FONTS)
    check("J1 夹具流布局 = 主视频 / 音轨 / 字体附件 / 封面附件（读出来带 attached_pic）",
          [(s.codec_type, s.attached_pic) for s in j_streams]
          == [("video", False), ("audio", False), ("attachment", False), ("video", True)])
    j_src_cover = _packet_bytes(SRC_FONTS, "v:1")
    j_logs: list[str] = []
    j_cmds: list[list[str]] = []
    real_run_j = aj.subprocess.run

    def capture_j(cmd, *a, **k):
        if cmd and "concat" in cmd:
            j_cmds.append(list(cmd))
        return real_run_j(cmd, *a, **k)

    aj.subprocess.run = capture_j
    try:
        r = run_segmented(probe(SRC_FONTS), SRC_FONTS, out_j, cs, seg_secs=5, log_cb=j_logs.append)
    finally:
        aj.subprocess.run = real_run_j
    check("J1 带字体 + 封面的 MKV 分段存档 ok、只合并一次（没退回通用合并）",
          r == "ok" and len(j_cmds) == 1 and not any("改用通用合并" in m for m in j_logs))
    mc_j = j_cmds[-1] if j_cmds else []
    check("J1 封面附件的序号排在字体之后（-metadata:s:t:1）",
          bool(mc_j) and _opt(mc_j, "-attach") == "cover0.jpg"
          and _opt(mc_j, "-metadata:s:t:1") == "mimetype=image/jpeg"
          and "filename=cover.jpg" in mc_j and "-metadata:s:t:0" not in mc_j)
    check("J1 成品附件：字体原样（名字 + MIME）、封面是 cover.jpg 且字节与源片逐字节相同",
          _attachment_tags(out_j)
          == {"font.ttf": "application/x-truetype-font", "cover.jpg": "image/jpeg"}
          and len(j_src_cover) > 100 and _packet_bytes(out_j, "v:1") == j_src_cover)
    check("J1 处置位逐路写回、与源片一致（夹具带了显式附件元数据，源片各轨本就没有 default；附件不带）",
          [(c[0], c[2]) for c in _dispositions(out_j) if c[0] != "attachment"]
          == [(c[0], c[2]) for c in _dispositions(SRC_FONTS) if c[0] != "attachment"]
          == [("video", 0), ("audio", 0), ("video", 0)])
    _verify("J1 严格验证通过", out_j, SRC_FONTS)

    # ================= D2. 真 ffmpeg：start_time > 0 的源（整体平移过时间戳）→ MP4 =================
    # 分段编码时 ffmpeg 已把每段的时间戳归零，合并命令里从源片挂回的字幕同样被归零，
    # 对齐不受影响；但 ffprobe 的 format.duration 是"终点时间戳"（17 秒，内容只有 12 秒），
    # 不减掉起点会多切一个空段、严格验证误报丢尾（修前如此）
    make_src_mkv(ts_offset=5.0)
    out_d2 = SRC_MKV_TS.with_name("streamtest_src_ts.cf.archive-crf30.mp4")
    out_d2.unlink(missing_ok=True)
    shutil.rmtree(parts_dir(SRC_MKV_TS, cs_mp4), ignore_errors=True)
    r, mc_d2, parts_d2 = _run_capturing_merge(SRC_MKV_TS, out_d2, cs_mp4, seg_secs=5)
    check("D2 start_time = 5 的源 + 挂回字幕 → MP4 分段存档 ok", r == "ok")
    check("D2 时长按内容算（容器时长 17 秒是终点时间戳）：3 段刚好、不多切空段",
          abs(probe(SRC_MKV_TS).duration - 12.0) <= 0.02 and parts_d2.count("file '") == 3)
    lead_d2 = _pts(out_d2, "v:0")[0]
    check("D2 挂回的字幕跟画面走", _subtitle_aligned(out_d2, lead_d2, nonempty_only=True))
    src_v_last = _pts(SRC_MKV_TS, "v:0")[-1] - 5.0      # 换算成内容时间
    check("D2 片尾完整（末帧 = 源末帧 − start_time + 成品里的画面起点）",
          abs(_pts(out_d2, "v:0")[-1] - src_v_last - lead_d2) <= 0.005)
    check("D2 合并命令：挂回流只补分片的负起点；钳制 = 内容时长 + 画面起点",
          abs(float(_opt(mc_d2, "-itsoffset")) - lead_d2) <= 0.0015
          and abs(float(_opt(mc_d2, "-t")) - (probe(SRC_MKV_TS).duration + lead_d2 + 2 / probe(SRC_MKV_TS).fps))
              <= 0.002)
    _verify("D2 严格验证通过（修前源 17.01s / 出 12.02s 误报丢尾）", out_d2, SRC_MKV_TS)

    # ================= K. 真 ffmpeg：起点为正的源不丢片尾、段边界不丢帧 =================
    # MPEG-TS（muxer 默认起点 1.4s；广播录制是小时级）与整体平移过的 MP4：format.duration
    # 已是相对值，probe().duration 必须就是它。曾对所有容器都再减一次起点：.ts 源片尾静默
    # 少 1.4 秒、广播起点直接失败，而验证照样通过（Reviewer 六审拿 HEAD 对照实测）。
    # 这几种源的音轨比画面早 0.023s（AAC 预滚），首帧相位 0.56 格：段尾 -t 按取整后的帧
    # 时间判、段首 -ss 按原始时间判，边界那一帧两边都不要——修前每个边界丢一帧；末段按
    # 名义边界算还把片尾 0.023s（最后一帧 + 最后一包音频）漏掉（机制与修法见 L）
    for label, src_k, offset in (("MPEG-TS，起点 1.4s", SRC_TS, None),
                                 ("MPEG-TS，广播起点 1 小时", SRC_TS_BCAST, 3600.0),
                                 ("MP4，整体平移 5s", SRC_MP4_SHIFT, 5.0)):
        make_src_shifted(src_k, offset)
        info_k = probe(src_k)
        out_k = src_k.with_name(f"{src_k.stem}.cf.archive-crf30.mkv")
        out_k.unlink(missing_ok=True)
        shutil.rmtree(parts_dir(src_k, cs), ignore_errors=True)
        r = run_segmented(info_k, src_k, out_k, cs, seg_secs=5, log_cb=lambda m: None)
        check(f"K1 {label}：时长按内容算（约 12 秒）", abs(info_k.duration - 12.0) <= 0.05)
        check(f"K1 {label}：存档 ok、成品视频帧数（288）与音频包数（518）都 = 源片（不丢边界帧、不丢片尾）",
              r == "ok" and len(_packets(out_k, "v:0")) == len(_packets(src_k, "v:0")) == 288
              and len(_packets(out_k, "a:0")) == len(_packets(src_k, "a:0")) == 518)
        ov_k = sorted(_pts(out_k, "v:0"))
        check(f"K1 {label}：段边界处画面连续（相邻帧间隔都在一帧 ±3ms 内）",
              all(1 / 24 - 0.003 <= b - a <= 1 / 24 + 0.003 for a, b in zip(ov_k, ov_k[1:])))
        _verify(f"K1 {label}：严格验证通过", out_k, src_k)

    # ================= L. 段边界：ffmpeg 能精确切开的时刻 =================
    # ffmpeg 的分段判定：段首按 -ss 的值（先取整到流时基）卡原始时间戳；段尾按编码器时基比段内
    # 时间卡 -t（编码器时基 = 源流时基时帧时间戳不取整；取默认 1/帧率 时就近取整到整格）；
    # 流拷贝的流（音轨/字幕）按微秒精确比，但 -ss 的值同样先取整（整数 pts 过得了，不丢包）。
    # 切法见 archive_job._plan_cuts：开工前让 ffmpeg 自己报出网格与头几帧的位置（_video_grid，
    # 映射必须与正式分段相同——原点随映射变），-itsoffset 把首帧对到整格附近，边界贴着「下一段
    # 首帧」放（帧位置按头几帧反推），段尾用视频链上的 trim=end_pts 与下一段 -ss 取同一个时基格
    # 阈值。2026-12-31 起正式分段的编码器时基跟随源流时基（pipeline.encode_cmd 的
    # stream_time_base）：此前按 1/帧率 取整，切点下方半格（半帧）之内的帧过得了 trim、却到了
    # -t 的界上，下一段又嫌它早——时间戳不在帧率网格上的源片（4K60 录屏的帧周期 256.005 格，
    # 600s 边界处相位落后 37 格）在段边界丢帧，头几帧量出的网格外推不到那里。
    # L1 仿真：按这套判定规则模拟 600s 分段——各种帧率 × 首帧相位 × 流时基 × 慢漂，边界两侧
    #     每帧恰好属于一段；去掉段尾 trim 就会出事（证明它不是摆设）；编码器时基取回 1/帧率
    #     慢漂源就丢帧（2026-12-31 之前的行为）
    nominal_l = [600.0 * k for k in range(1, 262)]
    probes_l = set(range(1, 25)) | {100, 180, 260, 261}
    fams = ((24, (1, 12288)), (24000 / 1001, (1, 24000)), (30000 / 1001, (1, 90000)),
            (25, (1, 1000)), (30, (1, 1000)), (60, (1, 1000)), (60000 / 1001, (1, 90000)),
            (1000, (1, 1000)),                      # 一帧正好一格（timescale=帧率）
            (24, (1, 24)), (24, (1, 48)), (30000 / 1001, (1001, 30000)),   # 粗时基（AVI 等）
            (24, (0, 1)))                           # 量不到流时基
    enc_tbs = {fr_l: Fraction(1 / fr_l).limit_denominator(10 ** 6).as_integer_ratio() for fr_l, _ in fams}
    bad, bad_notrim, bad_grid, fallbacks = [], [], [], 0
    late, early = {"reg": 0.0, "deg": 0.0}, {"reg": 0.0, "deg": 0.0}
    # 每个用例 (帧率, 流时基, 首帧相位, 抖动, 慢漂)：抖动 None = 时间戳是理想格点就近取整出来的
    # （常见源片）；否则每帧在 ±3 格内乱跳（VFR 式），预测器对不上模型，只能退回保守余量。
    # 慢漂 = 每帧落后多少格：每 1000 帧落后 1 格流时基（用户实证的 4K60 录屏就是这速度，帧周期
    # 256.005 格），头 16 帧量出来还在网格上（预测"准确"），一条 600s 边界处已落后 14～36 格——
    # 正落在切点下方半格之内
    cases_l = [(fr_l, (num_l, den_l), phase_i, None, 0.0) for fr_l, (num_l, den_l) in fams
               for phase_i in [i / 25 for i in range(25)] + [0.0199, 0.0201, 0.4999, 0.5001, 0.98, 0.9999, 37.25]]
    cases_l.append((24000 / 1001, (1, 1000), 0.37, 3.0, 0.0))
    drift_fams = ((60, (1, 15360)), (60000 / 1001, (1, 90000)), (24000 / 1001, (1, 24000)),
                  (24000 / 1001, (1, 1000)), (30000 / 1001, (1, 90000)), (25, (1, 1000)))
    cases_l += [(fr_l, tb_l, phase_i, None, 0.001 * tb_l[0] / tb_l[1] * fr_l) for fr_l, tb_l in drift_fams
                for phase_i in (0.0, 0.3, 0.7)]
    for fr_l, (num_l, den_l), phase_i, jitter, drift in cases_l:
        quantum_l = num_l / den_l
        q_l = quantum_l * fr_l

        def qu0(x: float, q_l=q_l) -> float:        # 源片里的时间戳本来就量化在流时基上
            return _llrint(x / q_l) * q_l if q_l > 0 else x

        def raw(j: int, phase_i=phase_i, q_l=q_l, jitter=jitter, drift=drift) -> float:   # 平移前的格位置（格）
            return phase_i + j - drift * j + (0.0 if jitter is None else jitter * q_l * math.sin(j * 12.9898))

        frames_l = tuple(_llrint(raw(j) / q_l) for j in range(aj._GRID_FRAMES)) if q_l > 0 else ()
        grid_l = aj._Grid(fr_l, qu0(phase_i + 2.0), quantum_l, frames_l, enc_tbs[fr_l],
                          (num_l, den_l) if num_l else None)
        cuts_l, shift_l = aj._plan_cuts(nominal_l, grid_l)
        model_l = aj._FrameModel(grid_l, shift_l)
        if jitter is None and num_l:                 # 规则时间戳：每条边界都该预测得出首帧
            fallbacks += sum(model_l.next_frame_us(b) is None for b in nominal_l)
        pos_l = lambda j, raw=raw, qu0=qu0, shift_l=shift_l, fr_l=fr_l: qu0(raw(j)) + shift_l * fr_l
        kind_l = "reg" if num_l and jitter is None else "deg"     # 降级用例：量不到时基 / 不规则抖动
        for c, b in zip(cuts_l, nominal_l):
            late[kind_l] = max(late[kind_l], c - b - shift_l)
            early[kind_l] = min(early[kind_l], c - b - shift_l)
        for trim_end, enc_tb, sink in ((True, "stream", bad), (False, "stream", bad_notrim),
                                       (True, "grid", bad_grid)):
            for k, j, owners in _sim_owners(cuts_l, shift_l, fr_l, pos_l, (num_l, den_l), probes_l,
                                            trim_end, enc_tb):
                if len(owners) != 1:
                    sink.append((fr_l, round(phase_i, 4), quantum_l, jitter, drift, k, owners))
    bad_grid_drift = [x for x in bad_grid if x[4]]
    check(f"L1 仿真：{len(fams)} 种帧率×流时基 × 32 种首帧相位 + 不规则抖动 + {len(drift_fams)} 种慢漂源，"
          f"600s 边界两侧每帧恰好属于一段（异常 {len(bad)}：{bad[:3]}）", not bad)
    check(f"L1 规则时间戳的源每条边界都预测得出下一段首帧（退回保守余量的 {fallbacks} 条）、"
          f"切点落在名义时刻之后一帧之内（最晚 {late['reg'] * 1000:.1f}ms）、绝不早于名义时刻"
          f"（最早 {early['reg'] * 1000:.3f}ms ≥ -0.002ms）",
          fallbacks == 0 and late["reg"] <= max(1.0 / fr_l + num_l / den_l for fr_l, (num_l, den_l) in fams)
          and early["reg"] >= -0.000002)
    check(f"L1 预测不了的边界（量不到时基 / 不规则抖动）退回保守余量：切点仍在名义时刻前后半帧"
          f"多一点（{early['deg'] * 1000:.1f}ms ～ {late['deg'] * 1000:.1f}ms）",
          early["deg"] >= -(0.5 / 24000 * 1001 + 0.006) and late["deg"] <= 0.5 / 24000 * 1001 + 0.002)
    check(f"L1 对照：去掉段尾的 trim，同样的切点就有帧重复/丢失（{len(bad_notrim)} 处）",
          len(bad_notrim) > len(bad))
    check(f"L1 对照：编码器时基取默认的 1/帧率（2026-12-31 之前），同样的切点慢漂源就在段边界丢帧"
          f"（{len(bad_grid_drift)} 处：{bad_grid_drift[:2]}；规则时间戳的源 {len(bad_grid) - len(bad_grid_drift)} 处）",
          len(bad_grid_drift) > 0)

    # L2 真 ffmpeg：帧数与音频包数逐一对齐、边界处画面/声音连续、各段画面时间偏差一致
    def make_src_lead(target: Path, rate: str, lead: float | None) -> None:
        """合成夹具 L：12s 源片，按 target 的扩展名定容器；给了 lead 就让画面比音轨晚 lead
        秒起——先生成一遍，再流拷贝时用 -itsoffset 单独推迟视频轨（lavfi 直接生成会把
        偏移对齐到整帧，造不出非整数相位）。"""
        plain = target.with_name(f"{target.stem}.plain{target.suffix}")
        _build(["-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={rate}:duration=12",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                "-map", "0:v", "-map", "1:a",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
                "-t", "12", str(plain)])
        _build(["-i", str(plain), *(["-itsoffset", f"{lead:.6f}"] if lead else []),
                "-i", str(plain), "-map", "1:v", "-map", "0:a", "-c", "copy", str(target)])
        plain.unlink(missing_ok=True)

    cases_l = (("23.976fps MP4", "24000/1001", ".mp4", None),
               ("29.97fps MP4", "30000/1001", ".mp4", None),
               ("23.976fps MKV（毫秒时基）", "24000/1001", ".mkv", None),
               ("24fps MP4，音轨早 0.55 帧", "24", ".mp4", 0.55 / 24),
               ("29.97fps MP4，音轨早 0.3 帧", "30000/1001", ".mp4", 0.3 * 1001 / 30000))
    for n_case, (label, rate, ext, lead) in enumerate(cases_l):
        src_l = TMP / f"streamtest_cut{n_case}{ext}"
        make_src_lead(src_l, rate, lead)
        num_l, den_l = (rate.split("/") + ["1"])[:2]
        fps_l = int(num_l) / int(den_l)
        grid_l = aj._video_grid(src_l, EncodeConfig(**build_encode_config_kwargs(cs, map_all=True)))
        info_l = probe(src_l)
        out_l = src_l.with_name(f"{src_l.stem}.cf.archive-crf30.mkv")
        out_l.unlink(missing_ok=True)
        shutil.rmtree(parts_dir(src_l, cs), ignore_errors=True)
        r = run_segmented(info_l, src_l, out_l, cs, seg_secs=3, log_cb=lambda m: None)
        sv_l, ov_l = sorted(_pts(src_l, "v:0")), sorted(_pts(out_l, "v:0"))
        devs = ([(b - ov_l[0]) - (a - sv_l[0]) for a, b in zip(sv_l, ov_l)]
                if len(sv_l) == len(ov_l) else [0.0, 9.0])
        gaps_a = _audio_gaps(out_l)
        same = len(sv_l) == len(ov_l) > 0 and len(_packets(src_l, "a:0")) == len(_packets(out_l, "a:0"))
        check(f"L2 {label}：网格量对了（{grid_l[0]:.3f} 格/秒，流时基 {grid_l[2]:.6f}s）、存档 ok、"
              f"视频帧数（{len(sv_l)}）与音频包数都 = 源片", r == "ok" and same and abs(grid_l[0] - fps_l) < 0.01)
        check(f"L2 {label}：边界处画面连续（相邻帧间隔都在一帧 ±3ms 内）、各段画面时间偏差一致"
              f"（最大差 {(max(devs) - min(devs)) * 1000:.1f}ms ≤ 4ms）",
              len(sv_l) == len(ov_l) > 0
              and all(1 / fps_l - 0.003 <= b - a <= 1 / fps_l + 0.003 for a, b in zip(ov_l, ov_l[1:]))
              and max(devs) - min(devs) <= 0.004)
        check(f"L2 {label}：边界处声音连续（音频包间隔 {min(gaps_a) * 1000 if gaps_a else 0:.0f}~"
              f"{max(gaps_a) * 1000 if gaps_a else 0:.0f}ms，都在一个包 23ms ±4ms 内）",
              len(gaps_a) > 400 and all(0.019 <= g <= 0.027 for g in gaps_a))
        _verify(f"L2 {label}：严格验证通过", out_l, src_l)
        shutil.rmtree(parts_dir(src_l, cs), ignore_errors=True)
        out_l.unlink(missing_ok=True)
        src_l.unlink(missing_ok=True)

    # L3 真 ffmpeg，音轨转码：成品音轨在合并时直接从源片整条转码（分片里的音轨只是流拷贝、
    #     用来定时间基准）。两代修法都栽过：① 每段各起一个 AAC 编码器——每个段边界多一个
    #     编码器预滚包，那 20 多毫秒是编码器预热（解码出来是静音）、时间戳倒退，成品音频逐段
    #     越走越晚（实测每个边界约 30ms 静音）；② 在合并里解码重编分片里的音轨——流拷贝的分片
    #     个个带着源片的 CodecDelay，解复用器给每个分片首包挂「跳过 1024 采样」，每个段边界
    #     少一帧（实测 47ms 空洞 ×3）。源片一个编码器走到底没有这些问题。
    src_a = TMP / "streamtest_cut_audio.mkv"
    make_src_lead(src_a, "24000/1001", None)
    cs_a = make_cs()
    cs_a.audio_mode, cs_a.audio_bitrate_kbps = "aac", 128
    grid_a = aj._video_grid(src_a, aj._part_encode(cs_a, stream_overrides(probe_streams(src_a), cs_a)))
    out_a = src_a.with_name(f"{src_a.stem}.cf.archive-crf30.mkv")
    out_a.unlink(missing_ok=True)
    shutil.rmtree(parts_dir(src_a, cs_a), ignore_errors=True)
    part_audio, merge_cmd_l = {}, []
    real_part_encode = aj._part_encode

    def spy_part_encode(cs_, plan_):
        cfg = real_part_encode(cs_, plan_)
        part_audio["args"] = list(cfg.audio_args or [])
        return cfg

    real_run_l = aj.subprocess.run

    def spy_run(cmd, *args, **kwargs):
        if "-f" in cmd and cmd[cmd.index("-f") + 1] == "concat":
            merge_cmd_l.append(list(cmd))
        return real_run_l(cmd, *args, **kwargs)

    aj._part_encode = spy_part_encode
    aj.subprocess.run = spy_run
    try:
        r = run_segmented(probe(src_a), src_a, out_a, cs_a, seg_secs=3, log_cb=lambda m: None)
    finally:
        aj._part_encode = real_part_encode
        aj.subprocess.run = real_run_l
    sv_a, ov_a = sorted(_pts(src_a, "v:0")), sorted(_pts(out_a, "v:0"))
    devs_a = ([(b - ov_a[0]) - (a - sv_a[0]) for a, b in zip(sv_a, ov_a)]
              if len(sv_a) == len(ov_a) else [0.0, 9.0])
    step_a = 1001 / 24000
    sa_a, oa_a = sorted(_pts(src_a, "a:0")), sorted(_pts(out_a, "a:0"))
    gaps_a = _audio_gaps(out_a)
    rms = _rms_windows(out_a)
    # 音画相对关系：成品音轨的每个包都落在源片对应包的位置上（按画面的整体平移量折回去），
    # 不按下标配对——转码出来的包数本来就不必等于源片
    # 转码器自己的预滚包（落在源片首个音频包之前）不算：它由封装器记进 CodecDelay、解码时跳过
    shift_a = ov_a[0] - sv_a[0]
    real_a = [p for p in oa_a if p - shift_a >= sa_a[0] - 0.001]
    near_a = [min(abs((p - shift_a) - q) for q in sa_a) for p in real_a]
    steady = sorted(v for _, v in rms if _ > 0.1)[len([1 for t, _ in rms if t > 0.1]) // 2]
    quiet = [t for t, v in rms if t > 0.1 and v < 0.2 * steady]
    check("L3 音轨转码：网格量的是视频链的行（23.976 格/秒、毫秒时基），不是音频链的采样率",
          grid_a is not None and abs(grid_a[0] - 24000 / 1001) < 0.01 and abs(grid_a[2] - 0.001) < 1e-9)
    check("L3 音轨转码：分片里的音轨原样拷贝（转码挪到合并时）", part_audio.get("args") == ["-c:a", "copy"])
    check("L3 音轨转码：合并时音轨直接从源片（输入 1）取、整条转码，画面取自分片",
          len(merge_cmd_l) == 1 and "-map" in merge_cmd_l[0] and "1:a:0" in merge_cmd_l[0]
          and "0:a:0" not in merge_cmd_l[0] and "0:v:0" in merge_cmd_l[0]
          and merge_cmd_l[0][merge_cmd_l[0].index("-c:a") + 1] == "aac")
    check(f"L3 音轨转码：存档 ok、视频帧数（{len(ov_a)}）= 源片（{len(sv_a)}）、画面连续、"
          f"各帧时间偏差一致（最大差 {(max(devs_a) - min(devs_a)) * 1000:.1f}ms ≤ 4ms）",
          r == "ok" and len(sv_a) == len(ov_a) > 0
          and all(step_a - 0.003 <= b - a <= step_a + 0.003 for a, b in zip(ov_a, ov_a[1:]))
          and max(devs_a) - min(devs_a) <= 0.004)
    check(f"L3 音轨转码：成品音频包间隔都在一个包 ±4ms 内（{len(oa_a)} 包；实测 "
          f"{min(gaps_a) * 1000 if gaps_a else 0:.0f}~{max(gaps_a) * 1000 if gaps_a else 0:.0f}ms）",
          len(gaps_a) > 400 and all(0.019 <= g <= 0.027 for g in gaps_a))
    check(f"L3 音轨转码：音画相对关系与源片一致（成品每个音频包按画面的平移量折回源片时间轴后"
          f"离最近的源片包 ≤ 3ms，最大 {max(near_a, default=9.0) * 1000:.1f}ms；除预滚外包数 {len(real_a)}"
          f" ≥ 源片 {len(sa_a)} − 1）", len(real_a) >= len(sa_a) - 1 and max(near_a, default=9.0) <= 0.003)
    check(f"L3 音轨转码：解码后整条音轨没有静音窗（5ms 窗 RMS 都 ≥ 稳态的 20%；修前每个边界"
          f"约 30ms 静音 / 一个 47ms 空洞；静音窗 {len(quiet)} 个）", steady > 0 and not quiet)
    _verify("L3 音轨转码：严格验证通过", out_a, src_a)
    shutil.rmtree(parts_dir(src_a, cs_a), ignore_errors=True)
    out_a.unlink(missing_ok=True)
    src_a.unlink(missing_ok=True)

    # L4 真 ffmpeg，粗时基（一帧 = 整数个流时基格：timescale=帧率的 MP4、AVI、DV；毫秒时基
    #     的 25fps MKV 同理）：帧数/音频包数 = 源片、边界处画面连续、严格验证通过
    cases_c = (("MP4 timescale=24 @24fps", "24", ".mp4", ["-video_track_timescale", "24"]),
               ("MP4 timescale=48 @24fps", "24", ".mp4", ["-video_track_timescale", "48"]),
               ("MP4 timescale=30000 @29.97fps", "30000/1001", ".mp4", ["-video_track_timescale", "30000"]),
               ("MKV @25fps", "25", ".mkv", []),
               ("AVI @25fps", "25", ".avi", []),
               ("AVI @29.97fps", "30000/1001", ".avi", []))
    for n_case, (label, rate, ext, extra) in enumerate(cases_c):
        src_c = TMP / f"streamtest_coarse{n_case}{ext}"
        src_c.unlink(missing_ok=True)
        _build(["-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={rate}:duration=12",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=12", "-map", "0:v", "-map", "1:a",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                *(["-c:a", "mp3"] if ext == ".avi" else ["-c:a", "aac"]), "-t", "12", *extra, str(src_c)])
        num_c, den_c = (rate.split("/") + ["1"])[:2]
        fps_c = int(num_c) / int(den_c)
        grid_c = aj._video_grid(src_c, EncodeConfig(**build_encode_config_kwargs(cs, map_all=True)))
        out_c = src_c.with_name(f"{src_c.stem}.cf.archive-crf30.mkv")
        out_c.unlink(missing_ok=True)
        shutil.rmtree(parts_dir(src_c, cs), ignore_errors=True)
        r = run_segmented(probe(src_c), src_c, out_c, cs, seg_secs=3, log_cb=lambda m: None)
        ov_c = sorted(_pts(out_c, "v:0"))
        # AVI 的包没有 pts，按包数比；成品的帧间隔从 0.5s 起查（libx264 B 帧写进 AVI 后头两帧
        # 的时间戳本来就缺一格，是夹具自己的事）
        gaps_c = [b - a for a, b in zip(ov_c, ov_c[1:]) if a >= 0.5]
        check(f"L4 {label}：网格量对了（{grid_c[0]:.3f} 格/秒，流时基 {grid_c[2]:.6f}s）、存档 ok、"
              f"视频帧数（{len(ov_c)}）与音频包数都 = 源片",
              r == "ok" and abs(grid_c[0] - fps_c) < 0.01
              and len(ov_c) == len(_packets(src_c, "v:0")) > 0
              and len(_packets(out_c, "a:0")) == len(_packets(src_c, "a:0")))
        check(f"L4 {label}：边界处画面连续（0.5s 之后相邻帧间隔都在一帧 ±3ms 内）",
              len(gaps_c) > 250 and all(1 / fps_c - 0.003 <= g <= 1 / fps_c + 0.003 for g in gaps_c))
        _verify(f"L4 {label}：严格验证通过", out_c, src_c)
        shutil.rmtree(parts_dir(src_c, cs), ignore_errors=True)
        out_c.unlink(missing_ok=True)
        src_c.unlink(missing_ok=True)

    # L5 真 ffmpeg：段尾 -t 与视频链 trim、下一段 -ss 在同一个时基上比（编码器时基 = 源流时基，
    #     pipeline.encode_cmd 的 stream_time_base，2026-12-31）。两种修复前会丢帧的源，对照组把
    #     stream_time_base 拿掉（= 修复前的默认 1/帧率 编码器时基）：
    #     a) 头几帧在网格上、之后时间戳慢漂——用户实证的 4K60 录屏（帧周期 256.005 格，600s
    #        边界处相位落后 37 格）：头 16 帧量出的网格外推到边界，帧落进切点下方半格之内；
    #     b) 毫秒时基 MKV（25fps，首帧在 39ms）：相位区间两端算出的候选差 1 格，预测器取了
    #        较早的——切点比实际首帧的前一帧高 1 格，第 2 条边界起每条丢一帧（规则时间戳的源
    #        也中招，之前夹具的相位恰好没踩中）
    cs_l5 = make_cs()

    def run_l5(src: Path, seg: int, stb: bool):
        real_l5 = aj.run_passthrough
        if not stb:
            aj.run_passthrough = lambda *a, **kw: real_l5(*a, **{**kw, "stream_time_base": None})
        try:
            out = src.with_name(f"{src.stem}.cf.archive-crf30.mkv")
            out.unlink(missing_ok=True)
            shutil.rmtree(parts_dir(src, cs_l5), ignore_errors=True)
            return run_segmented(probe(src), src, out, cs_l5, seg_secs=seg, log_cb=lambda m: None), out
        finally:
            aj.run_passthrough = real_l5

    def make_src_drift(target: Path) -> None:
        """L5a：12s 60fps MP4，timescale 15360；头 600 帧 = 256×N 格，第 600 帧起整体落后 37 格。
        夹具自己也要 -enc_time_base 1:15360（"demux" 取的是 lavfi 输入的 1/60，会把偏移取整掉）。"""
        _build(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=60:duration=12",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                "-map", "0:v", "-map", "1:a",
                "-vf", "settb=1/15360,setpts='if(lt(N,600),256*N,256*N-37)'",
                "-fps_mode", "passthrough", "-enc_time_base:v", "1:15360",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
                "-video_track_timescale", "15360", str(target)])

    def make_src_phase25(target: Path) -> None:
        """L5b：12s 25fps MKV（毫秒时基），画面比音轨晚 39ms 起——帧在 39+40j ms。"""
        plain = target.with_name(f"{target.stem}.plain.mp4")
        _build(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=12",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-t", "12", str(plain)])
        _build(["-itsoffset", "0.039", "-i", str(plain), "-i", str(plain),
                "-map", "0:v", "-map", "1:a", "-c", "copy", str(target)])
        plain.unlink(missing_ok=True)

    for tag, label, maker, ext, seg, fps_l5 in (("a", "慢漂 60fps MP4", make_src_drift, ".mp4", 10, 60),
                                                ("b", "毫秒时基 MKV 相位 0.98 格", make_src_phase25, ".mkv", 4, 25)):
        src_l5 = TMP / f"streamtest_l5{ext}"
        maker(src_l5)
        sv_l5, sa_l5 = len(_pts(src_l5, "v:0")), len(_packets(src_l5, "a:0"))
        r_old, out_old = run_l5(src_l5, seg, stb=False)
        ov_old = sorted(_pts(out_old, "v:0"))
        check(f"L5{tag} {label} 对照：编码器时基取默认的 1/帧率（修复前）→ 段边界少一帧（{len(ov_old)}/{sv_l5}）",
              r_old == "ok" and len(ov_old) == sv_l5 - 1 > 0)
        out_old.unlink(missing_ok=True)
        r_l5, out_l5 = run_l5(src_l5, seg, stb=True)
        ov_l5, oa_l5 = sorted(_pts(out_l5, "v:0")), _packets(out_l5, "a:0")
        gaps_l5 = [b - a for a, b in zip(ov_l5, ov_l5[1:])]
        check(f"L5{tag} {label}：存档 ok、视频帧数（{len(ov_l5)}）与音频包数（{len(oa_l5)}）都 = 源片"
              f"（{sv_l5}/{sa_l5}）、相邻帧间隔都在一帧 ±3ms 内（最大 {max(gaps_l5, default=0) * 1000:.1f}ms）",
              r_l5 == "ok" and len(ov_l5) == sv_l5 > 0 and len(oa_l5) == sa_l5
              and all(1 / fps_l5 - 0.003 <= g <= 1 / fps_l5 + 0.003 for g in gaps_l5))
        _verify(f"L5{tag} {label}：严格验证通过", out_l5, src_l5)
        shutil.rmtree(parts_dir(src_l5, cs_l5), ignore_errors=True)
        out_l5.unlink(missing_ok=True)
        src_l5.unlink(missing_ok=True)

    # ================= G. 真 ffmpeg：VFR 源 → MKV =================
    # 帧、音频包一个不丢，各段偏移一致。段首落进画面空洞的段（第 2、4 段，段首 3.0s /
    # 9.0s 没有帧、首帧在 4.0s / 10.0s）的 format.start_time 是音轨起点（实测 0.042 /
    # 0.032），concat 拿它当该段的偏移基准——清单时长按相邻两段的基准差补回去。想用
    # inpoint 0 钉住不行：concat 一见 inpoint 就要等所有流到位才出包，这类分片里画面
    # 首帧之前的音频整段被丢（实测 517 → 432 包）。
    make_src_vfr()
    out_g = SRC_VFR.with_name("streamtest_src_vfr.cf.archive-crf30.mkv")
    out_g.unlink(missing_ok=True)
    shutil.rmtree(parts_dir(SRC_VFR, cs), ignore_errors=True)
    r, mc_g, parts_g = _run_capturing_merge(SRC_VFR, out_g, cs, seg_secs=3)
    check("G1 VFR 源 4 段存档 ok", r == "ok")
    durs = [float(line.split()[1]) for line in parts_g.splitlines() if line.startswith("duration")]
    print("    VFR 清单时长:", durs)
    check("G1 清单时长 = 段长 ± 一个音频包（相邻分片的基准差补回去；修前 3.000 写死）、不写 inpoint",
          len(durs) == 4 and all(abs(d - 3.0) <= 0.045 for d in durs) and "inpoint" not in parts_g)
    src_v, out_v = _pts(SRC_VFR, "v:0"), _pts(out_g, "v:0")
    v_off = [b - a for a, b in zip(src_v, out_v)]
    print(f"    VFR 视频偏移 min={min(v_off) * 1000:.1f}ms max={max(v_off) * 1000:.1f}ms")
    check("G1 画面帧不丢（144 帧原样）", len(src_v) == len(out_v) == 144)
    check("G1 各段画面偏移一致（max−min ≤2ms；修前段首落空洞的段整体提前 32–42ms）",
          max(v_off) - min(v_off) <= 0.002)
    src_a, out_a = _pts(SRC_VFR, "a:0"), _pts(out_g, "a:0")
    check("G1 音频包不丢（写 inpoint 0 时 517 → 432）", len(out_a) >= len(src_a))
    check("G1 音频段边界严丝合缝（修前空洞段段首重叠 23ms、段尾空出 42ms）", _boundary_report(out_g, spec_v="a:0"))
    _verify("G1 严格验证通过（修前空洞段音频重叠 → 时间戳不单调报解码错误）", out_g, SRC_VFR)

    # ================= H. 真 ffmpeg：多音轨 + 多字幕 → MKV（处置位逐路一致） =================
    make_src_multi()
    out_h = SRC_MULTI.with_name("streamtest_src_multi.cf.archive-crf30.mkv")
    out_h.unlink(missing_ok=True)
    shutil.rmtree(parts_dir(SRC_MULTI, cs), ignore_errors=True)
    src_disp = _dispositions(SRC_MULTI)
    check("H1 夹具：第二路音轨/字幕才是 default、ass 带 forced、主画面不是 default",
          [(c[0], c[2], c[4]) for c in src_disp]
          == [("video", 0, 0), ("audio", 0, 0), ("audio", 1, 0), ("subtitle", 0, 0), ("subtitle", 1, 1)])
    r, mc_h, _ = _run_capturing_merge(SRC_MULTI, out_h, cs, seg_secs=5)
    check("H1 多音轨多字幕 MKV 分段存档 ok", r == "ok")
    _verify("H1 严格验证通过", out_h, SRC_MULTI)
    check("H1 成品处置位与源片逐路一致（修前 ffmpeg 把每类第一路标 default：a:0/s:0 抢走 a:1/s:1 的）",
          _dispositions(out_h) == [(("video", "av1") + c[2:]) if c[0] == "video" else c for c in src_disp])
    check("H1 合并命令逐路写回处置位",
          _opt(mc_h, "-disposition:a:0") == "0" and _opt(mc_h, "-disposition:a:1") == "default"
          and _opt(mc_h, "-disposition:s:1") == "default+forced")

    # 清理
    for p in (SRC, SRT, ASS, SRC_MKV_SRT, SRC_MKV_TS, SRC_VFR, SRC_MULTI, SRC_FONTS, FONT, SRC_COVER,
              SRC_TS, SRC_TS_BCAST, SRC_MP4_SHIFT,
              OUT, out_mp4, out_d, out_d2, out_e, out_i, out_g, out_h, out_j,
              SRC_TS.with_name(f"{SRC_TS.stem}.cf.archive-crf30.mkv"),
              SRC_TS_BCAST.with_name(f"{SRC_TS_BCAST.stem}.cf.archive-crf30.mkv"),
              SRC_MP4_SHIFT.with_name(f"{SRC_MP4_SHIFT.stem}.cf.archive-crf30.mkv"),
              *OUT_GEN):
        p.unlink(missing_ok=True)
    for d in (parts_dir(SRC, cs), parts_dir(SRC, cs_mp4),
              parts_dir(SRC_MKV_SRT, cs), parts_dir(SRC_MKV_SRT, cs_mp4),
              parts_dir(SRC_MKV_TS, cs), parts_dir(SRC_MKV_TS, cs_mp4),
              parts_dir(SRC_VFR, cs), parts_dir(SRC_MULTI, cs), parts_dir(SRC_FONTS, cs),
              parts_dir(SRC_TS, cs), parts_dir(SRC_TS_BCAST, cs), parts_dir(SRC_MP4_SHIFT, cs),
              *(parts_dir(g, cs) for g in (OUT, *OUT_GEN))):
        shutil.rmtree(d, ignore_errors=True)
    print()
    print("全部通过" if not fails else f"失败 {len(fails)} 项: {fails}")
    return 1 if fails else 0


def _opt(cmd: list[str], name: str) -> str:
    """合并命令里某个选项的值。"""
    return cmd[cmd.index(name) + 1]


def _write_srt() -> None:
    # 字幕事件避开 5s 段边界（1-3s / 6-9s / 11-11.5s）：边界上的事件归属会随舍入摆动
    SRT.write_text("1\n00:00:01,000 --> 00:00:03,000\nHello\n\n"
                   "2\n00:00:06,000 --> 00:00:09,000\nWorld\n\n"
                   "3\n00:00:11,000 --> 00:00:11,500\nThird\n", encoding="utf-8")


def _build(args: list[str]) -> None:
    subprocess.run([ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
                   check=True)


def make_src() -> None:
    """合成夹具 C/F：320x180@24 12s 主视频 + 44.1k 单声道音轨 + 三条 tx3g 字幕 +
    mjpeg 封面图（attached_pic）——与用户实证文件同构。每次重建（约 1s），不留旧版夹具。
    不能给封面流加 -frames:v:1 1：ffmpeg 9 会在该流配额用完时直接收工（整片只剩 1 秒）。"""
    TMP.mkdir(parents=True, exist_ok=True)
    for p in (SRC, OUT):
        p.unlink(missing_ok=True)
    shutil.rmtree(parts_dir(SRC, make_cs()), ignore_errors=True)
    _write_srt()
    _build(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=12",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
            "-f", "lavfi", "-i", "color=c=red:size=320x180:rate=1:duration=1",
            "-i", str(SRT),
            "-map", "0:v", "-map", "1:a", "-map", "3:s", "-map", "2:v",
            "-c:v:0", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-c:s", "mov_text",
            "-c:v:1", "mjpeg", "-disposition:v:1", "attached_pic",
            "-t", "12", str(SRC)])


def make_src_mkv(ass: bool = False, ts_offset: float | None = None) -> None:
    """合成夹具 D/E：MKV 源，srt 字幕（E 再加一条 ass）——字幕位置排在音轨前面，
    顺带验证成品保持源的流顺序。给了 ts_offset 就整体平移时间戳（D2：start_time > 0）。"""
    TMP.mkdir(parents=True, exist_ok=True)
    _write_srt()
    inputs = ["-i", str(SRT)]
    maps = ["-map", "0:v", "-map", "2:s"]
    if ass:
        ASS.write_text("[Script Info]\nScriptType: v4.00+\n\n[V4+ Styles]\n"
                       "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
                       "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
                       "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
                       "Alignment, MarginL, MarginR, MarginV, Encoding\n"
                       "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
                       "0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1\n\n"
                       "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, "
                       "MarginV, Effect, Text\n"
                       "Dialogue: 0,0:00:02.00,0:00:04.00,Default,,0,0,0,,Ass line\n",
                       encoding="utf-8")
        inputs += ["-i", str(ASS)]
        maps += ["-map", "3:s"]
    _build(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=12",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
            *inputs, *maps, "-map", "1:a",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "ac3", "-c:s", "srt", *(["-c:s:1", "ass"] if ass else []),
            *(["-output_ts_offset", str(ts_offset)] if ts_offset else []),
            "-t", "12", str(SRC_MKV_TS if ts_offset else SRC_MKV_SRT)])


def make_src_shifted(target: Path, offset: float | None = None) -> None:
    """合成夹具 K：12s 源片写进 target（按扩展名定容器）；给了 offset 就整体平移时间戳。
    MPEG-TS 的 muxer 默认起点就是 1.4s，不用平移。"""
    TMP.mkdir(parents=True, exist_ok=True)
    _build(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=12",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
            "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
            *(["-output_ts_offset", str(offset)] if offset else []),
            "-t", "12", str(target)])


def make_src_fonts() -> None:
    """合成夹具 J：MKV 源 = 主视频 + 音轨 + 字体附件 + Matroska 封面附件——"带字幕字体的
    MKV 再存档一代"或 mkvmerge 封过封面的文件长这样。字体内容无所谓，只看名字与 MIME。"""
    TMP.mkdir(parents=True, exist_ok=True)
    FONT.write_bytes(b"\x00" * 2048)
    _build(["-f", "lavfi", "-i", "color=c=red:size=160x90:rate=1:duration=1",
            "-frames:v", "1", str(SRC_COVER)])
    _build(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=6",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
            "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-attach", str(FONT), "-metadata:s:t:0", "mimetype=application/x-truetype-font",
            "-metadata:s:t:0", "filename=font.ttf",
            "-attach", str(SRC_COVER), "-metadata:s:t:1", "mimetype=image/jpeg",
            "-metadata:s:t:1", "filename=cover.jpg",
            "-t", "6", str(SRC_FONTS)])


def make_src_vfr() -> None:
    """合成夹具 G：VFR——每 2 秒丢 1 秒画面（[0,1)、[2,3)、… 有帧，共 144 帧），
    音轨 AAC 连续（预滚 0.023s）。3 秒一段时第 2、4 段的段首（3.0s、9.0s）落在
    没有帧的空洞里，首帧分别在 1.0s 之后。"""
    TMP.mkdir(parents=True, exist_ok=True)
    _build(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=12",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
            "-map", "0:v", "-map", "1:a",
            "-vf", "select='lt(mod(t,2),1)'", "-fps_mode", "vfr",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-t", "12", str(SRC_VFR)])


def make_src_multi() -> None:
    """合成夹具 H：MKV 源，6s 主视频 + 两路音轨 + srt/ass 两路字幕，处置位各不相同
    （第二路才是 default、ass 带 forced）——处置位是否逐路写回一试便知。"""
    TMP.mkdir(parents=True, exist_ok=True)
    _write_srt()
    _build(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=6",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
            "-i", str(SRT), "-i", str(SRT),
            "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "2:s", "-map", "3:s",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "ac3", "-c:s", "srt", "-c:s:1", "ass",
            "-disposition:a:0", "0", "-disposition:a:1", "default",
            "-disposition:s:0", "0", "-disposition:s:1", "default+forced",
            "-t", "6", str(SRC_MULTI)])


if __name__ == "__main__":
    raise SystemExit(main())
