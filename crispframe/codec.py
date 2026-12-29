"""编码设置引擎：CRF/preset 模式，SVT-AV1 软编存档工作流为默认。

参数基准来自用户验证过的 video-archive-svtav1 工作流（crf30/preset4/tune=0/MKV）：
- 定版配方：crf30/preset4/tune=0；质量档位注记：25-27 稳 / 30 甜点 / 32 省
- ffmpeg 9 已无 -vsync；容器相关（movflags）只发给 mp4 系
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass, field, fields, asdict

from .ffutils import StreamInfo, ffmpeg, SUBPROC_FLAGS

# x264/x265 的 preset 用名称（数值不通用）；1-10 → 列表序
# ---------------------------------------------------------------- 视频容器清单
# muxer 键 → 定义。字幕策略三档：copy 原样 / mov_text 转换（mp4 系）/ drop 丢弃
#（容器不支持字幕轨）。音轨默认 copy，不兼容由 ffmpeg 报错透出（说明列有提示）。
VIDEO_CONTAINERS: dict[str, dict] = {
    "matroska": {"label": "MKV（推荐·全兼容）", "ext": ".mkv", "subs": "copy",
                 "note": "字幕/多音轨/章节原样保留（MP4 的 tx3g 字幕自动转 srt）"},
    "mp4":      {"label": "MP4（通用）", "ext": ".mp4", "subs": "mov_text",
                 "note": "兼容性最好；字幕转 mov_text，个别音频需转 AAC"},
    "mov":      {"label": "MOV（QuickTime）", "ext": ".mov", "subs": "mov_text",
                 "note": "苹果生态；限制同 MP4"},
    "m4v":      {"label": "M4V（iTunes）", "ext": ".m4v", "subs": "mov_text",
                 "note": "Apple TV/iTunes；限制同 MP4"},
    "avi":      {"label": "AVI（老式）", "ext": ".avi", "subs": "drop",
                 "note": "老容器：不支持字幕，AV1/HEVC 兼容性差"},
    "webm":     {"label": "WebM（网页）", "ext": ".webm", "subs": "drop",
                 "note": "不支持字幕轨；音轨只吃 Opus/Vorbis（需转 AAC 输出会失败）"},
    "flv":      {"label": "FLV（Flash/直播）", "ext": ".flv", "subs": "drop",
                 "note": "网站/推流常用；不支持字幕"},
    "mpegts":   {"label": "MPEG-TS（电视/推流）", "ext": ".ts", "subs": "drop",
                 "note": "电视广播/网络推流；不支持软字幕"},
    "mpeg":     {"label": "MPEG-PS（VCD/DVD 系）", "ext": ".mpg", "subs": "drop",
                 "note": "老式光盘容器；仅 MPEG 系视频编码"},
    "vob":      {"label": "VOB（DVD 对象）", "ext": ".vob", "subs": "drop",
                 "note": "DVD 影片切片；仅 MPEG-2 系"},
    "asf":      {"label": "ASF/WMV（微软）", "ext": ".asf", "subs": "drop",
                 "note": "微软流媒体；仅 WMV/VC-1 系"},
    "3gp":      {"label": "3GP（老手机）", "ext": ".3gp", "subs": "mov_text",
                 "note": "3G 手机录像；限制同 MP4 系"},
    "3g2":      {"label": "3G2（老手机 CDMA）", "ext": ".3g2", "subs": "mov_text",
                 "note": "限制同 MP4 系"},
    "ogg":      {"label": "Ogg（开源）", "ext": ".ogv", "subs": "drop",
                 "note": "开源容器；音轨 Vorbis/Theora 系"},
    "nut":      {"label": "NUT（实验·全能）", "ext": ".nut", "subs": "drop",
                 "note": "实验性容器；srt 字幕 copy 不被接受（自动丢弃）"},
    "mxf":      {"label": "MXF（广电）", "ext": ".mxf", "subs": "drop",
                 "note": "广播级专业容器；限制严格"},
    "dv":       {"label": "DV（磁带）", "ext": ".dv", "subs": "drop",
                 "note": "DV 磁带格式；仅 DV 视频"},
    "gxf":      {"label": "GXF（广电）", "ext": ".gxf", "subs": "drop",
                 "note": "广播级；MPEG/MJPEG 系"},
    "wtv":      {"label": "WTV（Windows 电视录制）", "ext": ".wtv", "subs": "drop",
                 "note": "Windows Media Center 录制格式；srt 字幕 copy 不被接受（自动丢弃）"},
    "rm":       {"label": "RM（RealMedia）", "ext": ".rm", "subs": "drop",
                 "note": "远古流媒体；muxer 硬限最多 2 条流，多音轨/字幕源不可用"},
}

_muxers_cache: list[str] | None = None


def available_muxers() -> list[str]:
    """本机 ffmpeg 实际支持 muxing 的格式名（首次调用后缓存）。

    `ffmpeg -muxers` 输出行形如 " DE ac3   Raw AC-3"（2 字符标志 + 名字 +
    描述），标志含 E = Muxing supported。"""
    global _muxers_cache
    if _muxers_cache is None:
        try:
            out = subprocess.run([ffmpeg(), "-hide_banner", "-muxers"],
                                 capture_output=True, text=True,
                                 **SUBPROC_FLAGS).stdout
            names = []
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 2 and len(parts[0]) <= 2 and "E" in parts[0]:
                    names.append(parts[1])
            _muxers_cache = names or sorted(VIDEO_CONTAINERS)
        except Exception:  # noqa: BLE001  ffmpeg 缺失时退回静态清单
            _muxers_cache = sorted(VIDEO_CONTAINERS)
    return _muxers_cache


# 编码器族 → 兼容容器集（ffmpeg 9.0.2 full 实测：单音轨 / 多音轨 / 带字幕
# 三种源形态逐一编码验证；muxer 层硬拒不兼容组合，如
# "av1 only supported in MP4 and AVIF"；rm muxer 硬限最多 2 条流，
# 与多音轨存档语义冲突，任何族都不含）。未列出的编码器默认全清单可用。
_CODEC_FAMILY_CONTAINERS = {
    "av1":  {"matroska", "mp4", "avi", "flv", "mpegts", "asf", "nut", "wtv"},
    "h264": {"matroska", "mp4", "mov", "m4v", "avi", "flv", "mpegts", "asf",
             "3gp", "3g2", "nut", "wtv"},
    "hevc": {"matroska", "mp4", "mov", "avi", "flv", "mpegts", "nut"},
}

_CODEC_FAMILY = {   # 编码器键 → 族
    "svtav1": "av1", "av1_nvenc": "av1",
    "libx264": "h264", "h264_nvenc": "h264",
    "libx265": "hevc", "hevc_nvenc": "hevc",
}


def codec_family(encoder_key: str) -> str | None:
    return _CODEC_FAMILY.get(encoder_key)


def available_containers(encoder_key: str | None = None) -> dict[str, dict]:
    """清单 ∩ 本机 ffmpeg 实际支持（保持定义顺序）。
    给出 encoder_key 时再按该编码器的实测兼容集过滤。"""
    muxers = set(available_muxers())
    family = _CODEC_FAMILY.get(encoder_key or "")
    allowed = _CODEC_FAMILY_CONTAINERS.get(family) if family else None
    return {k: v for k, v in VIDEO_CONTAINERS.items()
            if k in muxers and (allowed is None or k in allowed)}


def sub_codec_for(container: str) -> str:
    """容器的字幕编码策略：copy / mov_text / drop（见 VIDEO_CONTAINERS 定义）。"""
    return VIDEO_CONTAINERS.get(container, {"subs": "drop"})["subs"]


_CONTAINER_BY_EXT = {spec["ext"]: key for key, spec in VIDEO_CONTAINERS.items()}


def container_key_for(name_or_ext: str) -> str | None:
    """容器键或扩展名（带点 / 不带点，不分大小写）→ 容器键；都不认识返回 None。
    CLI --container 与 -o 的扩展名、容器键互通（`mp4` / `.mp4` 同义）。"""
    s = name_or_ext.lower()
    if s in VIDEO_CONTAINERS:
        return s
    return _CONTAINER_BY_EXT.get(s if s.startswith(".") else "." + s)


# 存档输出像素格式映射：源 pix_fmt → (位深, 输出 pix_fmt)。
# 严格元数据一致只保证表内格式；4:2:2/4:4:4/yuvj 等源不在表内，
# 由调用方预检拒绝（编码后验证必不一致，提前失败避免空转）。
_ARCHIVE_PIX_MAP = {
    "yuv420p": (8, "yuv420p"),
    "yuv420p10le": (10, "yuv420p10le"),
}


def canvas_size(width: int, height: int, rotation: int = 0) -> tuple[int, int]:
    """保持原高，只扩宽。每侧补偶数列，确保 4:2:0 色度采样对齐。"""
    if rotation % 180 == 90:
        width, height = height, width
    extra = max(0, 16 * height - 9 * width)
    return width + 4 * ((extra + 18) // 36), height


def archive_pix_fmt(src_pix: str) -> tuple[int, str] | None:
    """源像素格式 → (位深, 输出 pix_fmt)；不在支持表内返回 None。"""
    return _ARCHIVE_PIX_MAP.get(src_pix)


# ---------------------------------------------------------------------------
# SVT-AV1 的 8K 级 preset 限制（2026-11-04 实测钉界）
# preset4 拒绝域：7104x4312 / 7680x2880(22.1M) / 6000x4000 / 7680x4320；
# 通过域：4320x2880 / 5120x2880 / 7104x2880(20.5M) / 3840x4312 / 7680x1080。
# 结论：面积制（宽高需同时大：单边超不触发），阈值在 20.5M~22.1M 之间，
# ffmpeg 报 "Error setting encoder parameters: bad parameter (0x80001005)"，
# SVT 明示 "8k+ resolution support is limited to M5 and faster presets"。
# 阈值取保守 20M（≈5000x4000）：绝不漏拒（宁可多升档——preset5 只是更慢些）。
SVT_8K_AREA = 20_000_000


def svtav1_fix_preset(preset: int, width: int, height: int) -> tuple[int, bool]:
    """8K 级分辨率（面积 ≥ SVT_8K_AREA）SVT-AV1 拒绝 preset<5：
    返回 (修正后 preset, 是否上调)；preset≥5 原样返回。"""
    if preset < 5 and width * height >= SVT_8K_AREA:
        return 5, True
    return preset, False


def is_svt_8k_error(msg: str) -> bool:
    """SVT 8K preset 拒绝的报错特征：只认 SVT 原生的专属错误行。

    不拿 "libsvtav1 + bad parameter" 兜底：ffmpeg 这行包装对 SVT 的所有参数拒绝
    一字不差（帧率超限、分辨率非法……都是它），当 8K 标志会把别的失败误判成
    8K——白升一档 preset5 重试，还把失败原因报错（2026-12-22 封面图轨 90000fps
    被拒即此类）。pipeline 的 stderr 收集保留 Svt[error] 行，8K 拒绝必有
    "limited to M5" 这行。"""
    m = msg.lower()
    return "limited to m5" in m or "8k+ resolution support" in m


# 全流映射下字幕通用策略对 MKV 是 copy，但 MKV 不收 MP4 的 tx3g（matroska
# muxer："Subtitle codec mov_text is not supported"，头都写不出来）。
_MKV_UNSUPPORTED_TEXT_SUBS = {"mov_text"}
_MKV_TEXT_SUB_FALLBACK = "srt"

# ffmpeg 认得的处置位名（libavutil 的 AV_DISPOSITION_*）。清单外的标记不带：别的版本
# 的 ffmpeg 不认会让合并直接失败，最坏也不过是少一个无关紧要的标记
_DISPOSITION_FLAGS = ("default", "dub", "original", "comment", "lyrics", "karaoke",
                      "forced", "hearing_impaired", "visual_impaired", "clean_effects",
                      "attached_pic", "timed_thumbnails", "captions", "descriptions",
                      "metadata", "dependent", "still_image", "multilayer")
_DISPOSITION_SPEC = {"video": "v", "audio": "a", "subtitle": "s"}
# MKV 目标下封面图转成 Matroska 封面附件：Matroska 没有封面轨标记，一路单帧视频轨
# 既不被播放器当封面，成品再存档时也没有 attached_pic 可认、会被当视频重编而失败
# （2026-12-22 实测第三代存档挂）。只认能原样落成图片文件的编码，其余仍按视频轨保留
_COVER_FILES = {"mjpeg": ("jpg", "image/jpeg"), "png": ("png", "image/png")}


def _disposition_value(disposition: frozenset[str]) -> str:
    """ffmpeg `-disposition` 的取值：置位的标记按清单顺序用 + 连起来；一个都没有就是 0。"""
    return "+".join(f for f in _DISPOSITION_FLAGS if f in disposition) or "0"


@dataclass
class CoverFile:
    """MKV 目标下转成 Matroska 封面附件的封面图（合并时从源片把图片字节原样抽出来挂上）。"""
    n_video: int      # 源片（与分片）里这一路的视频类型内序号
    codec: str
    ext: str          # jpg / png / webp
    mime: str


@dataclass
class StreamPlan:
    """全流映射下逐流修正的编码计划（stream_overrides 的产物）。"""
    seg_args: list[str] = field(default_factory=list)    # 段编码追加参数
    merge_args: list[str] = field(default_factory=list)  # 合并追加参数：挂回字幕的编码
    notes: list[str] = field(default_factory=list)       # 给用户看的说明行
    # 不进分片、合并时直接从源片转码挂回的字幕：(源字幕序号, 源编码, 目标编码)
    transcoded_subs: list[tuple[int, str, str]] = field(default_factory=list)
    # 音轨转码模式：成品音轨在合并时直接从源片整条转码（merge_maps 里的 1:a:N），不取分片里那份
    audio_from_source: bool = False
    # ---- 以下是成品布局：只在合并时生效、不进任务指纹（分片不受它们影响）----
    merge_maps: list[str] = field(default_factory=list)      # 逐流映射（源片顺序；空 = -map 0）
    base_sub_args: list[str] = field(default_factory=list)   # 退回 -map 0 时挂回字幕的参数
    dispositions: list[tuple[str, str]] = field(default_factory=list)   # ("-disposition:v:0", "default")
    cover_files: list[CoverFile] = field(default_factory=list)
    n_attach: int = 0                                             # 源片自带的附件数（字体等）
    main_video: int = 0                                           # 主视频（第一路非封面视频）的类型内序号

    @property
    def subs_from_source(self) -> int:
        return len(self.transcoded_subs)


def subtitle_transcode_target(src_codec: str, container: str) -> str | None:
    """某一路字幕在目标容器里的编码：None = 原样 copy；否则是须转成的编码。
    MKV 系（copy）只对 MKV 装不下的 mov_text（MP4 的 tx3g）转 srt；MP4 系的
    通用策略本来就是全部转 mov_text。"""
    strategy = sub_codec_for(container)
    if strategy != "copy":        # 容器不收字幕（drop）时无从转码；mov_text 系照通用策略
        return None if strategy == "drop" else strategy
    return (_MKV_TEXT_SUB_FALLBACK if src_codec in _MKV_UNSUPPORTED_TEXT_SUBS
            else None)


def stream_overrides(streams: list[StreamInfo], cs: CodecSettings) -> StreamPlan:
    """全流映射下的逐流编码修正（GUI/CLI/API 共用的 run_segmented 调用）。

    段编码参数必须追加在通用编码参数之后（ffmpeg 同一流上后出现的选项覆盖
    先出现的）。`-map 0` 时 `-c:v`/`-c:s` 对同类所有流生效，而只有主视频轨该重编：
    - 封面图（attached_pic）原样 copy（seg_args）。封面在容器里是一路视频流，帧率
      是封装时随手给的（MP4 常见 r_frame_rate 90000/1、时基 1/90000），当视频
      送进 SVT-AV1 直接被拒（上限 240fps），整片存档失败（2026-12-22 用户实证）。
      **只对封面图 copy**：copy 的视频流在输出侧 -ss 之后要等到下一个关键帧才出包，
      段内没有关键帧就整段为空——真正的第二路视频轨保持通用重编（Reviewer 实测
      copy 会让它每个段边界丢最多一个 GOP）。
    - 要换编码的字幕流（MKV 不收的 tx3g、MP4 系一律转 mov_text）**不进分片**：
      段编码用负映射剔除（seg_args），合并时直接从源片转码挂回（merge_args，
      源片是合并命令的输入 1）。原因：输出侧 -ss 对重编码的字幕只丢包不平移
      时间戳，寻址出来的段里字幕还是源片绝对时间，把段时长与 concat 偏移全带歪
      （MKV srt → MP4 分段存档字幕错位即此，2026-12-22 复现）；原样 copy 的字幕
      不受影响，照旧留在分片里随段走。

    合并时还让成品布局跟源片对齐（concat demuxer 不传递处置位、ffmpeg 只按自己的
    规则重打 default；Matroska 没有封面轨标记）：
    - 每一路的处置位按源片显式写回（dispositions）；转码挂回的字幕放回源片里的位置
      （merge_maps，按源片顺序逐流映射；没有挂回字幕时仍是通用的 -map 0）；
    - MKV 目标：封面图转成 Matroska 封面附件（cover_files）——一路单帧视频轨既
      不被播放器当封面，成品再存档时也没有 attached_pic 可认、会被当视频重编而失败。
    流序号用类型内序号（v:1 / s:0），与 -map 0 -dn 丢掉的数据流无关。"""
    plan = StreamPlan()
    strategy = sub_codec_for(cs.container)
    # 源片自带的附件会随分片进成品：封面附件的序号排在它们之后
    plan.n_attach = sum(1 for st in streams if st.codec_type == "attachment")
    # ---- 段编码 ----
    n_video = 0
    main_found = False
    for st in streams:
        if st.codec_type != "video":
            continue
        if n_video > 0 and st.attached_pic:
            plan.seg_args += [f"-c:v:{n_video}", "copy"]
            cover_file = _COVER_FILES.get(st.codec_name) if cs.container == "matroska" else None
            if cover_file:
                plan.cover_files.append(CoverFile(n_video, st.codec_name, *cover_file))
                plan.notes.append(f"封面图（{st.codec_name}，流 #{st.index}）原样保留为 MKV 封面附件")
            else:
                plan.notes.append(f"封面图（{st.codec_name}，流 #{st.index}）原样保留，不重编")
        elif not main_found:
            # 第一路要重编的视频 = 主视频（封面排在它前面时序号不为 0）：分段存档开工前
            # 单独量它的时间网格（archive_job._video_grid）
            plan.main_video, main_found = n_video, True
        n_video += 1

    # 字幕：留在分片里的（copy）与转码挂回的分开记——退回通用 -map 0 时成品里的字幕轨
    # 序号要先数完 copy 的才知道
    subs_mapped = cs.subtitle_mode != "drop" and strategy != "drop"
    transcoded: list[tuple[int, StreamInfo, str]] = []
    kept_subs = n_sub = 0
    for st in streams:
        if st.codec_type != "subtitle":
            continue
        target = subtitle_transcode_target(st.codec_name, cs.container) if subs_mapped else None
        if target is None:
            kept_subs += 1
        else:
            transcoded.append((n_sub, st, target))
        n_sub += 1
    ext = cs.ext().lstrip(".").upper()
    reason = (f"{ext} 容器装不下" if strategy == "copy"   # MKV：只有装不下的才转
              else f"{ext} 容器的字幕统一为 {transcoded[0][2]}") if transcoded else ""
    for n_sub, st, target in transcoded:
        plan.seg_args += ["-map", f"-0:s:{n_sub}"]
        plan.transcoded_subs.append((n_sub, st.codec_name, target))
        plan.notes.append(f"字幕流 #{st.index}（{st.codec_name}）{reason}，"
                          f"合并时直接从源片转为 {target}")

    # ---- 成品布局（合并期专用；不进任务指纹——分片不受影响）----
    # 成品里的流按源片顺序排：留在分片里的按"分片内类型内序号"取（数据流已 -dn 不占
    # 号；转码挂回的字幕、转成附件的封面不进成品轨道，也不占号），挂回的字幕直接取自
    # 源片（输入 1）。处置位按源片写回：concat 不传递处置位，ffmpeg 只给"同类型多于
    # 一路"的第一路补 default——单音轨丢 default、多轨时标的不一定是源片标的那路
    trans = {n_sub: target for n_sub, _, target in transcoded}
    covers = {c.n_video for c in plan.cover_files}
    # 音轨转码（aac）：成品音轨不取分片里那份，合并时直接从源片整条转码。分片里的音轨是
    # 流拷贝，MKV 封装器会把源片的编码器延迟（initial_padding，AAC 1024 采样）写进**每个**
    # 分片的 CodecDelay，解复用器据此给每个分片的首包挂"跳过 1024 采样"——在合并里把分片
    # 的音轨解码重编，每个段边界就少一帧（2026-12-23 实测 12s/4 段：每处 47ms 空洞）。
    # 原样拷贝合并不受影响（整条流只在开头跳一次）。音轨本来也不需要分段：源片一个编码器
    # 走到底，与不分段的存档完全一致；时间轴用 -itsoffset 对到分片那一边（同挂回的字幕）
    audio_back = cs.audio_mode == "aac"
    plan.audio_from_source = audio_back and any(st.codec_type == "audio" for st in streams)
    part_n = {"video": 0, "audio": 0, "subtitle": 0}   # 分片里的类型内序号（留在分片里的流）
    out_n = {"video": 0, "audio": 0, "subtitle": 0}    # 成品里的类型内序号
    n_src_sub = n_back = n_src_aud = 0
    for st in streams:
        ctype = st.codec_type
        if ctype not in _DISPOSITION_SPEC or (ctype == "subtitle" and not subs_mapped):
            continue            # 数据流已丢、附件不带处置位；-sn 时成品里没有字幕
        if ctype == "video" and part_n["video"] in covers:
            part_n["video"] += 1
            continue
        if ctype == "subtitle":
            target = trans.get(n_src_sub)              # 源片字幕序号
            n_src_sub += 1
            if target:                                 # 没进分片：从源片挂回，不占分片序号
                src = f"1:s:{n_src_sub - 1}"
            else:
                src = f"0:s:{part_n['subtitle']}"
                part_n["subtitle"] += 1
        elif ctype == "audio" and plan.audio_from_source:
            target = None
            src = f"1:a:{n_src_aud}"                   # 从源片转码挂回，不占分片序号
            n_src_aud += 1
        else:
            target = None
            src = f"0:{_DISPOSITION_SPEC[ctype]}:{part_n[ctype]}"
            part_n[ctype] += 1
        n = out_n[ctype]
        out_n[ctype] += 1
        if trans or plan.audio_from_source:             # 有从源片挂回的流：全部逐流列出才保得住源片顺序
            plan.merge_maps += ["-map", src]
        if target:
            plan.merge_args += [f"-c:s:{n}", target]
            plan.base_sub_args += ["-map", src, f"-c:s:{kept_subs + n_back}", target]
            n_back += 1
        plan.dispositions += [(f"-disposition:{_DISPOSITION_SPEC[ctype]}:{n}",
                               _disposition_value(st.disposition))]
    if trans or plan.audio_from_source:
        plan.merge_maps += ["-map", "0:t?"]      # 附件（字体等）整轨带上
    elif plan.cover_files:
        plan.merge_maps = ["-map", "0"] + [a for c in plan.cover_files
                                           for a in ("-map", f"-0:v:{c.n_video}")]
    return plan


@dataclass
class EncoderSpec:
    key: str                     # 设置键（ENCODERS 字典键 / CodecSettings.encoder）
    name: str                    # GUI 显示名
    draft: bool                  # 草稿档（NVENC）
    crf_range: tuple[int, int]
    crf_default: int
    crf_notes: dict[int, str]    # 滑杆刻度注记
    preset_range: tuple[int, int]
    preset_default: int
    depths: tuple[int, ...] = (8, 10)
    depth_default: int = 10
    note: str = ""
    ffcodec: str = ""            # ffmpeg -c:v 值；空 = 同 key（svtav1 → libsvtav1）

    def codec_args(self, crf: int, preset: int, depth: int,
                   mode: str = "crf", bitrate_kbps: int = 12000) -> list[str]:
        raise NotImplementedError

    @property
    def ffmpeg_name(self) -> str:
        return self.ffcodec or self.key


def _pix(depth: int) -> str:
    return "yuv420p10le" if depth >= 10 else "yuv420p"


class _SvtAv1(EncoderSpec):
    def codec_args(self, crf, preset, depth, mode="crf", bitrate_kbps=12000):
        args = ["-c:v", "libsvtav1", "-preset", str(int(preset))]
        if mode == "crf":
            # tune=0 = VQ 视觉优化（用户验证的存档工作流参数）
            args += ["-crf", str(int(crf)), "-svtav1-params", "tune=0"]
        else:
            args += ["-rc", "vbr", "-b:v", f"{int(bitrate_kbps)}k"]
        args += ["-pix_fmt", _pix(depth)]
        return args


ENCODERS: dict[str, EncoderSpec] = {
    "svtav1": _SvtAv1("svtav1", "SVT-AV1 软编", False,
                      (0, 63), 30, {25: "稳", 27: "稳", 30: "甜点", 32: "省"},
                      (1, 13), 4, (8, 10), 10,
                      "CPU 软编，同画质体积最小", ffcodec="libsvtav1"),
}


# ---------------------------------------------------------------- 设置

@dataclass
class CodecSettings:
    encoder: str = "svtav1"
    quality_mode: str = "crf"        # crf（推荐）| abr（平均码率）
    crf: int = 30
    bitrate_kbps: int = 12000
    preset: int = 4                  # 语义随编码器：svt 1-13 / x26x 1-10 / nvenc 1-7
    bit_depth: int = 10              # 8 | 10
    container: str = "matroska"      # mkv（推荐·全兼容）| mp4 | mov | …（键=VIDEO_CONTAINERS）
    audio_mode: str = "copy"         # copy | aac
    audio_bitrate_kbps: int = 192
    subtitle_mode: str = "copy"      # copy | drop

    canvas_blur: int = 0

    def output_template(self) -> str:
        from .output import DEFAULT_NAME
        if self.canvas_blur:
            return "{name}.cf.blur-hq"
        return DEFAULT_NAME

    def encoding_label(self) -> str:
        if self.canvas_blur:
            return "H.264 高保真填充（中心区域优先）"
        return f"SVT-AV1 crf{self.crf}/preset{self.preset}"

    # —— 序列化（配置文件用） ——
    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "CodecSettings":
        valid = {f.name for f in fields(CodecSettings)}
        s = CodecSettings()
        for k, v in (d or {}).items():
            if k in valid:
                setattr(s, k, v)
        spec = ENCODERS.get(s.encoder)
        if spec is None:
            s.encoder, spec = "svtav1", ENCODERS["svtav1"]
        s.crf = max(spec.crf_range[0], min(spec.crf_range[1], int(s.crf)))
        s.preset = max(spec.preset_range[0], min(spec.preset_range[1], int(s.preset)))
        if s.bit_depth not in spec.depths:
            s.bit_depth = spec.depth_default
        if s.container == "mkv":          # 旧配置的简写键迁移为 muxer 键
            s.container = "matroska"
        if s.container not in VIDEO_CONTAINERS:
            s.container = "matroska"
        if s.quality_mode not in ("crf", "abr"):
            s.quality_mode = "crf"
        return s

    def spec(self) -> EncoderSpec:
        return ENCODERS[self.encoder]

    def ext(self) -> str:
        return VIDEO_CONTAINERS.get(self.container, {"ext": ".mkv"})["ext"]


# ---------------------------------------------------------------- ffmpeg 命令构建

def video_codec_args(s: CodecSettings) -> list[str]:
    if s.canvas_blur:
        if s.container not in ("mp4", "matroska"):
            raise ValueError("高保真填充需要非零模糊档位和 MP4 或 MKV")
        return ["-c:v", "libx264", "-preset", "medium", "-crf", "22",
                "-x264-params", "aq-mode=1", "-pix_fmt", _pix(s.bit_depth)]
    return s.spec().codec_args(s.crf, s.preset, s.bit_depth,
                               s.quality_mode, s.bitrate_kbps)


def audio_args(s: CodecSettings) -> list[str]:
    if s.audio_mode == "aac":
        return ["-c:a", "aac", "-b:a", f"{int(s.audio_bitrate_kbps)}k"]
    return ["-c:a", "copy"]


def sub_args(s: CodecSettings) -> list[str]:
    if s.subtitle_mode == "drop":
        return ["-sn"]
    # 字幕编码按容器策略（copy/mov_text/drop，见 VIDEO_CONTAINERS）；
    # 映射本身由调用方的 -map 负责，这里只出编码方式
    strategy = sub_codec_for(s.container)
    if strategy == "drop":
        return ["-sn"]            # 容器不支持字幕轨（如 AVI/WebM/FLV）
    enc = "mov_text" if strategy == "mov_text" else "copy"
    return ["-map", "1:s?", "-c:s", enc]


def build_encode_config_kwargs(s: CodecSettings, map_all: bool = True) -> dict:
    """生成 pipeline.EncodeConfig 的字段（存档全流映射）。

    字幕映射由 -map 完成，这里只定编码方式（drop / 按容器策略）。"""
    if s.subtitle_mode == "drop":
        subs = ["-sn"]
    else:
        strategy = sub_codec_for(s.container)
        subs = ["-sn"] if strategy == "drop" else ["-c:s", strategy]
    return {
        "args": video_codec_args(s),
        "audio_args": audio_args(s),
        "sub_args": subs,
        "map_all_streams": map_all,
    }
