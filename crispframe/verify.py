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

from .ffutils import ffmpeg, ffprobe, SUBPROC_FLAGS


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


def probe_stream_meta(path: Path) -> dict:
    """视频流元数据：width/height/r_frame_rate(原始字符串)/pix_fmt。

    瞬时失败（来源程序占用文件的间歇句柄）重试 2 次——与 ffutils.probe 同策略。"""
    path = Path(path)
    if not path.exists():
        raise ValueError(f"文件不存在或已被移动/删除：{path}")
    last: Exception | None = None
    for _ in range(3):
        try:
            out = subprocess.run(
                [ffprobe(), "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height,r_frame_rate,pix_fmt",
                 "-of", "json", str(path)],
                capture_output=True, text=True, **SUBPROC_FLAGS,
            ).stdout
            streams = json.loads(out).get("streams") or []
            if not streams:
                raise KeyError("streams")
            return streams[0]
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


def _probe_duration(path: Path) -> float:
    out = subprocess.run(
        [ffprobe(), "-v", "error", "-show_entries", "format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True, **SUBPROC_FLAGS,
    ).stdout
    return float(json.loads(out).get("format", {}).get("duration") or 0)


def _meta_line(meta: dict, dur: float) -> str:
    return (f"{meta['width']}x{meta['height']} "
            f"{meta['r_frame_rate']}fps {meta['pix_fmt']}  时长={dur:.2f}s")


def _decode_check(out: Path, total_s: float, progress_callback, cancel_check,
                  r: VerifyResult) -> None:
    """全量解码查错。stdout 是 -progress 键值流，stderr 是解码错误行。"""
    cmd = [ffmpeg(), "-nostdin", "-hide_banner", "-nostats",
           "-progress", "pipe:1", "-v", "error",
           "-i", str(out),
           # null 输出仍经过编码/封装，校验自身不能制造错误。两类已知伪错：
           # - 默认 1/fps 时基把 VFR 相邻帧舍入到同一 DTS；
           # - 去帧型 VFR（动漫常见）产物本来就有相邻帧 DTS 完全相等
           #   （重复帧=hold 语义，matroska 容器容忍，null muxer 不容忍）。
           # vfr 模式：全帧照常解码（查错能力不变，损坏文件仍报 error 行），
           # 仅输出同步层丢弃重复时间戳帧，null muxer 不再误报；真实解码
           # 错误与非零退出仍照常判失败。2026-12-06 用户动漫片实证。
           "-fps_mode", "vfr", "-enc_time_base:v", "demux",
           "-f", "null", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, errors="replace", **SUBPROC_FLAGS)
    assert proc.stdout is not None and proc.stderr is not None

    err_holder: list[str] = []       # 只留前 500 行（损坏大文件可产生百万行级错误）
    err_total = [0]

    def drain_errors():
        for line in proc.stderr:     # 逐行排空到 EOF 防管道死锁
            if not line.strip():
                continue
            err_total[0] += 1
            if len(err_holder) < 500:
                err_holder.append(line.rstrip())

    t = threading.Thread(target=drain_errors, daemon=True)
    t.start()
    for line in proc.stdout:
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

    if r.canceled:
        r.fail("✗ 验证被用户取消")
        return
    r.decode_errors = err_holder
    if proc.returncode != 0:
        r.fail(f"✗ 全量解码非零退出（退出码 {proc.returncode}，码流可能损坏）")
    if err_total[0]:
        tail = f"（已截取前 {len(err_holder)} 行）" if err_total[0] > len(err_holder) else ""
        r.fail(f"✗ 发现 {err_total[0]} 行解码错误{tail}")


def verify_output(
    out: Path,
    src: Path | None = None,
    strict_metadata: bool = True,
    progress_callback=None,      # progress_callback(done_s, total_s)
    cancel_check=None,           # -> bool，True 时终止解码并标记 canceled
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
    r.duration = _probe_duration(out)
    if r.duration <= 0:
        r.fail("✗ 无法读取输出时长（文件损坏或非媒体文件）")
        return r
    meta = probe_stream_meta(out)
    r.lines.append(f"输出: {_meta_line(meta, r.duration)}")
    if src is not None:
        r.src_duration = _probe_duration(Path(src))
        src_meta = probe_stream_meta(Path(src))
        r.lines.append(f"源片: {_meta_line(src_meta, r.src_duration)}")
        if strict_metadata:
            same = (int(meta["width"]), int(meta["height"]), meta["pix_fmt"]) == \
                   (int(src_meta["width"]), int(src_meta["height"]),
                    src_meta["pix_fmt"]) and fps_match(meta["r_frame_rate"],
                                                       src_meta["r_frame_rate"])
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
    r.lines.append("全量解码查错中（只收集解码错误，约数分钟到半小时）...")
    _decode_check(out, r.duration, progress_callback, cancel_check, r)
    if not r.canceled:
        r.lines.append("✓ 全片解码零错误" if not r.decode_errors
                       else f"✗ 解码错误前 20 行：\n" +
                            "\n".join(r.decode_errors[:20]))
    return r
