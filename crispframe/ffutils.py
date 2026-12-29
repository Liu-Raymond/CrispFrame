"""ffmpeg/ffprobe 定位与媒体探测。"""
import glob
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .layout import ROOT

_WINGET_GLOB = os.path.join(
    os.environ.get("LOCALAPPDATA", ""),
    "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*",
)

_EXE_CACHE: dict[str, str] = {}


def _find_exe(name: str) -> str:
    p = _EXE_CACHE.get(name)
    if p:
        return p
    # 随包分发的 ffmpeg 优先：包根 ffmpeg/ 在 ROOT（runtime/app）上两级；
    # 源码布局 ROOT=仓库根（无 ffmpeg/ 时落 shutil.which）
    py_dir = Path(sys.executable).resolve().parent
    for base in (ROOT / "ffmpeg", ROOT.parent.parent / "ffmpeg", ROOT,
                 py_dir, py_dir / "ffmpeg"):
        cand = base / (name + ".exe")
        if cand.exists():
            p = str(cand)
            break
    if not p:
        p = shutil.which(name)
    if not p:
        hits = glob.glob(os.path.join(_WINGET_GLOB, "**", "bin", name + ".exe"),
                         recursive=True)
        if hits:
            p = hits[0]
    if not p:
        raise FileNotFoundError(
            f"{name} not found; install with: winget install --id Gyan.FFmpeg -e")
    _EXE_CACHE[name] = p
    return p


def ffmpeg() -> str:
    return _find_exe("ffmpeg")


def ffprobe() -> str:
    return _find_exe("ffprobe")


# GUI（pythonw 无控制台）spawn ffmpeg/ffprobe 时抑制黑框闪烁；
# POSIX 上为空 dict（CREATE_NO_WINDOW 是 Windows 专属参数）
SUBPROC_FLAGS = ({"creationflags": subprocess.CREATE_NO_WINDOW}
                 if sys.platform == "win32" else {})


@dataclass
class VideoInfo:
    path: Path
    width: int
    height: int
    fps: float
    frames: int  # 0 = 未知（按时长估算）
    duration: float
    rotation: int = 0

    @property
    def fps_str(self) -> str:
        # NVENC 需要确定的帧率；用常见精确值避免浮点噪声
        return f"{self.fps:.6f}"


# Matroska 系解复用器（MKV / WebM）
_MATROSKA_DEMUXERS = ("matroska", "webm")


def content_duration(fmt: dict) -> float:
    """内容时长（秒）：从第一个时间戳量到片尾的长度——分段数、片尾钳制、验证比对要的都是它。

    只有 Matroska 系（MKV / WebM）的 format.duration 是时间轴上的**绝对终点**（Info.Duration）：
    源片整体平移过时间戳（start_time > 0）时要减去起点，否则多切空段、验证误报丢尾。
    其余容器（MP4/MOV、MPEG-TS…）libavformat 给的已经是相对值，**不能再减**——减了会
    把片尾静默截掉，而验证照样通过（两边同一个函数算，偏差互相抵消；Reviewer 六审实测
    .ts 源少 1.4 秒、广播起点直接失败）。"""
    dur = float(fmt.get("duration") or 0)
    if (fmt.get("format_name") or "").split(",")[0] in _MATROSKA_DEMUXERS:
        try:
            start = float(fmt.get("start_time") or 0)
        except (TypeError, ValueError):      # "N/A" = 没有起点信息
            start = 0.0
        dur -= max(0.0, start)
    return max(0.0, dur)


def stream_rotation(stream: dict) -> int:
    return next((int(item["rotation"]) for item in stream.get("side_data_list", [])
                 if "rotation" in item), 0)


