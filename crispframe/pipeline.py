"""存档管线：单进程 ffmpeg 直编（run_passthrough）。

存档语义：解码与编码同进程、-map 0 全流保留、色彩/时基元数据跟随源。
失败分类：正常失败（有 stderr）→ RuntimeError；进程被外部无声终止
（零错误输出）→ SilentTermination（环境性瞬时故障，调用方可安全重试）；
用户取消 → PassthroughCanceled。
"""
from collections import deque
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .encode_metrics import process_cpu_seconds
from .ffutils import VideoInfo, ffmpeg, probe, SUBPROC_FLAGS


@dataclass
class EncodeConfig:
    """存档编码配置（由 codec.build_encode_config_kwargs 生成）。"""
    args: list[str] | None = None          # 完整 -c:v 编码参数
    audio_args: list[str] | None = None    # 默认 ["-c:a","copy"]
    sub_args: list[str] | None = None      # 默认 []；非空时附带字幕流映射
    map_all_streams: bool = False          # 全流保留（多音轨/字幕/章节/元数据）
    stream_args: list[str] | None = None   # 逐流编码修正（如 -c:v:1 copy），置于通用编码参数之后
    canvas_blur: int = 0
    roi_width: int = 0
    canvas: tuple[int, int] | None = None
    main_video: int = 0
    bit_depth: int = 8


def _blur_filter(level: int, depth: int, canvas: tuple[int, int]) -> str:
    width, height = canvas
    sigma = {1: 12, 2: 24, 3: 40, 4: 64}[level] * height / 1080
    fmt = "yuv420p10" if depth == 10 else "yuv420"
    # 先裁背景再放大，避免生成超高的中间帧。主体直接送入 overlay。
    return (f"split[base][subject];[base]crop=iw:trunc(iw*{height}/{width}/2)*2,"
            f"scale={width}:{height},setsar=1,gblur=sigma={sigma}:steps=3[bg];"
            f"[bg][subject]overlay=(W-w)/2:0:format={fmt}")


SEEK_BACK = 15.0      # 分段编码第一跳寻址点默认退后这么多秒（覆盖常见 GOP）


