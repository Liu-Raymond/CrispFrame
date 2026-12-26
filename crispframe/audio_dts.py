"""Evidence for a narrow FFmpeg null-muxer AAC timestamp collision; fail closed.

Never modifies media or returns compressed payloads: ffprobe emits header fields
and packet digests only. Indices here follow the caller's explicit output map
(main moving video, then all audio). All other DTS reports stay failures.
"""
from contextlib import contextmanager, ExitStack
from itertools import zip_longest
import json
from pathlib import Path
import re
import subprocess
from threading import Thread

from .ffutils import ffprobe, SUBPROC_FLAGS

NULL_DTS = re.compile(r"\[null @ (?:0x)?[0-9a-fA-F]+\] Application provided invalid, non monotonically increasing dts to muxer in stream (\d{1,8}): (-?\d{1,20}) >= (-?\d{1,20})")
_DIGEST = re.compile(r"SHA256:[0-9a-fA-F]{64}")

def _streams(path):
    args = [ffprobe(), "-v", "error", "-select_streams", "a", "-show_streams",
            "-show_format", "-show_data_hash", "SHA256", "-show_entries",
            "format=format_name,start_time:stream=codec_name,sample_rate,channels,channel_layout,time_base,extradata_hash",
            "-of", "json", str(path)]
    res = subprocess.run(args, capture_output=True, **SUBPROC_FLAGS)
    if res.returncode or res.stderr.strip():
        raise ValueError("无法核对音轨信息")
    data = json.loads(res.stdout)
    return data["format"], data["streams"]

@contextmanager
def _packets(path, number):
    args = [ffprobe(), "-v", "error", "-select_streams", f"a:{number}",
            "-show_packets", "-show_entries", "packet=dts,pts,duration,data_hash:packet_side_data=side_data_type,skip_samples,discard_padding",
            "-show_data_hash", "SHA256", "-of", "compact=p=0", str(path)]
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="ascii", errors="replace", **SUBPROC_FLAGS)
    noisy = []
    def drain():
        for line in proc.stderr:
            if line.strip() and not noisy:
                noisy.append(True)
    thread = Thread(target=drain, daemon=True)
    thread.start()
    def rows():
        for line in proc.stdout:
            fields = [pair.split("=", 1) for pair in line.strip().split("|")]
            if not all(len(pair) == 2 for pair in fields):
                raise ValueError("音频包元数据缺失")
            values = dict(fields)
            if len(values) != len(fields):
                raise ValueError("音频包附加信息不唯一")
            base = {"pts", "dts", "duration", "data_hash"}
            extra = set(values)-base
            prefix = "side_datum/skip_samples:"
            skip = {prefix + key for key in ("side_data_type", "skip_samples", "discard_padding")}
            if not base.issubset(values) or (extra and (extra != skip or values[prefix+"side_data_type"] != "Skip Samples")):
                raise ValueError("音频包含无法对照的包字段或附加信息")
            digest = values["data_hash"]
            pts, dts, duration = (int(values[k]) for k in ("pts", "dts", "duration"))
            if pts != dts or duration <= 0 or not _DIGEST.fullmatch(digest):
                raise ValueError("音频包时间或指纹不可核实")
            yield dts, duration, (digest, tuple(sorted((k, values[k]) for k in extra)))
        code = proc.wait()
        thread.join()
        if code or noisy:
            raise ValueError("音频包扫描失败")
    try:
        yield rows()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        thread.join()
        proc.stdout.close()
        proc.stderr.close()

def _prove_pairs(a, b, events, rate, cancel):
    # a: sample ticks; b: milliseconds. Each alarm must map to the same
    # duplicate instant, not merely be close to some timestamp anywhere.
    remaining = set()
    for before, after in events:
        if after < 0 or after * 1000 % rate or not 0 < (before-after)*1000 <= rate:
            raise ValueError("临时输出的回退幅度或时刻不符合毫秒舍入")
        stamp = after * 1000 // rate
        if stamp in remaining:
            raise ValueError("同一时刻出现多次异常")
        remaining.add(stamp)
    old = None
    n = 0
    for i, (x, y) in enumerate(zip_longest(a, b)):
        if cancel and i % 256 == 0 and cancel():
            raise InterruptedError("验证被用户取消")
        if x is None or y is None:
            raise ValueError("两边音频包数不同")
        s, sd, sh = x
        t, td, th = y
        if sh != th or abs(s*1000-t*rate) > rate:
            raise ValueError("音频包内容或时间与源片不符")
        if old is None:
            if s != 0 or t != 0:
                raise ValueError("非零起点需要单独核对")
        else:
            ps, pd, pt, ptd = old
            if s <= ps or s != ps+pd or t < pt:
                raise ValueError("源片不连续或成品时间戳倒退")
            if t == pt:
                # Matroska reports nominal AAC-LC frame length for the
                # collapsed packet, not the MP4 one-sample duration.
                if t not in remaining or (s-ps)*1000 >= rate or abs(ptd*rate-1024*1000) > rate:
                    raise ValueError("成品重复时间戳无法与源片及本次警告对应")
                remaining.remove(t)
            elif abs(pd*1000-ptd*rate) > rate:
                raise ValueError("音频包时长无法与源片对应")
        old = s, sd, t, td
        n += 1
    if not old or remaining:
        raise ValueError("未找到与警告精确对应的源片时间戳")
    s, sd, t, td = old
    if abs((s+sd)*1000-(t+td)*rate) > rate:
        raise ValueError("音轨结尾时间不一致")
    return n

def prove_audio_collisions(src: Path, out: Path, events, cancel=None):
    source_format, source = _streams(src)
    target_format, target = _streams(out)
    if ("mp4" not in source_format["format_name"].split(",") or
        "matroska" not in target_format["format_name"].split(",") or
        source_format.get("start_time") != "0.000000" or
        target_format.get("start_time") != "0.000000" or len(source) != len(target)):
        raise ValueError("容器、起点或音轨布局不符合可核实条件")
    counts = {}
    for index, warnings in events.items():
        if index < 1 or index > len(target):
            raise ValueError("警告不属于已映射的音轨")
        a, b = source[index-1], target[index-1]
        rate = int(a["sample_rate"])
        if not 8000 <= rate <= 192000 or a["codec_name"] != "aac" or a["time_base"] != f"1/{rate}" or b["time_base"] != "1/1000":
            raise ValueError("音频编码或时基不符合可核实条件")
        for key in ("codec_name", "sample_rate", "channels", "channel_layout", "extradata_hash"):
            if not a.get(key) or a[key] != b.get(key):
                raise ValueError("音频配置不一致或不完整")
        if not _DIGEST.fullmatch(a["extradata_hash"]):
            raise ValueError("无法核对解码配置")
        with ExitStack() as stack:
            x = stack.enter_context(_packets(src, index-1))
            y = stack.enter_context(_packets(out, index-1))
            counts[index] = _prove_pairs(x, y, warnings, rate, cancel)
    return counts
