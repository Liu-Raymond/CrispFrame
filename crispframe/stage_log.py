"""Stage-boundary telemetry shared by GUI and CLI; no extra ffprobe/ffmpeg scans."""
from time import perf_counter


class StageLog:
    """Log only transitions and elapsed time, including interrupted stages (not success)."""

    def __init__(self, log, changed=None, *, clock=perf_counter):
        self.log = log
        self.changed = changed
        self.clock = clock
        self.label = None
        self.started = None

    def __enter__(self):
        return self

    def __call__(self, label):
        now = self.clock()
        self._finish(now)
        self.label, self.started = label, now
        self.log(f"  阶段：{label}")
        if self.changed is not None:
            self.changed(label, now)

    def _finish(self, now):
        if self.label is not None:
            self.log(f"  阶段耗时：{self.label} {max(0.0, now - self.started):.1f}s")
        self.label = self.started = None

    def __exit__(self, *_):
        self._finish(self.clock())