def encode_cmd(
    src: Path,
    encode: EncodeConfig,
    start: float | None = None,       # 段起点（秒）；None=整片
    duration: float | None = None,    # 段长（秒）；与 start 配合做分段存档
    offset: float = 0.0,              # 输入时间平移（秒，-itsoffset）
    log_options: list[str] | None = None,   # 日志/进度相关的全局选项
    output: list[str] | None = None,        # 输出侧参数与目标（如 ["-f", "null", "-"]）
    seek: float | None = None,       # 第一跳寻址点（秒）；None=默认退后 SEEK_BACK
    trim: list[tuple[int, int]] | None = None,   # [(输出视频序号, 流时基格数的截尾阈值)]：
    #                                          视频链上挂 trim=end_pts，帧时间戳 ≥ 阈值的留给下一段
    stream_time_base: list[int] | None = None,   # 编码器时基跟随源流时基的视频轨（类型内序号，见函数体注释）
) -> list[str]:
    """存档直编的 ffmpeg 命令行。run_passthrough 与分段存档开工前的干跑
    （archive_job._video_grid）共用：两边映射必须一模一样——ffmpeg 的时间轴原点
    取决于映射了哪些流（只映射视频时以视频首帧为原点，音视频都映射时以容器起点为原点）。"""
    cmd = [ffmpeg(), "-nostdin", "-hide_banner", "-y", *(log_options or [])]
    # 切点精确到微秒：分段边界贴着帧放（见 archive_job._plan_cuts），毫秒精度不够
    shift = ["-itsoffset", f"{offset:.6f}"] if offset else []
    if start is not None and start > 0:
        # 双 -ss：第一跳关键帧（回退 SEEK_BACK 窗口，覆盖常见 GOP），第二跳精确裁剪。
        # seek 由分段存档按各路流时基给定（archive_job._seek_point）。第二跳的值按微秒整数
        # 相减——分段存挂的段尾 trim 与下一段的 -ss 必须是同一个取整阈值，不能各带浮点噪声
        fast = max(0.0, start - SEEK_BACK) if seek is None else seek
        cmd += [*shift, "-ss", f"{fast:.6f}", "-i", str(src),
                "-ss", f"{(round(start * 1e6) - round(fast * 1e6)) / 1e6:.6f}"]
    else:
        cmd += [*shift, "-i", str(src)]
    if duration is not None:
        cmd += ["-t", f"{duration:.6f}"]
    if encode.map_all_streams:
        # 存档语义：全流保留（音轨/字幕/附件位流之外的映射由 -map 0 覆盖），
        # 章节/全局元数据同样取自源；数据流丢弃
        cmd += ["-map", "0", "-dn", "-map_chapters", "0", "-map_metadata", "0"]
    else:
        cmd += ["-map", "0:v:0", "-map", "0:a?"]
    filters = {n: f"trim=end_pts={pts}" for n, pts in trim or ()}
    if encode.canvas_blur:
        n = encode.main_video
        if encode.canvas is None:
            raise ValueError("背景模糊需要源片画布尺寸")
        blur = _blur_filter(encode.canvas_blur, encode.bit_depth, encode.canvas)
        if encode.roi_width:
            # x264 优先采用第一块 ROI。中心降低量化强度，其余区域提高量化强度。
            left = (encode.canvas[0] - encode.roi_width) // 2
            blur += (f",addroi={left}:0:{encode.roi_width}:ih:-6/51:clear=1"
                     ",addroi=0:0:iw:ih:8/51")
        filters[n] = f"{filters[n]},{blur}" if n in filters else blur
    for n_video, chain in filters.items():
        cmd += [f"-filter:v:{n_video}", chain]
    # 时基跟随源（ffmpeg 9 已无 -vsync）；重编码视频 + 音轨/字幕按容器策略
    cmd += ["-fps_mode", "passthrough", *(encode.args or [])]
    # 编码器时基跟随源流时基（分段存档的重编码视频轨）。默认编码器时基是 1/帧率，ffmpeg 送帧进
    # 编码器前把时间戳就近取整到它——段尾 -t 按取整后的时间判，离切点不到半格（半帧）的帧会被
    # 本段丢掉，而下一段 -ss 按原始时间戳又嫌它早，两段都不要。时间戳不在帧率网格上的源片
    # （帧周期 256.005 格的慢漂、时间戳跳变、VFR）头几帧量出的网格外推到段边界就差出这半格
    # （2026-12-31：4K60 源片 600s 边界少 1 帧）。时基一致后段尾 -t、视频链 trim、下一段 -ss
    # 在同一个时基上比，每帧恰好归一段，与帧落在哪无关（机制见 archive_job._plan_cuts）
    for n in stream_time_base or ():
        cmd += [f"-enc_time_base:v:{n}", "demux"]
    audio = encode.audio_args if encode.audio_args is not None else ["-c:a", "copy"]
    subs = encode.sub_args if encode.sub_args is not None else []
    # 逐流修正排最后：ffmpeg 同一流上后出现的编码选项覆盖先出现的
    cmd += [*audio, *subs, *(encode.stream_args or [])]
    out = list(output or [])
    # movflags 是 mp4 系 muxer 私有选项，发给 matroska 会直接报错
    if out and Path(out[-1]).suffix.lower() in (".mp4", ".mov", ".m4v", ".f4v", ".3gp"):
        out = ["-movflags", "+faststart", *out]
    return cmd + out