def probe(path: str | Path, *, timeout: float | None = None) -> VideoInfo:
    path = Path(path)
    if not path.exists():
        raise ValueError(f"文件不存在或已被移动/删除：{path}")
    # 瞬时失败重试：来源程序可能正占用文件（如 Wallpaper Engine 播放壁纸时
    # 的间歇性句柄），ffprobe 此时 stdout 输出 {}——用户实测"重试就成功"，
    # 对这类竞态自动重试而不是把误导向"无视频轨"的错误抛给用户
    last: Exception | None = None
    for _ in range(3):
        try:
            out = subprocess.run(
                [ffprobe(), "-v", "error", "-select_streams", "V:0",
                 "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate,nb_frames:stream_side_data=rotation",
                 "-show_entries", "format=duration,start_time,format_name",
                 "-of", "json", str(path)],
                capture_output=True, text=True, check=True, timeout=timeout, **SUBPROC_FLAGS,
            ).stdout
            data = json.loads(out)
            streams = data.get("streams") or []
            if not streams:
                raise KeyError("streams")     # 统一走下面的重试/报错路径
            st = streams[0]
            num, _, den = (st.get("avg_frame_rate") or st.get("r_frame_rate") or "25/1").partition("/")
            fps = float(num) / float(den or 1)
            duration = content_duration(data.get("format", {}))
            frames = int(st.get("nb_frames") or 0)
            if not frames and duration:
                frames = int(duration * fps)
            return VideoInfo(path, int(st["width"]), int(st["height"]),
                             fps, frames, duration, stream_rotation(st))
        except (subprocess.CalledProcessError, json.JSONDecodeError,
                KeyError, IndexError) as e:
            last = e
            time.sleep(0.4)
    _raise_read_error(last, path)


def _raise_read_error(last: Exception | None, path: Path) -> None:
    """流清单三次重试后仍读不到的人话报错（probe / probe_streams 共用）。"""
    if isinstance(last, KeyError):        # streams 键缺失：三次重试后仍读不到流
        raise ValueError(
            f"暂时无法读取视频流（已重试）：文件可能正被其他程序占用"
            f"（如 Wallpaper Engine 正在播放），稍后重试即可；"
            f"若持续出现，则文件可能没有视频轨或已损坏（{path.name}）")
    raise ValueError(
        f"无法读取视频流：文件可能没有视频轨（纯音频/数据流）、已损坏，"
        f"或不是本工具支持的封装（{path.name}）") from last


@dataclass
class StreamInfo:
    """源文件里的一路流（全流映射下的逐流编码决策用）。"""
    index: int                  # 源文件流序号
    codec_type: str             # video / audio / subtitle / data / attachment
    codec_name: str             # h264 / mjpeg / aac / mov_text / subrip …
    # 处置位里置 1 的标记名（default / attached_pic / forced …，即 ffprobe 的
    # stream_disposition 键名）
    disposition: frozenset[str] = frozenset()
    # 流时基 (分子, 分母)，即 ffprobe 的 time_base（如 (1, 1000)）：分段存档据此挑各路流都能
    # 精确表示的切点与寻址点（见 archive_job._plan_cuts / _seek_grid）；探测不到时为 None
    time_base: tuple[int, int] | None = None

    @property
    def attached_pic(self) -> bool:
        """封面图：封面在容器里是一路视频流，靠 attached_pic 处置位区分（MP4 的封面轨、
        Matroska 的封面附件读出来都是它）。"""
        return "attached_pic" in self.disposition


def _parse_time_base(text: object) -> tuple[int, int] | None:
    """ffprobe 的 time_base（"1/1000"）→ (1, 1000)；缺失或不是正经时基给 None。"""
    try:
        num, den = str(text).split("/")
        num_i, den_i = int(num), int(den)
    except (ValueError, AttributeError):
        return None
    return (num_i, den_i) if num_i > 0 and den_i > 0 else None


def probe_streams(path: str | Path, *, timeout: float | None = None) -> list[StreamInfo]:
    """源文件全部流的类型/编码/处置位（按容器流序号）。与 probe 同款瞬时失败重试。"""
    path = Path(path)
    if not path.exists():
        raise ValueError(f"文件不存在或已被移动/删除：{path}")
    last: Exception | None = None
    for _ in range(3):
        try:
            out = subprocess.run(
                [ffprobe(), "-v", "error",
                 "-show_entries", "stream=index,codec_type,codec_name,time_base:stream_disposition",
                 "-of", "json", str(path)],
                capture_output=True, text=True, check=True, timeout=timeout, **SUBPROC_FLAGS,
            ).stdout
            streams = json.loads(out).get("streams") or []
            if not streams:
                raise KeyError("streams")     # 统一走下面的重试/报错路径
            return [StreamInfo(int(s["index"]), s.get("codec_type", ""),
                               s.get("codec_name", ""),
                               # ffprobe 的 0/1 可能给成 int 也可能给成 bool
                               frozenset(k for k, v in (s.get("disposition") or {}).items() if v),
                               _parse_time_base(s.get("time_base")))
                    for s in streams]
        except (subprocess.CalledProcessError, json.JSONDecodeError,
                KeyError, IndexError, TypeError, ValueError) as e:
            last = e
            time.sleep(0.4)
    _raise_read_error(last, path)
