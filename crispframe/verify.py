"""存档验证：编码后三项完整性检查（体积对比 / 元数据核对 / 全量解码查错）。

参数基准来自用户验证过的 video-archive-svtav1 工作流（archive-encode.sh）。
隐私原则：只读元数据与解码错误流，永不抽帧/截图/读取画面内容。

- 体积对比只做报告不判失败（容器/码率差异巨大是正常现象）。
- 元数据核对：分辨率/像素格式逐项比对 + 帧率数值比对（0.01fps 容差）+
  时长误差 <0.5s（丢尾/掉帧检测）。
  strict_metadata=False 时跳过逐项比对只查时长——增强产物（超分/插帧/平滑）
  的分辨率与帧率会合理变化，逐项比对无意义。
- 全量解码查错：`-v error -f null -` 逐帧解码全片，抽样探测会漏检，必须全量。
  stderr 由后台线程收集（错误风暴时管道缓冲不足以容纳，主线程死读会死锁）。
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .codec import canvas_size
from .verify_stats import DecodeLog
from .audio_dts import NULL_DTS, prove_audio_collisions
from .ffutils import stream_rotation, ffmpeg, ffprobe, SUBPROC_FLAGS, content_duration


def human_size(n: int) -> str:
    b = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024 or unit == "TB":
            return f"{b:.2f} {unit}"
        b /= 1024
    return f"{b:.2f} TB"


# 帧率数值比对容差（fps）。MKV 毫秒级时间戳无法精确表达高分母帧率：
# 60000/1001（59.94）经 ffmpeg 帧率估算会读成 19001/317，120000/1001 读成
# 29011/242——连 `-c copy` 纯 remux 也一样（2026-11-23 各档位实测，误差
# ≤1e-4 fps），这是容器的表达精度极限，不是内容帧率变了。真实帧率变化
# 最小也有 0.024fps（23.976↔24），0.01fps 容差可安全区分两者。
FPS_TOLERANCE = 0.01


def fps_value(r_frame_rate: str) -> float | None:
    """'num/den' → 帧率数值；'0/0' 等无效值返回 None（未知帧率）。"""
    try:
        num, _, den = r_frame_rate.partition("/")
        f = float(num) / float(den or 1)
        return f if f > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def fps_match(a: str, b: str) -> bool:
    """帧率一致性：按数值比较（FPS_TOLERANCE 容差）；无法解析时退回字符串比对。"""
    fa, fb = fps_value(a), fps_value(b)
    if fa is None or fb is None:
        return a == b
    return abs(fa - fb) < FPS_TOLERANCE


@dataclass
class VerifyResult:
    ok: bool = True
    canceled: bool = False
    failures: list[str] = field(default_factory=list)   # ✗ 行（已带原因）
    lines: list[str] = field(default_factory=list)      # ✓ 与信息行（直接打印）
    decode_errors: list[str] = field(default_factory=list)
    size_bytes: int = 0
    src_size_bytes: int = 0
    duration: float = 0.0
    src_duration: float = 0.0

    def fail(self, msg: str):
        self.ok = False
        self.failures.append(msg)


def _probe_verify_meta(path: Path) -> tuple[dict, float]:
    """视频流元数据：width/height/r_frame_rate(原始字符串)/pix_fmt。

    瞬时失败（来源程序占用文件的间歇句柄）重试 2 次——与 ffutils.probe 同策略。"""
    path = Path(path)
    if not path.exists():
        raise ValueError(f"文件不存在或已被移动/删除：{path}")
    last: Exception | None = None
    for _ in range(3):
        try:
            out = subprocess.run(
                [ffprobe(), "-v", "error", "-select_streams", "V:0",
                 "-show_entries", "stream=index,width,height,r_frame_rate,pix_fmt:stream_side_data=rotation:format=duration,start_time,format_name",
                 "-of", "json", str(path)],
                capture_output=True, text=True, check=True, **SUBPROC_FLAGS,
            ).stdout
            parsed = json.loads(out)
            streams = parsed.get("streams") or []
            if not streams:
                raise KeyError("streams")
            return streams[0], content_duration(parsed.get("format", {}))
        except (subprocess.CalledProcessError, json.JSONDecodeError,
                KeyError, IndexError) as e:
            last = e
            time.sleep(0.4)
    if isinstance(last, KeyError):
        raise ValueError(
            f"暂时无法读取视频流（已重试）：文件可能正被其他程序占用，稍后重试即可；"
            f"若持续出现，则文件可能没有视频轨或已损坏（{path.name}）")
    raise ValueError(
        f"无法读取视频流：文件可能没有视频轨、已损坏，"
        f"或不是本工具支持的封装（{path.name}）") from last


def probe_stream_meta(path: Path) -> dict:
    return _probe_verify_meta(path)[0]


def _stage(callback, message):
    if callback:
        callback(message)


def _meta_line(meta: dict, dur: float) -> str:
    return (f"{meta['width']}x{meta['height']} "
            f"{meta['r_frame_rate']}fps {meta['pix_fmt']}  时长={dur:.2f}s")


def _decode_check(out: Path, total_s: float, progress_callback, cancel_check,
                  r: VerifyResult, src: Path | None = None, *, expected_index=None, stage_callback=None):
    """全量解码查错。stdout 是 -progress 键值流，stderr 是解码错误行。"""
    before_decode = len(r.failures)
    log = DecodeLog(expected_index) if expected_index is not None else None
    cmd = [ffmpeg(), "-nostdin", "-hide_banner", "-nostats",
           "-progress", "pipe:1", "-v", "repeat+level+verbose" if log is not None else "error",
           "-i", str(out), "-map", "0:V:0", "-map", "0:a?",
           # null 输出仍经过编码/封装，校验自身不能制造错误。两类已知伪错：
           # - 默认 1/fps 时基把 VFR 相邻帧舍入到同一 DTS；
           # - 去帧型 VFR（动漫常见）产物本来就有相邻帧 DTS 完全相等
           #   （重复帧=hold 语义，matroska 容器容忍，null muxer 不容忍）。
           # vfr 模式：全帧照常解码（查错能力不变，损坏文件仍报 error 行），
           # 仅输出同步层丢弃重复时间戳帧，null muxer 不再误报；真实解码
           # 错误与非零退出仍照常判失败。2026-12-06 用户动漫片实证。
           "-fps_mode:v", "vfr", "-enc_time_base:v", "demux",
           "-f", "null", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, errors="replace", **SUBPROC_FLAGS)
    assert proc.stdout is not None and proc.stderr is not None

    err_holder: list[str] = []       # 只留前 500 行（损坏大文件可产生百万行级错误）
    err_total = [0]
    mux_messages = []
    mux_count = [0]

    def drain_errors():
        for line in proc.stderr:     # 逐行排空到 EOF 防管道死锁
            if log is not None:
                line = log.consume(line)
                if log.last_ambiguous:
                    # Do not mix verbose continuations with genuine decoder
                    # reports; ambiguous logging requires the original strict pass.
                    continue
            if not line or not line.strip():
                continue
            match = NULL_DTS.fullmatch(line.strip())
            if match:
                mux_count[0] += 1
                if len(mux_messages) < 32:
                    mux_messages.append((line.strip(), tuple(map(int, match.groups()))))
                continue
            err_total[0] += 1
            if len(err_holder) < 500:
                err_holder.append(line.rstrip())

    t = threading.Thread(target=drain_errors, daemon=True)
    t.start()
    finished_progress = False
    for line in proc.stdout:
        if line.strip() == "progress=end":
            finished_progress = True
        if cancel_check and cancel_check():
            proc.terminate()
            r.canceled = True
            break
        # ffmpeg 的 out_time_ms 历史上单位是微秒（字段名有误导），按微秒换算
        if progress_callback and total_s > 0 and line.startswith("out_time_ms="):
            try:
                us = int(line.split("=", 1)[1].strip())
                progress_callback(min(us / 1e6, total_s), total_s)
            except ValueError:
                pass
    t.join(timeout=10)
    proc.wait()
    t.join()                          # 兜底收尾，不丢最后几行错误

    proc.stdout.close()
    proc.stderr.close()

    if r.canceled:
        r.fail("✗ 验证被用户取消")
        return
    r.decode_errors = err_holder
    if mux_count[0]:
        for raw, _ in mux_messages[:3]:
            r.lines.append(f"  {raw}")
        try:
            if src is None or err_total[0] or proc.returncode or mux_count[0] > len(mux_messages):
                raise ValueError("无对照源片、另有错误或异常过多")
            groups = {}
            for _, (index, before, after) in mux_messages:
                groups.setdefault(index, []).append((before, after))
            _stage(stage_callback, "核实可疑音频时间戳：逐包比对源片和成品指纹")
            counts = prove_audio_collisions(src, out, groups, cancel_check)
        except InterruptedError:
            r.canceled = True
            r.fail("⚠ 验证被用户取消")
            return
        except (OSError, ValueError, TypeError, IndexError, KeyError) as exc:
            r.fail(f"✗ 校验临时输出报时间戳异常，未能证实仅为容器舍入：{exc}；请保留源片")
        else:
            for index, count in counts.items():
                r.lines.append(f"⚠ 校验流 {index} 音频时间戳舍入：{count} 个音频包逐包指纹一致，"
                               "时间与源片相符（1 毫秒以内）；此提示不是解码损坏。")
    if proc.returncode != 0:
        r.fail(f"✗ 全量解码非零退出（退出码 {proc.returncode}，码流可能损坏）")
    if err_total[0]:
        tail = f"（已截取前 {len(err_holder)} 行）" if err_total[0] > len(err_holder) else ""
        r.fail(f"✗ FFmpeg 解码校验报告 {err_total[0]} 行错误{tail}")
    if log is not None and log.ambiguous and len(r.failures) == before_decode:
        _stage(stage_callback, "日志格式不明确：按严格错误模式重新解码成品")
        _decode_check(out, total_s, progress_callback, cancel_check, r, src,
                      stage_callback=stage_callback)
        return None  # Always count independently after the compatibility pass.
    if (log is not None and finished_progress and not proc.returncode and not err_total[0]
            and not r.canceled):
        return log.usable()


def _stream_count(path: Path, *, decoded: bool, cancel_check) -> int:
    """只读取主画面的计数，不导出帧；分开封面轨，长文件允许取消。"""
    field = "nb_read_frames" if decoded else "nb_read_packets"
    cmd = [ffprobe(), "-v", "error", "-select_streams", "V:0",
           "-count_frames" if decoded else "-count_packets",
           "-show_entries", f"stream={field}", "-of", "json", str(path)]
    # ffprobe may report damaged input on stderr yet exit successfully.
    # Drain it without accumulating a potentially unbounded error storm.
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          **SUBPROC_FLAGS) as proc:
        errored = threading.Event()
        def drain():
            while chunk := proc.stderr.read(8192):
                if chunk.strip():
                    errored.set()
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            while True:
                if cancel_check and cancel_check():
                    proc.kill()
                    raise InterruptedError("验证被用户取消")
                try:
                    proc.wait(timeout=0.15)
                    break
                except subprocess.TimeoutExpired:
                    continue
            # ffprobe was restricted to a single scalar, not packet listings.
            data = proc.stdout.read()
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            reader.join()
        if proc.returncode or errored.is_set():
            raise ValueError("ffprobe 计数失败或读取时报告错误")
    count = int(json.loads(data)["streams"][0][field])
    if count <= 0:
        raise ValueError("没有可计数的画面")
    return count


def _check_frame_count(src: Path, out: Path, cancel_check, r: VerifyResult, *, counts=None, stage_callback=None) -> None:
    # 时长容差和成品解码均无法发现少一帧。先做低成本的主画面视频包统计；
    # 包数不同时再解码双方计帧，避免不同编码的打包方式导致误报。
    try:
        _stage(stage_callback, "核对源片主视频包数（顺序读取，不重复解码）")
        a = _stream_count(src, decoded=False, cancel_check=cancel_check)
        if counts is None:
            _stage(stage_callback, "独立读取成品包数（解码器未提供可用计数）")
            b = _stream_count(out, decoded=False, cancel_check=cancel_check)
        else:
            b = counts.packets
        if a != b:
            _stage(stage_callback, "包数不同：逐帧复核源片，区分打包差异与丢帧")
            a = _stream_count(src, decoded=True, cancel_check=cancel_check)
            if counts is None:
                _stage(stage_callback, "包数不同：逐帧复核成品")
                b = _stream_count(out, decoded=True, cancel_check=cancel_check)
            else:
                b = counts.frames
            if a != b:
                r.fail(f"✗ 主视频解码帧数不一致：源 {a} / 成品 {b}")
            else:
                r.lines.append(f"✓ 主视频解码帧数一致（{a}）")
        else:
            r.lines.append(f"✓ 主视频包数一致（{a}）")
    except InterruptedError:
        r.canceled = True
        r.fail("✗ 验证被用户取消")
    except (OSError, ValueError, IndexError, KeyError, TypeError) as e:
        r.fail(f"✗ 无法核对主视频数量：{e}")


def verify_output(
    out: Path,
    src: Path | None = None,
    strict_metadata: bool = True,
    progress_callback=None,      # progress_callback(done_s, total_s)
    cancel_check=None,           # -> bool，True 时终止解码并标记 canceled
    *, canvas_blur=False, stage_callback=None,     # stage_callback(str)，阶段无可靠百分比时不虚构进度
) -> VerifyResult:
    """对成品执行三项验证并返回结构化结果（含可直接打印的 ✓/✗ 行）。"""
    out = Path(out)
    r = VerifyResult()
    if src is not None:
        r.src_size_bytes = Path(src).stat().st_size
    r.size_bytes = out.stat().st_size

    # ---- 1. 体积对比（仅报告，不判失败） ----
    size_line = f"体积: {human_size(r.size_bytes)}"
    if src is not None:
        size_line += f" / 源 {human_size(r.src_size_bytes)} (含音轨字幕容器差异)"
    r.lines.append(size_line)

    # ---- 2. 元数据核对 ----
    _stage(stage_callback, "核对元数据、轨道和时长")
    meta, r.duration = _probe_verify_meta(out)
    if r.duration <= 0:
        r.fail("✗ 无法读取输出时长（文件损坏或非媒体文件）")
        return r
    r.lines.append(f"输出: {_meta_line(meta, r.duration)}")
    if src is not None:
        src_meta, r.src_duration = _probe_verify_meta(Path(src))
        r.lines.append(f"源片: {_meta_line(src_meta, r.src_duration)}")
        if strict_metadata:
            source_size = int(src_meta["width"]), int(src_meta["height"])
            expected = canvas_size(*source_size, stream_rotation(src_meta)) if canvas_blur else source_size
            same = (int(meta["width"]), int(meta["height"]), meta["pix_fmt"]) == \
                   (*expected, src_meta["pix_fmt"]) and fps_match(meta["r_frame_rate"],
                                                       src_meta["r_frame_rate"])
            if canvas_blur:
                r.lines.append(f"目标画布 {expected[0]}×{expected[1]}，帧率和像素格式跟随源片")
            r.lines.append("✓ 分辨率/帧率/像素格式一致" if same
                           else "✗ 分辨率/帧率/像素格式不一致")
            if not same:
                r.fail("✗ 分辨率/帧率/像素格式与源片不一致")
        if abs(r.duration - r.src_duration) < 0.5:
            r.lines.append("✓ 时长一致（误差<0.5s）")
        else:
            r.fail(f"✗ 时长偏差超 0.5s（源 {r.src_duration:.2f}s / 出 "
                   f"{r.duration:.2f}s，疑似丢尾/掉帧）")

    # ---- 3. 全量解码查错 ----
    r.lines.append("全量解码查错中（同时区分校验输出的时间戳异常，约数分钟到半小时）...")
    strict_count = strict_metadata and src is not None
    index = meta.get("index") if strict_count else None
    _stage(stage_callback, "全量解码成品：主画面和全部音轨")
    failure_count = len(r.failures)
    counts = _decode_check(out, r.duration, progress_callback, cancel_check, r,
                           Path(src) if src is not None else None,
                           expected_index=index, stage_callback=stage_callback)
    if not r.canceled:
        if r.decode_errors:
            r.lines.append("✗ FFmpeg 校验错误前 20 行：\n" + "\n".join(r.decode_errors[:20]))
        elif len(r.failures) == failure_count:
            r.lines.append("✓ 全片解码零错误")
        if strict_count and len(r.failures) == failure_count:
            _check_frame_count(Path(src), out, cancel_check, r, counts=counts,
                               stage_callback=stage_callback)
    return r