def run_passthrough(
    info: VideoInfo,
    out_path: Path,
    encode: EncodeConfig | None = None,
    start: float | None = None,       # 段起点（秒）；None=整片
    duration: float | None = None,    # 段长（秒）；与 start 配合做分段存档
    offset: float = 0.0,         # 输入时间平移（秒，-itsoffset）：分段存档把首帧对齐到编码器网格用
    progress_callback=None,      # progress_callback(done_s, total_s)——单位是秒
    cancel_check=None,
    process_hook=None,           # process_hook(proc)：Popen 后回调（亲和性切换用）
    seek: float | None = None,   # 第一跳寻址点（秒）；None=默认退后 SEEK_BACK
    trim: list[tuple[int, int]] | None = None,   # 视频链截尾阈值，见 encode_cmd
    frame_callback=None,         # FFmpeg's first output video frame count in this attempt
    stream_time_base: list[int] | None = None,   # 编码器时基跟随源流时基的视频轨，见 encode_cmd
) -> dict:
    """存档直编：单进程 ffmpeg 解码→编码。

    - 解码与编码同进程，SVT-AV1 内部全核线程——CPU 满载
    - 色彩/时基元数据 passthrough（不注 bt709、不 -vf），HDR 等特殊色彩
      原样保留，产物元数据与源一致
    - 源即输入 0，`-map 0` 全映射（多音轨/字幕/章节/元数据跟随源）
    - start/duration：分段存档的段区间。采用双 -ss（先快速关键帧定位、
      再精确解码裁剪）——单 -ss 会把关键帧提前量的预滚全部混入段尾
      （实测 30s 段混入 9.2s），双 -ss 段长精确（实测 ±0.02s）
    - offset：输入时间平移（-itsoffset），分段存档用它把源片首帧对齐到编码器
      时间网格（机制见 archive_job._plan_cuts）；start/duration 都是平移后
      时间轴上的值，切点精确到微秒
    - seek / trim / stream_time_base：分段存档给定的寻址点、视频链截尾阈值与编码器时基
      （机制见 archive_job._plan_cuts）"""
    encode = encode or EncodeConfig()
    cmd = encode_cmd(Path(info.path), encode, start, duration, offset,
                     ["-loglevel", "error", "-progress", "pipe:1"], [str(out_path)],
                     seek=seek, trim=trim, stream_time_base=stream_time_base)

    started = time.perf_counter()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, errors="replace", **SUBPROC_FLAGS)
    if process_hook is not None:
        process_hook(proc)
    assert proc.stdout is not None and proc.stderr is not None
    err_holder: list[str] = []
    err_tail = deque(maxlen=4)
    first_svt_error = []
    frames = 0

    def drain_errors():
        # SVT 的 info/warn banner（约 17 行）会占满截断额度、淹掉真正的 ffmpeg
        # 错误（在 stderr 末尾），不收集；但 Svt[error] 行是唯一精确的诊断标志
        #（如 8K 级 preset 限制 "limited to M5"），必须保留
        for line in proc.stderr:
            if not line.strip() or line.lstrip().startswith(("Svt[info", "Svt[warn")):
                continue
            line = line.rstrip()[:4096]
            if not first_svt_error and line.lstrip().startswith("Svt[error"):
                first_svt_error.append(line)
            if len(err_holder) < 20:
                err_holder.append(line)
            else:
                err_tail.append(line)

    t = threading.Thread(target=drain_errors, daemon=True)
    t.start()
    total = duration if duration is not None else (info.duration or 0.0)
    last_t = [0.0]                   # 最后一次进度（静默终止时报告死在哪）
    for line in proc.stdout:
        if cancel_check and cancel_check():
            proc.terminate()
            t.join(timeout=10)
            proc.wait()
            raise PassthroughCanceled()
        # 与 verify 同款：out_time_ms 历史上单位是微秒
        if line.startswith("frame="):
            try:
                frames = int(line.partition("=")[2].strip())
            except ValueError:
                pass
            else:
                if frame_callback:
                    frame_callback(frames)
        elif line.startswith("out_time_ms="):
            try:
                us = int(line.split("=", 1)[1].strip())
                last_t[0] = min(us / 1e6, total) if total > 0 else us / 1e6
                if progress_callback and total > 0:
                    progress_callback(last_t[0], total)
            except ValueError:
                pass
    t.join(timeout=10)
    proc.wait()
    t.join()
    if proc.returncode != 0:
        detail = "\n".join(err_holder + [s for s in first_svt_error if s not in err_holder] + list(err_tail))
        if not detail:
            # 零错误输出的非零退出：ffmpeg 被外部终止（任务管理器结束进程即此类，
            # 实测退出码 1 或 0xFFFFFFFF；正常失败必有 stderr，自主取消走 PassthroughCanceled）。
            # 报人话 + 已编码位置，供上层自愈重试判断
            pos = (f"已编码到约 {last_t[0]:.0f}/{total:.0f} 秒" if total > 0
                   else f"已编码到约 {last_t[0]:.0f} 秒")
            raise SilentTermination(
                f"编码进程异常终止（退出码 {proc.returncode}），未留下任何错误输出"
                f"（{pos}）。常见原因：进程被外部结束（任务管理器/杀毒软件）"
                f"或系统内存压力；若非主动操作，可直接重试")
        raise RuntimeError(f"直通编码失败:\n{detail}")
    return {"canceled": False, "wall_s": time.perf_counter() - started, "frames": frames,
            "cpu_s": process_cpu_seconds(proc), "passthrough": True}


class PassthroughCanceled(RuntimeError):
    """run_passthrough 被用户取消（产物为残缺文件，调用方负责删除）。"""


class SilentTermination(RuntimeError):
    """ffmpeg 非零码退出且零错误输出——被外部终止（任务管理器/杀软/内存压力）。

    正常编码失败必有 stderr（-loglevel error），自主取消走 PassthroughCanceled；
    这类无声死亡几乎都是环境性的（瞬时），调用方可安全地自动重试一次。"""
