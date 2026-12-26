"""Low-cost measurements for a single encoder attempt. Never mix resumed work with live FPS."""
from collections import deque
import ctypes
import os


class RecentRate:
    """A bounded recent window. Each retry/segment gets a fresh time and frame origin."""
    def __init__(self, start):
        self.samples = deque([(start, 0)], maxlen=64)
        self.last_emit = start

    def update(self, now, frames):
        q = self.samples
        if now < q[-1][0] or frames < q[-1][1]:
            return None
        # Preserve one anchor just before the window, but do not retain the whole movie.
        while len(q) > 1 and q[1][0] <= now - 8:
            q.popleft()
        if now > q[-1][0]:
            q.append((now, frames))
        if now - self.last_emit < 2 or now == q[0][0]:
            return None
        self.last_emit = now
        return (frames - q[0][1]) / (now - q[0][0])


def process_cpu_seconds(proc):
    """Windows keeps exit accounting on the process handle until it is closed."""
    if os.name != "nt":
        return None
    try:
        creation, end, kernel, user = (ctypes.c_uint64() for _ in range(4))
        ok = ctypes.windll.kernel32.GetProcessTimes(
            ctypes.c_void_p(int(proc._handle)), *(ctypes.byref(v) for v in (creation, end, kernel, user)))
        return (kernel.value + user.value) / 1e7 if ok else None
    except (AttributeError, OSError, TypeError, ValueError):
        return None
