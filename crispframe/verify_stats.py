"""Bounded parser for FFmpeg's leveled stderr; optional counts from its real input totals."""
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class DecodeCounts:
    packets: int
    frames: int


# FFmpeg inserts one or more component contexts before the *first* level token.
# Never look for a severity buried inside an error's free-form message.
_LINE = re.compile(r"^(?P<context>(?:\[[^\]\r\n]{1,384} @ (?:0x)?[0-9a-fA-F]+\] )*)"
                   r"\[(?P<level>panic|fatal|error|warning|info|verbose|debug|trace)\] ?(?P<body>.*)$")
_IN = re.compile(r"\[in#0/[A-Za-z0-9_,.-]+ @ (?:0x)?[0-9a-fA-F]+\] ")
_COUNT = re.compile(r"\s*Input stream #0:(\d{1,8}) \((video|audio)\): "
                    r"(\d{1,20}) packets read \(\d{1,20} bytes\); "
                    r"(\d{1,20}) frames decoded(?: \(\d{1,20} samples\))?; "
                    r"(\d{1,20}) decode errors;\s*")


class DecodeLog:
    def __init__(self, expected_index):
        self.index = expected_index
        self.count = None
        self.seen = 0
        self.incomplete = False
        self.ambiguous = False
        self.last_ambiguous = False
        self.probe_advice_expected = False

    def consume(self, raw):
        """Return a real diagnostic, or None for a non-error. Unknown lines fail closed."""
        line = raw.strip()
        advice = self.probe_advice_expected
        self.probe_advice_expected = False
        self.last_ambiguous = False
        if not line:
            return None
        parsed = _LINE.fullmatch(line)
        if not parsed:
            # This exact second line belongs to libavformat's preceding warning
            # for opaque attachments; arbitrary unclassified diagnostics do not.
            if advice and re.fullmatch(r"Consider increasing the value for the 'analyzeduration' \(\d+\) and 'probesize' \(\d+\) options", line):
                return None
            self.last_ambiguous = self.ambiguous = True
            return line
        ctx, level, body = parsed.group("context", "level", "body")
        self.probe_advice_expected = level == "warning" and body.startswith("Could not find codec parameters for stream ")
        if level in ("panic", "fatal", "error"):
            return ctx + body
        if level == "verbose" and _IN.fullmatch(ctx):
            # Log summaries are input demuxer/decoder statistics (not output
            # frames which may drop duplicate PTS). Never trust media tags,
            # output summaries, a different track, or malformed/repeated totals.
            row = _COUNT.fullmatch(body)
            if row:
                index, kind, packets, frames, errors = row.groups()
                if int(errors):
                    return f"解码器报告 {errors} 个错误（输入流 {index}）"
                if kind == "video" and int(index) == self.index:
                    self.seen += 1
                    if int(packets) > 0 and int(frames) > 0:
                        self.count = DecodeCounts(int(packets), int(frames))
            elif self.index is not None and body.lstrip().startswith(f"Input stream #0:{self.index} (video):"):
                self.incomplete = True
        return None

    def usable(self):
        return self.count if self.seen == 1 and not self.incomplete and not self.ambiguous else None
