"""分段存档编排：切片 → 逐段直编（断点续跑/暂停）→ concat 合并 → 三项验证。

分片目录 = {源同目录}/{stem}.cf.parts-crf{N}-{container}/：
  part{N:04d}.{ext}  每段成品（crf30 段长约 600s，段长常量 SEG_SECS）
  manifest.json      任务指纹（源/设置），续跑时校验；段进度记录
分片只取决于源片与编码参数，恒落源片目录——成品可以写到别处（out_path 由
调用方按输出设置解析，见 output.py），改了输出目录/文件名不影响断点续跑。
合并 = concat 流拷贝 + 从源片回挂章节/全局元数据（要换编码的字幕流不进分片，
也在这一步直接从源片转码挂回，见 codec.stream_overrides）；验证只对合并成品做
（全量解码才是真保证）。任何失败/放弃 → 成品与分片目录一起删（沿用存档
失败生命周期）；暂停 → 保留分片，重开软件加入同一源片自动续跑。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from fractions import Fraction
from pathlib import Path
from typing import NamedTuple

from .segment_receipts import PartReceipt, context_key, decode_resume_stream, file_id, is_linklike, receipt_context
from .encode_metrics import RecentRate
from .codec import (CodecSettings, canvas_size, StreamPlan, audio_args, build_encode_config_kwargs, is_svt_8k_error,
                    stream_overrides, svtav1_fix_preset)
from .ffutils import VideoInfo, ffmpeg, ffprobe, probe, probe_streams, SUBPROC_FLAGS
from .output import OutputError, ensure_output_dir, path_key, same_file
from .pipeline import (EncodeConfig, PassthroughCanceled, SEEK_BACK, SilentTermination,
                       encode_cmd, run_passthrough)

SEG_SECS = 600        # 段长定版（秒）：段边界重编码代价与续跑粒度的平衡
# SEEK_BACK（双 -ss 的关键帧回退窗口）定义在 pipeline，经上面的 import 在本模块可用
# 分段边界的切法改过（名义时长 → 按编码器网格与各路流时基选的安全位置，见 _plan_cuts）：
# 新旧分片的边界不重合，混用会在接缝处重复/丢失内容——进任务指纹，让旧分片自动作废
_CUTS_REV = 3
_TAIL_REV = 1         # 末段改为解码至 EOF；旧缓存只需重编末段，不让前面数小时的分片作废
_GRID_FRAMES = 16     # 干跑量网格时空跑多少帧（反推首帧相位用）
_SEEK_GRID_MAX = 5.0  # 各路流时基的公共周期超过这么多秒就不对齐寻址点（时基互质得厉害的罕见源片）
_US = 1_000_000


def parts_dir(src: Path, cs: CodecSettings) -> Path:
    suffix = f"-blur{cs.canvas_blur}" if cs.canvas_blur else ""
    if cs.canvas_blur:
        return src.with_name(f"{src.stem}.cf.parts-hq-{cs.container}{suffix}")
    return src.with_name(f"{src.stem}.cf.parts-crf{cs.crf}-{cs.container}{suffix}")


def _manifest_path(d: Path) -> Path:
    return d / "manifest.json"


def _write_manifest(d: Path, fingerprint: dict, total: int) -> None:
    target = _manifest_path(d)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=d, prefix=".manifest.",
                                         suffix=".tmp", delete=False) as f:
            tmp = Path(f.name)
            json.dump({**fingerprint, "total_segments": total}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, target)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _migrate_tail(pd, manifest, total, ext):
    if manifest.get("tail_rev") == _TAIL_REV:
        return
    old = pd / f"part{total - 1:04d}{ext}"
    old.unlink(missing_ok=True)
    old.with_name(old.name + ".checked.json").unlink(missing_ok=True)
    # This migration must be durable even if the caller immediately pauses again.
    # Remove the incompatible bytes BEFORE atomically publishing the new revision.
    _write_manifest(pd, {**manifest, "tail_rev": _TAIL_REV}, total)


def fingerprint(src: Path, cs: CodecSettings, info: VideoInfo) -> dict:
    """任务指纹：任何影响输出的设置或源变化都会使旧分片失效。"""
    return {"src": str(src), "src_size": src.stat().st_size,
            "src_mtime": int(src.stat().st_mtime),
            "duration": round(info.duration, 3),
            "crf": cs.crf, "container": cs.container,
            "bit_depth": cs.bit_depth, "preset": cs.preset,
            **({"canvas_blur": cs.canvas_blur, "canvas": list(canvas_size(info.width, info.height, info.rotation))} if cs.canvas_blur else {}),
            "cuts": _CUTS_REV}


def _segment_done(part: Path, expect: float, *, receipt=None, stopped=lambda: False, log=None) -> bool:
    """完成段判定：能 probe 且时长与期望差 <1s（防半截文件冒充）。"""
    if not part.exists() or part.stat().st_size == 0:
        return False
    try:
        initial = file_id(part)
        if receipt:
            hit = receipt.lookup(stopped)
            if hit is not None:
                if hit and log:
                    log(f"  {part.name}：与上次完整解码通过的分段逐字节一致")
                return hit
        if stopped():
            return False
        from .verify import probe_stream_meta
        probe_stream_meta(part)
        code, clean = decode_resume_stream(
            [ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error",
             "-i", str(part), "-f", "null", "-"], stopped, SUBPROC_FLAGS)
        if code != 0:
            return False
        import json
        from .ffutils import ffprobe
        r = subprocess.run(
            [ffprobe(), "-v", "error", "-show_entries", "format=duration",
             "-of", "json", str(part)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", **SUBPROC_FLAGS)
        dur = float(json.loads(r.stdout)["format"]["duration"])
        ok = abs(dur - expect) < 1.0 and file_id(part) == initial and not stopped()
        if ok and receipt and clean:
            receipt.record(initial, stopped)
        return ok
    except Exception:  # noqa: BLE001
        return False


def _first_pts(part: Path, select: str | None = None) -> float | None:
    """分片开头（前 64 个包）里最早的 timestamp（秒）；给了 select（如 "v:0"）就取那一路
    的第一个包。量不到返回 None。

    源片音轨以负 timestamp 开头（AAC 预滚外露，ffmpeg 重封装过的 MP4 常见）时分片
    保留着负起点，合并时 muxer 会把所有流整体后移到 0 起（`-avoid_negative_ts disabled`
    也拦不住，MKV/MP4 目标皆然）。ffprobe 的 start_time 把它钳成 0 看不出来，所以要读包。"""
    try:
        r = subprocess.run(
            [ffprobe(), "-v", "error", *(["-select_streams", select] if select else []),
             "-read_intervals", "%+#64",
             "-show_entries", "packet=pts_time,dts_time", "-of", "csv=p=0", str(part)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", **SUBPROC_FLAGS)
        lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
        if select:
            try:
                return float(lines[0].split(",")[0])
            except (IndexError, ValueError):
                return None
        ts: list[float] = []
        for line in lines:
            for tok in line.split(","):      # N/A（封面图）与行尾空项跳过
                try:
                    ts.append(float(tok))
                except ValueError:
                    pass
        return min(ts) if ts else None
    except Exception:  # noqa: BLE001  量不到就当不平移，最坏是字幕差几十毫秒
        return None


def _part_start(part: Path) -> float:
    """分片的 format.start_time：concat 清单没写 inpoint 时就拿它当这一段的时间基准
    （输出时间 = 段偏移 + 包时间 − start_time）。CFR 分片都是 0；VFR 源某段段首恰好
    没有画面帧时它是音轨起点（实测 0.042s）。量不到按 0。"""
    try:
        r = subprocess.run(
            [ffprobe(), "-v", "error", "-find_stream_info", "-show_entries",
             "format=start_time", "-of", "csv=p=0", str(part)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", **SUBPROC_FLAGS)
        return float(r.stdout.strip())
    except (ValueError, OSError, subprocess.SubprocessError):
        return 0.0


def _part_encode(cs: CodecSettings, plan: StreamPlan) -> EncodeConfig:
    """分片的编码配置：与存档参数一致，但音轨一律原样拷贝（分片里的音轨只用来定各段的
    时间基准）。要转码的音轨在合并时直接从源片整条一次编（见 merge_cmd）：每段各起一个
    音频编码器的话，每个段边界多出一个编码器预滚包——那 20 多毫秒被编码器预热（静音）
    顶掉、时间戳倒退，成品音频逐段越走越晚；而在合并里重编分片那份也不行，流拷贝的分片
    个个带着源片的 CodecDelay，解复用器给每个分片的首包挂"跳过 1024 采样"（见
    codec.stream_overrides）。"""
    return EncodeConfig(**{**build_encode_config_kwargs(cs, map_all=True), "audio_args": ["-c:a", "copy"]},
                        stream_args=plan.seg_args, canvas_blur=cs.canvas_blur,
                        main_video=plan.main_video, bit_depth=cs.bit_depth)


class _Grid(NamedTuple):
    """开工前干跑量到的编码器时间网格与源片视频头几帧的位置。"""
    fr: float                          # 网格每秒格数（= 帧率）
    phase: float                       # 第 3 帧的精确格位置（格）
    quantum: float                     # 视频流时基一格的秒数；0 = 量不到
    frames: tuple[int, ...]            # 头几帧在视频流时基上的格位置（即它们的 pts）
    enc_tb: tuple[int, int]            # 编码器时基（分子, 分母）
    tb: tuple[int, int] | None         # 视频流时基（分子, 分母）


def _video_grid(src: Path, encode: EncodeConfig) -> _Grid | None:
    """问 ffmpeg：这份源片进存档编码器时用的时间网格，连同头几帧的位置（见 _Grid）。

    ffmpeg 送帧进编码器前把时间戳取整到编码器时基（1/帧率），调试行
    `filter -> pts:… exact:… time_base:…` 里的 exact 就是取整前的格位置；同一帧之前的那行
    `filter_raw -> pts:… time_base:…` 是它在视频流时基上的原始 pts。这里用与正式分段
    **完全相同的映射与编码参数**空跑十几帧到 null（映射不一样，ffmpeg 的时间轴原点就不
    一样），读它自己报的数，不去猜它怎么选时基。量不到（调试行格式变了 / 源片解不出
    画面）返回 None，调用方按名义时长切。

    干跑不带 stream_time_base：这里要量的正是 ffmpeg 默认给编码器的网格（1/帧率）与
    首帧相位；正式分段把编码器时基改成源流时基（run_segmented），帧的格位置不受影响。"""
    try:
        r = subprocess.run(
            encode_cmd(src, encode, log_options=["-loglevel", "debug", "-debug_ts"],
                       output=["-t", "2.0", "-frames:v", str(_GRID_FRAMES), "-f", "null", "-"]),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, **SUBPROC_FLAGS)
    except (OSError, subprocess.SubprocessError):
        return None
    # 只认视频过滤链（[vf#…]）的行：音轨转码时音频链（[af#…]）也打同名调试行，时基是采样率
    hits = re.findall(r"\[vf#[^\]]*\] filter -> pts:-?\d+ pts_time:-?[\d.]+ exact:(-?[\d.]+) "
                      r"time_base:(\d+)/(\d+)", r.stderr)
    raws = re.findall(r"\[vf#[^\]]*\] filter_raw -> pts:(-?\d+) pts_time:-?[\d.]+ time_base:(\d+)/(\d+)",
                      r.stderr)
    if not hits or int(hits[0][1]) == 0:
        return None
    enc_num, enc_den = int(hits[0][1]), int(hits[0][2])     # 时基 num/den 秒一格 → 每秒 den/num 格
    exact = float(hits[min(2, len(hits) - 1)][0])           # 取第 3 帧：首帧的相位偶有编辑列表残留
    tb = (int(raws[0][1]), int(raws[0][2])) if raws and int(raws[0][2]) else None
    quantum = tb[0] / tb[1] if tb else 0.0
    return _Grid(enc_den / enc_num, exact, quantum, tuple(int(x[0]) for x in raws[:_GRID_FRAMES]),
                 (enc_num, enc_den), tb)


def _ticks(us: int, time_base: tuple[int, int]) -> int:
    """us 微秒在该时基下的整数格数——与 ffmpeg 的 av_rescale_q 同款：就近取整、半格远离零。"""
    num, den = time_base
    return (2 * us * den + num * _US) // (2 * num * _US)


class _FrameModel:
    """按「固定帧率 + 时间戳就近取整到流时基」预测源片里每一帧的格位置（视频流时基）。

    源片的帧时间戳本来就是把 t0 + j·帧周期 取整到流时基存下来的（MKV 毫秒时基、MP4 的
    timescale 不是帧率整数倍时都是）。干跑量到头几帧后，首帧相位 t0 的可行区间就定下来
    了；某一帧在这个区间两端的预测一致，它的格位置就是确定的——段边界可以贴着它放。
    预测不了（头几帧对不上这个模型：时间戳抖动不规则 / 量不到流时基）时 next_frame_us
    返回 None，调用方退回保守余量。"""

    def __init__(self, grid: _Grid, shift: float) -> None:
        self.ok = False
        self.ticks_per_frame = 0.0
        self.tick_us = 0.0
        self.shift_ticks = Fraction(0)
        self.lo = self.hi = Fraction(0)
        if not grid.tb or grid.quantum <= 0 or len(grid.frames) < 3:
            return
        enc_num, enc_den = grid.enc_tb
        num, den = grid.tb
        self.step = Fraction(enc_num * den, enc_den * num)   # 每帧多少格
        if self.step <= 0:
            return
        self.tick_us = num * _US / den                       # 流时基一格多少微秒
        self.ticks_per_frame = float(self.step)
        self.den, self.num = den, num
        self.shift_ticks = Fraction(math.floor(shift / grid.quantum + 0.5))   # -itsoffset 落到格上就是这个数
        half = Fraction(1, 2)
        for skip in (0, 1):                   # 首帧时间戳对不上就丢掉它再试（编辑列表残留）
            lo = hi = None
            for j, e in enumerate(grid.frames[skip:]):
                jc = j * self.step
                a, b = Fraction(e) - half - jc, Fraction(e) + half - jc
                lo = a if lo is None else max(lo, a)
                hi = b if hi is None else min(hi, b)
            self.lo, self.hi = lo, hi
            if lo is not None and lo < hi:
                break
        self.ok = self.lo is not None and self.lo < self.hi

    def _pos(self, j: int, t0: Fraction) -> int:
        """首帧相位为 t0 时第 j 帧的格位置（就近取整）。"""
        x = t0 + j * self.step + Fraction(1, 2)
        return x.numerator // x.denominator

    def next_frame_us(self, b: float) -> int | None:
        """源片时间 b（秒，平移前）起的第一帧，在平移后时间轴上的微秒位置；预测不了给 None。

        首帧相位只能定到一个区间：区间两端算出的首帧位置不同（最多差一格）时取较早的——
        这一帧归下一段、在 pts 0 出现；实际在晚一格的话，下一段的画面就跟着晚一格
        （毫秒时基 = 1ms，远在字幕对齐的容差里）。"""
        if not self.ok:
            return None
        bt = Fraction(round(b * _US), _US) * self.den / self.num     # b 折成格
        j = max(0, math.floor(float((bt - self.hi) / self.step)) - 1)
        while self._pos(j, self.lo) < bt:
            j += 1
        first = self._pos(j, self.lo)
        while j > 0 and self._pos(j - 1, self.hi) >= bt:             # 相位靠后时前一帧就够晚了
            j -= 1
        first = min(first, self._pos(j, self.hi))
        return math.floor((first + self.shift_ticks) * self.num * _US / self.den) - 1   # 贴着它前 1 微秒


def _plan_cuts(nominal: list[float], grid: _Grid) -> tuple[list[float], float]:
    """给每条名义段边界定一个 ffmpeg 能精确切开的时刻。nominal = 各边界离段 0 起点的秒数
    （不含 0），grid = 干跑量到的网格。返回 (各边界秒数, 时间平移量秒)，都是平移后时间轴
    上的值。

    ffmpeg 分段的三条判定（9.x，按源码与实测）：
    - 段首（重编码的流）：输出侧 -ss 的值先取整到该路流的时基，帧的原始时间戳 ≥ 它才要；
    - 段尾（重编码的流）：送进编码器前每帧时间戳就近取整到编码器时基，取整后的段内时间
      ≥ -t 即停。正式分段的编码器时基 = 源流时基（-enc_time_base:v demux，见
      pipeline.encode_cmd 的 stream_time_base），取整不动时间戳：切点那格之前的帧 -t 都留
      （差整整一格，远大于 -t 按微秒写的舍入），恰好在切点那格上的帧则随 -t 的微秒舍入
      两可——由下面视频链的 trim 兜住；
    - 流拷贝的流（音轨、原样保留的字幕）：按微秒精确比——第一道拿包的整数 pts 去比取整后
      的阈值，整数 pts 只要在切点之后就必然过得了（与取整方向无关），第二道 dts ≥ 切点。
    编码器时基若是默认的 1/帧率（2026-12-31 之前就是这样），段首按原始时间、段尾按取整后
    的时间，切点下方半格（半帧）之内的帧两边结论相反：过得了本段的 trim、取整后却到了界上
    （本段的 -t 已经停了），下一段又嫌它早——两边都不要，丢一帧。时间戳不在帧率网格上的源片
    就会撞上：帧周期 256.005 格的慢漂（4K60 录屏，600s 边界处相位差 −37 格）、时间戳跳变、
    VFR——头几帧量出的网格外推到段边界，帧就落进了这半格。

    做法：
    - 先用 -itsoffset 把首帧对到整格附近（shift；只平移时间轴、不动音画相对关系）。
      -itsoffset 会被 ffmpeg 量化到视频流时基，所以这里就先量化；
    - 每条边界贴着「下一段首帧」放（首帧前 1 微秒）：这一帧归下一段、在 pts 0 出现，第 2 段
      起的画面与源片分毫不差，挂回的字幕不会错位。首帧位置由 _FrameModel 按干跑量到的头
      几帧预测；预测不了就退到离预计位置一格（流时基）之前，画面最多早一帧；
    - 每段视频链挂 trim=end_pts，阈值与下一段 -ss 取整后的阈值是同一个时基格（输入寻址点取
      各路流时基公共周期的整数倍，两段的帧时间戳才对得齐）：每帧要么过 trim 留在本段、要么
      过 -ss 归下一段，恰好一段。帧的完整性不依赖帧落在网格上——预测准不准只决定第 2 段
      起点落在哪里（预测偏了，下一段画面就不从 pts 0 开始，最多早一帧）。"""
    fr, phase, quantum = grid.fr, grid.phase, grid.quantum
    q = quantum * fr                                   # 流时基一格折成多少网格格
    f = phase - math.floor(phase)
    ideal = (1.0 - f) / fr if f > 1e-6 else 0.0
    shift = math.floor(ideal / quantum + 0.5) * quantum if quantum > 0 else ideal
    lattice = 1.0 + (shift - ideal) * fr               # 平移后第 j 帧的预计格位置 = lattice + j（±抖动）
    model = _FrameModel(grid, shift)
    cuts = []
    for b in nominal:
        us = model.next_frame_us(b)
        if us is None:                                 # 预测不了：离预计首帧一格之前
            m = round((b + shift) * fr - lattice)
            us = math.floor((lattice + m - q - 1e-3) * _US / fr) - 1
        cuts.append(us / _US)
    return cuts, shift


def _seek_grid(time_bases) -> float | None:
    """各路流时基的最小公共周期（秒）。分段编码的输入寻址点取它的整数倍，ffmpeg 给每路流
    加的时间平移就都是整数格——同一路流在相邻两段里的时间戳严格对齐，段尾 trim 与下一段
    -ss 才是同一个阈值。量不到时基、或公共周期长过 _SEEK_GRID_MAX 秒（时基互质得厉害）
    返回 None，退回普通的回退寻址。"""
    nums, dens = [], []
    for tb in time_bases:
        if not tb or tb[0] <= 0 or tb[1] <= 0:
            return None
        nums.append(int(tb[0]))
        dens.append(int(tb[1]))
    if not nums:
        return None
    grid = math.lcm(*nums) / math.gcd(*dens)
    return grid if 0 < grid <= _SEEK_GRID_MAX else None


def _seek_point(start: float, grid: float | None) -> float:
    """分段编码第一跳的寻址点（秒）：默认退后 SEEK_BACK；有公共周期时取它的整数倍
    （离默认位置不超过半个周期），且必须落在本段起点之前。"""
    if start <= SEEK_BACK:
        return 0.0
    back = start - SEEK_BACK
    if grid:
        back = round(back / grid) * grid
        if back >= start:
            back -= grid
    return max(back, 0.0)


def _extract_cover(src: Path, n_video: int, img: Path) -> bool:
    """把源片里第 n_video 路视频（封面图）的字节原样抽成图片文件（流拷贝不重编码）。"""
    try:
        r = subprocess.run(
            [ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(src), "-map", f"0:v:{n_video}", "-c:v", "copy",
             "-frames:v", "1", "-f", "image2", str(img)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", **SUBPROC_FLAGS)
        return r.returncode == 0 and img.exists() and img.stat().st_size > 0
    except OSError:
        return False


def _plan_digest(plan: StreamPlan) -> str:
    """逐流计划的指纹：段/合并参数一变就不同（进任务指纹，让旧分片自动作废）。"""
    return hashlib.sha1(" ".join(plan.seg_args + plan.merge_args).encode()).hexdigest()[:10]


def _check_subtitle_transcode(src: Path, plan: StreamPlan) -> str | None:
    """合并时要从源片转码的字幕流，开工前先干跑一遍（只读字幕轨：MP4 的 demuxer
    直接跳过视频/音频样本，3.8GB 的片子实测 0.12s）。转不了——比如位图字幕遇上
    MP4 的 mov_text——就地报人话；否则要等全部段编完、合并时才失败，还得把分片清掉。
    返回 None = 都能转。"""
    for n_sub, codec, target in plan.transcoded_subs:
        r = subprocess.run(
            [ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(src), "-map", f"0:s:{n_sub}", "-c:s", target, "-f", "null", "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", **SUBPROC_FLAGS)
        if r.returncode != 0:
            detail = (r.stderr or "").strip().splitlines()
            return (f"第 {n_sub + 1} 路字幕（{codec}）无法转为 {target}：\n"
                    + "\n".join(detail[-5:]))
    return None


def _check_audio_transcode(src: Path, cs: CodecSettings) -> str | None:
    """合并时要从源片整条转码的音轨，开工前先干跑开头两秒（解码 → 目标编码）。解不了/编不了
    就地报人话；否则要等全部段编完、合并时才失败，分片还得清掉。返回 None = 没问题。"""
    r = subprocess.run(
        [ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-i", str(src), "-map", "0:a", "-t", "2", *audio_args(cs), "-f", "null", "-"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", **SUBPROC_FLAGS)
    if r.returncode != 0:
        detail = (r.stderr or "").strip().splitlines()
        return "音轨无法解码并转为 AAC：\n" + "\n".join(detail[-5:])
    return None


def run_segmented(
    info: VideoInfo,
    src: Path,
    out_path: Path,
    cs: CodecSettings,
    *,
    seg_secs: int = SEG_SECS,   # 段长（秒）；测试用小段
    cancel_check=None,          # -> True：立即终止当前段并放弃（删分片）
    pause_check=None,           # -> True：当前段跑完后暂停（保留分片）
    progress_cb=None,           # progress_cb(done_s, total_s)（整片口径）
    fps_cb=None,                # 当前编码尝试的近 8 秒吞吐；不含已缓存段与恢复等待
    log_cb=None,                # log_cb(str)
    on_process=None,            # on_process(proc)：每段 ffmpeg 启动后回调
    stage_callback=None,        # stage_callback(label)：供 GUI/CLI 清理跨阶段的状态
) -> str:
    """返回 "ok" | "pause" | "fail"。失败时成品与分片目录均已删除。"""

    def log(msg: str):
        if log_cb:
            log_cb(msg)

    # 统一绝对路径：concat 列表条目相对列表文件解析，混用相对路径会双拼
    src = Path(src).resolve()
    out_path = Path(out_path).resolve()
    # 最后防线（GUI/API/CLI 入口已各自预检）：成品落点就是源片时，下面的失败清理
    # 与合并 `-y` 都会动到源片——此时什么都还没写，直接抛出、绝不进清理路径
    if same_file(src, out_path):
        raise OutputError(f"输出路径与源文件相同（归档不能覆盖源片）：{out_path}")
    if cs.canvas_blur:
        # AV1 控件的历史值不应使无损分片失效。
        cs.crf, cs.preset = 30, 4
    pd = parts_dir(src, cs)
    if is_linklike(pd) or (pd.is_dir() and any(is_linklike(entry) for entry in pd.iterdir())):
        raise OutputError("分片缓存包含链接或重解析点，已停止以免读写其他文件。")
    if path_key(out_path).startswith(path_key(pd) + os.sep):
        # 合并成功后分片目录会被整个清掉——成品放进去（含再嵌套子目录）等于白编
        raise OutputError(f"成品不能放在本源片的分片目录里：{out_path}")
    if stage_callback:
        stage_callback("编码准备")
    encoding_started = False

    # ---- 8K 级 preset 主动上调（与单文件路径同款） ----
    roi_width = (info.height if info.rotation % 180 == 90 else info.width) if cs.canvas_blur else 0
    size = canvas_size(info.width, info.height, info.rotation) if cs.canvas_blur else (info.width, info.height)
    if cs.canvas_blur:
        log(f"背景模糊 {cs.canvas_blur} 档 · {size[0]}×{size[1]} · 主体等比居中")
    svt_fixed, svt_bumped = svtav1_fix_preset(cs.preset, *size)
    if svt_bumped and not cs.canvas_blur:
        cs.preset = svt_fixed
        log(f"⚠ {size[0]}x{size[1]} 为 8K 级分辨率，SVT-AV1 自动上调 preset{cs.preset}")

    total_dur = info.duration
    n_segments = max(1, -(-int(total_dur * 10) // int(seg_secs * 10)))  # 向上取整
    # ---- 逐流修正（流布局只探一次、全程复用）：`-c:v libsvtav1` / `-c:s copy` 是
    #      同类所有流通用的，而只有主视频轨该重编——封面图原样 copy；要换编码的
    #      字幕流不进分片、合并时直接从源片转码挂回（机制与原因见
    #      codec.stream_overrides）。探测失败就按通用策略走（不比没有修正更差） ----
    plan = StreamPlan()
    streams = []
    try:
        streams = probe_streams(info.path)
        plan = stream_overrides(streams, cs)
    except Exception as e:  # noqa: BLE001  增强路径：拿不到流布局不该挡住编码
        log(f"⚠ 流布局探测失败，按通用策略编码：{e}")
    for note in plan.notes:
        log(f"ℹ {note}")
    if plan.transcoded_subs:
        log("先干跑一遍要转码的字幕（转不了就不开工）…")
        bad = _check_subtitle_transcode(src, plan)
        if bad:
            log(f"[错误] {src.name}: {bad}")
            return "fail"          # 什么都还没编，分片/成品都没动
    if plan.audio_from_source:
        log("先干跑一遍音轨转码（转不了就不开工）…")
        bad = _check_audio_transcode(src, cs)
        if bad:
            log(f"[错误] {src.name}: {bad}")
            return "fail"

    # ---- 段边界：落在 ffmpeg 能精确切开的位置（机制见 _plan_cuts）。单段不用切；量不到
    #      网格按名义时长切。末段一律到源片结尾——n_segments 按十分之一秒截断向上取整，
    #      时长比段长整数倍多出不到 0.1s 时，按名义边界算末段会把这一截漏掉 ----
    nominal = [min((i + 1) * seg_secs, total_dur) for i in range(n_segments - 1)]
    grid = None
    if nominal:
        # 干跑与正式分段同一套映射/编码参数，只把主视频以外的视频轨负映射掉（否则各路
        # 视频的调试行混在一起）；时间轴原点由音视频等主流决定，不受影响
        others = [a for k in range(sum(st.codec_type == "video" for st in streams)) if k != plan.main_video
                  for a in ("-map", f"-0:v:{k}")]
        dry = _part_encode(cs, plan)
        dry.canvas = size
        dry.roi_width = roi_width
        dry.stream_args = [*plan.seg_args, *others]
        grid = _video_grid(src, dry)
    if nominal and grid is None:
        log("ℹ 量不到源片的编码器时间网格，段边界按名义时长切（第 2 段起画面不从 0 开始；帧数不受影响）")
    # 数据流不进分片（-dn），它们的时基不用管
    tbs = [st.time_base for st in streams if st.codec_type != "data" and st.time_base]
    cuts, offset = _plan_cuts(nominal, grid) if grid else (nominal, 0.0)
    seg_bounds = [0.0, *cuts, total_dur + offset]     # 各段起止（平移后的时间轴）
    seek_grid = _seek_grid(tbs)
    # 要重编的视频轨（类型内序号）：编码器时基跟随源流时基——段尾 -t 与视频链 trim、下一段 -ss
    # 在同一个时基上比（见 pipeline.encode_cmd 的 stream_time_base）。其中量到时基的再挂视频链
    # trim=end_pts 精确截到下一段起点；原样 copy 的（封面图）不能挂过滤器，仍由 -t 卡。
    # 流布局探测不到时按主视频轨（第 0 路）算，与通用策略一致
    seg_args = plan.seg_args or []
    copied = {int(a.split(":")[2]) for n, a in enumerate(seg_args)
              if a.startswith("-c:v:") and n + 1 < len(seg_args) and seg_args[n + 1] == "copy"}
    videos = [st for st in streams if st.codec_type == "video"]
    enc_tb_videos = [k for k, st in enumerate(videos) if k not in copied] or [plan.main_video]
    enc_videos = [(k, st.time_base) for k, st in enumerate(videos) if k not in copied and st.time_base]

    fp = fingerprint(src, cs, info)
    src_id = file_id(src)
    settings_id = cs.to_dict()
    if cs.canvas_blur:
        settings_id["high_fidelity"] = True  # 兼容已生成的高保真分片
    if not cs.canvas_blur:
        settings_id.pop("canvas_blur", None)  # 保持旧版分片凭据可用
    if plan.seg_args or plan.merge_args:
        # 逐流处理方式决定了分片里装了什么（封面轨是 copy 还是重编、哪些字幕轨
        # 没进分片）：处理方式一变旧分片就不能混用——把计划本身摘一笔进指纹，
        # 以后改计划，旧分片自动作废
        fp["plan"] = _plan_digest(plan)

    # ---- 续跑判定 ----
    done: set[int] = set()
    audio_in_parts = False        # 源音轨放不进目标容器时置真：音轨退回在分片里转码
    if pd.exists():
        try:
            m = json.loads(_manifest_path(pd).read_text(encoding="utf-8"))
            same = (all(m.get(k) == v for k, v in fp.items())
                    and m.get("source_id", src_id) == src_id
                    and m.get("settings", settings_id) == settings_id
                    and m.get("boundaries", seg_bounds) == seg_bounds)
        except Exception:  # noqa: BLE001
            same = False
        if same and m.get("total_segments") == n_segments:
            # 老版本用容器时长截末段。它即使少最后一帧也会通过时长容差，
            # 故先清掉不兼容的末段，再写新 manifest；中途二次暂停也不能把旧尾段标成新版。
            _migrate_tail(pd, m, n_segments, cs.ext())
            audio_in_parts = bool(m.get("audio_in_parts"))
            if audio_in_parts:
                fp["audio_in_parts"] = True  # 再次暂停时也要保留已经回退的编码路线
            def stopped():
                return bool((cancel_check and cancel_check()) or (pause_check and pause_check()))
            has_parts = any((pd / f"part{i:04d}{cs.ext()}").is_file() for i in range(n_segments))
            cache_context = (receipt_context(src_id, fp, settings_id, seg_bounds, plan.seg_args,
                                             plan.merge_args, audio_in_parts, _TAIL_REV, ffmpeg, ffprobe, stopped)
                             if has_parts and not stopped() else None)
            log("续跑检查：核对已有分段；未留存完整解码凭据的分段需要先解码。")
            for i in range(n_segments):
                if cancel_check and cancel_check():
                    _cleanup(pd, out_path)
                    raise PassthroughCanceled()
                if pause_check and pause_check():
                    return "pause"
                part = pd / f"part{i:04d}{cs.ext()}"
                if file_id(src) != src_id:
                    raise OutputError("分段检查期间源文件发生变化。已停止恢复，未改动源文件。")
                receipt = (PartReceipt(part, context_key([cache_context, i]), lambda: file_id(src) == src_id)
                           if cache_context else None)
                if _segment_done(part, seg_bounds[i + 1] - seg_bounds[i],
                                 receipt=receipt, stopped=stopped, log=log):
                    done.add(i)
            log(f"发现未完成存档：{len(done)}/{n_segments} 段有效，"
                f"{'将继续' if len(done) < n_segments else '全部有效，直接合并'}")
        else:
            log("分片目录存在但设置/源片已变化（或程序更新了分片处理方式），"
                "忽略旧分片重新开始")
            for f in pd.iterdir():
                f.unlink(missing_ok=True)

    pd.mkdir(parents=True, exist_ok=True)
    if file_id(src) != src_id:
        raise OutputError("源文件发生变化，不能复用本次检查结果。")
    fp.update(source_id=src_id, settings=settings_id, boundaries=seg_bounds)
    fp["tail_rev"] = _TAIL_REV
    _write_manifest(pd, fp, n_segments)

    # ---- 逐段编码 ----
    for i in range(n_segments):
        if cancel_check and cancel_check():
            _cleanup(pd, out_path)
            raise PassthroughCanceled()
        if pause_check and pause_check():
            return "pause"
        if i in done:
            continue
        if not encoding_started:
            encoding_started = True
            if stage_callback:
                stage_callback("分段编码")
        seg_start, seg_end = seg_bounds[i], seg_bounds[i + 1]
        seg_len = seg_end - seg_start
        # 末段不挂 -t，一路编到源片结尾（单段任务同理）：段尾 -t 按「≥ 即停」判，而源片的
        # 容器时长常常不等于末帧位置——末帧时间戳 = 时长（实测 1.mp4 的 60s 样本）甚至比时长
        # 还多一帧（截断过的 MP4）时，-t 取段长或段长加一帧都会把片尾裁掉。多出来的东西
        # （预滚之外的音频包等）合并时由钳制兜底
        last = i == n_segments - 1
        seg_dur = None if last else seg_len
        part = pd / f"part{i:04d}{cs.ext()}"
        log(f"▶ 段 {i + 1}/{n_segments}（{seg_start:.0f}-{seg_end:.0f}s）")
        t0 = time.perf_counter()
        result = None
        last_prog_emit = [0.0]                   # 进度信号节流（10Hz）：
        # ffmpeg -progress 每帧一个 out_time 块（60fps 源=60 次/s），逐帧透传会让
        # GUI 进度条 60Hz 重绘 + 托盘 tooltip Shell 调用 + CLI \r 刷新全链高占用。
        # 10Hz 对进度条足够平滑，开销降 6 倍。段首强制透传一次。
        last_prog_emit[0] = 0.0
        try:
            for attempt in range(2):
                encode = _part_encode(cs, plan)
                encode.canvas = size
                encode.roi_width = roi_width
                if audio_in_parts:
                    encode.audio_args = audio_args(cs)    # 源音轨放不进目标容器：只能在分片里转码
                base = (i * seg_secs) if i else 0    # 进度口径：整片时间
                rate = RecentRate(time.perf_counter())
                def on_frames(frames):
                    if fps_cb:
                        fps = rate.update(time.perf_counter(), frames)
                        if fps is not None:
                            fps_cb(fps)
                try:
                    def on_progress(dn, tt, b=base):
                        now = time.perf_counter()
                        if progress_cb:
                            if now - last_prog_emit[0] >= 0.1:
                                last_prog_emit[0] = now
                                progress_cb(min(b + dn, total_dur), total_dur)
                        if plan.main_video != 0:
                            # Progress frame= reports only the first output video. A leading
                            # attached picture is not the main track: estimate from this segment.
                            on_frames(round(max(0.0, min(dn, seg_len)) * info.fps))

                    # 寻址点取各路流时基公共周期的整数倍；非末段的视频链挂 trim 截到下一段起点
                    seek = _seek_point(seg_start, seek_grid)
                    trim = ([(k, _ticks(round(seg_end * 1e6) - round(seek * 1e6), tb))
                             for k, tb in enc_videos] if i < n_segments - 1 else [])
                    result = run_passthrough(
                        info, part, encode=encode,
                        start=seg_start, duration=seg_dur, offset=offset,
                        seek=seek, trim=trim, stream_time_base=enc_tb_videos,
                        progress_callback=on_progress,
                        cancel_check=cancel_check,
                        process_hook=on_process,
                        frame_callback=(on_frames if plan.main_video == 0 and fps_cb else None))
                    break
                except PassthroughCanceled:
                    raise
                except Exception as e:
                    part.unlink(missing_ok=True)
                    if pause_check and pause_check():
                        # GUI 暂停 = 终止当前段（上层 proc.terminate → 静默死亡）；
                        # 残段丢弃、完成段保留，恢复时重编本段
                        return "pause"
                    if attempt == 0 and cs.preset < 5 and is_svt_8k_error(str(e)):
                        log(f"⚠ SVT 拒绝该分辨率的 preset{cs.preset}"
                            f"（8K 级限制），自动改用 preset5 重试本段")
                        cs.preset = 5
                        _write_manifest(pd, fp, n_segments)
                        continue
                    if attempt == 0 and isinstance(e, SilentTermination):
                        log("⚠ 编码进程被外部终止（无错误输出），自动重试本段")
                        continue
                    if (attempt == 0 and not audio_in_parts and cs.audio_mode == "aac"
                            and "not currently supported in container" in str(e)):
                        # 源音轨原样放不进目标容器（如 Vorbis → MP4）：退回在分片里逐段转码
                        # （代价见 _part_encode），合并时音轨不再动。记进指纹，续跑不混用
                        audio_in_parts = True
                        fp["audio_in_parts"] = True
                        _write_manifest(pd, fp, n_segments)
                        log("ℹ 源音轨无法原样放进目标容器，改为在分片里转码"
                            "（段边界处音频会有二十多毫秒的编码器预热）")
                        continue
                    raise
        except KeyboardInterrupt:
            part.unlink(missing_ok=True)
            return "pause"
        except PassthroughCanceled:
            _cleanup(pd, out_path)
            raise
        except Exception as e:
            _cleanup(pd, out_path)
            log(f"[错误] {src.name}: {e}")
            return "fail"
        elapsed = time.perf_counter() - t0
        details = ""
        if result and result.get("wall_s", 0) > 0:
            wall = result["wall_s"]
            if plan.main_video == 0 and result.get("frames"):
                details += f"，本段 {result['frames'] / wall:.1f} fps"
            if result.get("cpu_s") is not None:
                details += f"，FFmpeg 平均占用 {result['cpu_s'] / wall:.1f} 个逻辑核"
        log(f"  段 {i + 1} 完成（{elapsed:.0f}s）{details}")

    # ---- 合并（流拷贝 + 章节/全局元数据从源回挂） ----
    if stage_callback:
        stage_callback("合并分段")
    log("合并分段（音轨转码，比纯流拷贝慢一些）…" if cs.audio_mode == "aac"
        else "合并分段（流拷贝，秒级）…")
    # 合并前再核一次源片保护：编码的这几小时里，输出目录可能被换成指回源片目录
    # 的联接点。这里绝不能走 _cleanup（它会 unlink 成品路径 = 源片）；分片留着——
    # 改好输出位置重跑同一命令，只需补合并，不用重编
    if same_file(src, out_path):
        raise OutputError(f"输出路径与源文件相同（归档不能覆盖源片）：{out_path}")
    try:
        ensure_output_dir(out_path)   # 自定义输出目录可能中途被移走：合并前补建
    except OutputError as e:
        _cleanup(pd, out_path)
        log(f"[错误] {e}")
        return "fail"
    list_path = pd / "parts.txt"
    # 让 FFmpeg 从分片目录打开相对列表，避免 concat 把绝对路径中的 # 当作 URL 片段。
    # 每段写明名义时长：concat 默认拿分片容器的 Duration 累加下一段的偏移，而带
    # 音轨预滚（CodecDelay）的分片 Duration 会把预滚多算一遍——于是每个段边界画面/
    # 声音各空出预滚那么长（实测预滚 0.121s = 每段 0.13s 空洞并逐段累积；常见
    # AAC 也有 ~0.03s，20 段累计 +0.7s 正是它，不是音频包量化），从源片挂回的
    # 字幕也随之逐段提前。写明时长后偏移精确：实测边界零空洞零重叠。
    # 再按相邻两段的时间基准差微调（机制见 _part_start）：CFR 分片基准都是 0、时长
    # 仍是名义值；VFR 源某段段首恰好没有画面帧时基准是音轨起点（实测 0.042s），不补
    # 回去这一段就整体提前那么多——段首音频重叠、段尾空出同样长。
    # 不要给第 2 段起写 inpoint 0（想借此解决同一问题）：concat 一见 inpoint 就要等
    # 所有流都到位才开始出包，这类分片里画面首帧之前的音频会被整段丢掉
    # （实测 517 包 → 432 包）
    starts = [_part_start(pd / f"part{i:04d}{cs.ext()}") for i in range(n_segments)]
    durations = []
    for i in range(n_segments):
        adj = starts[i + 1] - starts[i] if i + 1 < n_segments else 0.0
        durations.append(max(seg_bounds[i + 1] - seg_bounds[i] + adj, 0.001))
    list_path.write_text(
        "".join(f"file 'part{i:04d}{cs.ext()}'\nduration {d:.6f}\n"
                for i, d in enumerate(durations)),
        encoding="utf-8")
    # 分片流在合并时间轴上的位置：concat 把第 1 段的 format.start_time（starts[0]）对到 0
    # （源片 start_time > 0 时也就被归零），首包为负时 muxer 再整体后移。由此得到两个量：
    # shift = 源片画面起点在成品里的时刻——尾部钳制要加上它，否则多裁掉一个预滚长度的
    # 片尾；itsoff = 没经过分片的流要补的偏移——从源片直接挂回的字幕是源片绝对时间，
    # concat 的归零与 muxer 的后移都轮不到它们（start_time = 0 的常规源片 itsoff = back）。
    # 分片时间轴带着 -itsoffset 的平移量，先扣掉再算。
    base = starts[0] - offset
    min_pts = _first_pts(pd / f"part0000{cs.ext()}")
    v_pts = _first_pts(pd / f"part0000{cs.ext()}", f"v:{plan.main_video}")
    back = max(0.0, base - (min_pts - offset)) if min_pts is not None else 0.0
    shift = back + (max(0.0, (v_pts - offset) - base) if v_pts is not None else 0.0)
    itsoff = back - base
    fps_grid = grid[0] if grid and grid[0] > 0 else info.fps
    tail_slack = 2.0 / fps_grid if fps_grid > 0 else 0.1     # 合并钳制留的两帧余量

    def merge_cmd(enhanced: bool, attach: list[str]) -> list[str]:
        # 音轨转码：成品音轨直接从源片整条转码（plan.merge_maps 里的 1:a:N；原因见
        # codec.stream_overrides）。例外 audio_in_parts——源音轨放不进分片容器、分片里已经
        # 转好——取分片那份
        audio_back = plan.audio_from_source and not audio_in_parts
        maps = (plan.merge_maps or ["-map", "0"]) if enhanced else ["-map", "0"]
        if plan.audio_from_source:
            if enhanced:
                maps = [m if not m.startswith("1:a:") or not audio_in_parts else "0" + m[1:]
                        for m in maps]
            elif not audio_in_parts:
                maps = [*maps, "-map", "-0:a", "-map", "1:a"]
        cmd = [ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
               "-f", "concat", "-safe", "0", "-i", list_path.name,
               # 没经过分片的流（挂回的字幕、转码的音轨）是源片绝对时间，补上分片那边的偏移
               *(["-itsoffset", f"{itsoff:.6f}"] if (plan.transcoded_subs or audio_back) and itsoff else []),
               "-i", str(src),
               # 有挂回的流时按源片顺序逐流映射；否则通用 -map 0（MKV 封面转附件时
               # 把封面轨摘出去）
               *maps,
               "-c", "copy",
               # 音轨按设置：copy 原样；aac = 从源片整条一次编。单编码器只有文件头一处预滚，
               # 由封装器记进容器，没有段边界可言
               *(["-c:a", "copy"] if audio_in_parts else audio_args(cs)),
               "-map_metadata", "1", "-map_chapters", "1",
               # 钳制到源时长 + 两帧（每段名义时长之和）：挡住任何残余漂移，不让成品超出源片。
               # 必须留余量——-t 同样按「≥ 即停」判，源片末帧的时间戳常常就等于容器时长（实测
               # 1.mp4 的 60s 样本：时长 60.083s、末帧 60.083s），一帧不留给就把末帧裁掉
               "-t", f"{info.duration + shift + tail_slack:.3f}"]
        # 要换编码的字幕流没进分片：从源片（输入 1）直接转码挂回。
        # MP4 目标下 mov muxer 不写"空"的封面轨：第 2 段起的分片没有这一路，concat 按类型
        # 宽松匹配，封面取自第 1 段——不要依赖各段流数一致
        if out_path.suffix.lower() in (".mp4", ".mov", ".m4v", ".f4v", ".3gp"):
            cmd += ["-movflags", "+faststart"]
        if enhanced:
            cmd += plan.merge_args + attach + [a for pair in plan.dispositions for a in pair]
        else:
            cmd += plan.base_sub_args
        cmd.append(str(out_path))
        return cmd

    # MKV 封面附件：把源片里的封面图字节原样抽成图片文件。抽不出来就整单退回通用
    # 合并，封面仍按视频轨保留。附件序号排在源片自带的附件（字幕字体等）之后
    attach: list[str] = []
    enhanced = bool(plan.dispositions or plan.merge_maps or plan.cover_files)
    for k, cv in enumerate(plan.cover_files):
        img = pd / f"cover{k}.{cv.ext}"
        if not _extract_cover(src, cv.n_video, img):
            log(f"⚠ 封面图（{cv.codec}）原样抽不出来，改按视频轨保留")
            enhanced = False
            break
        t = plan.n_attach + k
        attach += ["-attach", img.name, f"-metadata:s:t:{t}", f"mimetype={cv.mime}",
                   f"-metadata:s:t:{t}", f"filename=cover.{cv.ext}"]
    r = subprocess.run(merge_cmd(enhanced, attach), cwd=pd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", **SUBPROC_FLAGS)
    if r.returncode != 0 and enhanced:
        # 成品布局参数（处置位 / 逐流映射 / 封面附件）被 ffmpeg 拒了，不该让几小时的
        # 分片陪葬：去掉它们再合并一次，最坏是轨的 default 标记与封面形态退回通用行为
        detail = [ln for ln in (r.stderr or "").strip().splitlines() if ln.strip()]
        log("⚠ 按源片布局合并失败，改用通用合并（轨的 default 标记与封面形态可能不保证）："
            + (" | ".join(detail[-2:]) if detail else f"退出码 {r.returncode}"))
        r = subprocess.run(merge_cmd(False, []), cwd=pd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", **SUBPROC_FLAGS)
    if r.returncode != 0:
        out_path.unlink(missing_ok=True)
        _cleanup(pd, out_path)
        log(f"[错误] 合并失败: {(r.stderr or '')[-400:]}")
        return "fail"
    # 合并成功即清分片（验证失败重并无意义——坏段重编才会变好，那时分片已无价值）
    shutil.rmtree(pd, ignore_errors=True)
    return "ok"


def _cleanup(pd: Path, out_path: Path) -> None:
    """失败/取消生命周期：成品与分片目录一起删（源片保留）。"""
    out_path.unlink(missing_ok=True)
    if pd.exists():
        for f in pd.iterdir():
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            pd.rmdir()
        except OSError:
            pass
