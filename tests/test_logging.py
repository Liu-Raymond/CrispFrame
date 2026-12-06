"""logs.py 运行日志的独立单测：保留 1 天清理策略 / 幂等配置 / 落盘内容 / 降级。

运行：.venv/Scripts/python.exe -I -X utf8 tests/test_logging.py
"""
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crispframe import logs


fails = []


def check(name, cond):
    print(f"{'✓' if cond else '✗'} {name}", flush=True)
    if not cond:
        fails.append(name)


def _reset():
    """恢复模块单例状态，隔离用例间影响。"""
    logs._configured = False
    lg = logging.getLogger("crispframe")
    for h in list(lg.handlers):
        h.close()
        lg.removeHandler(h)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="cf_logs_") as td_s:
        td = Path(td_s)

        # ---- 1. 清理策略：>24h 删，<24h 与非 run-*.log 保留 ----
        old = td / "run-20260101-000000.log"
        fresh = td / "run-20990101-235959.log"
        keep_other = td / "notes.txt"
        for f in (old, fresh, keep_other):
            f.write_text("x", encoding="utf-8")
        old_m = time.time() - 25 * 3600
        fresh_m = time.time() - 23 * 3600
        os.utime(old, (old_m, old_m))
        os.utime(fresh, (fresh_m, fresh_m))
        logs._purge_old(td)
        check("超过 24h 的会话日志被清理", not old.exists())
        check("23h 内的会话日志保留", fresh.exists())
        check("非会话日志文件不清理", keep_other.exists())

        # ---- 2. setup：建文件、UTF-8 落盘、幂等 ----
        d2 = td / "logs"
        logger = logs.setup_logging(d2)
        check("setup 返回 crispframe 日志器", logger is logs.run_log())
        run_log = logs.run_log()
        run_log.info("你好 ✓ 挂机任务开始")
        handlers = list(run_log.handlers)
        check("仅一个文件 handler", len(handlers) == 1
              and isinstance(handlers[0], logging.FileHandler))
        again = logs.setup_logging(d2)
        check("重复 setup 幂等（不加 handler）",
              again is run_log and len(list(run_log.handlers)) == 1)
        run_log.info("第二行 ✓")
        for h in handlers:
            h.flush()
        files = list(d2.glob("run-*.log"))
        check("会话文件已创建（1 个）", len(files) == 1)
        text = files[0].read_text(encoding="utf-8")
        check("内容 UTF-8 落盘含两行", "你好 ✓" in text and "第二行 ✓" in text
              and "crispframe" in text and "INFO" in text)
        logs._purge_old(d2)
        check("刚写的文件不会被清理策略误删", files[0].exists())
        _reset()

        # ---- 3. 降级：日志目录路径不可创建时不抛异常、软件可继续 ----
        blocker = td / "blocker.txt"
        blocker.write_text("x", encoding="utf-8")
        logger3 = logs.setup_logging(blocker / "nested")   # 文件下建目录 → OSError
        check("降级不抛异常", logger3 is not None)
        logger3.info("降级后仍可调用")                     # 无 handler：静默
        check("降级后调用安全", True)
        _reset()

    print()
    print("全部通过" if not fails else f"失败 {len(fails)} 项: {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
