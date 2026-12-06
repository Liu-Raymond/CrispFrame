"""持久运行日志：logs/run-*.log，保留 1 天（启动时清理 >24h 的旧文件）。

背景（2026-12-06）：GUI 运行日志只存在内存文本框里，用户挂机任务被重启打断后
无从排查——本模块把 GUI/CLI 的关键事件落到磁盘。设计：
- 每次启动一个会话文件 run-YYYYMMDD-HHMMSS.log（多实例/CLI 并行互不干扰）
- 启动时清理修改时间超过 24h 的旧会话文件（"只保留 1 天"）；长驻会话文件
  持续写入不轮转，体积天然有界（任务日志为行级文本）
- 配置失败（磁盘满/目录不可写）静默降级为无文件日志，绝不影响软件运行
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path

from .layout import ROOT

RETENTION_SECS = 24 * 3600      # "只保留 1 天"

_configured = False


def run_log() -> logging.Logger:
    """取 crispframe 运行日志器（未 setup 时也可安全调用，仅无文件输出）。"""
    return logging.getLogger("crispframe")


def setup_logging(log_dir_path: Path | None = None) -> logging.Logger:
    """配置会话日志文件并清理过期日志；幂等（重复调用不加重复 handler）。"""
    global _configured
    logger = run_log()
    if _configured:
        return logger
    logger.setLevel(logging.INFO)
    base = Path(log_dir_path) if log_dir_path is not None else ROOT / "logs"
    try:
        base.mkdir(parents=True, exist_ok=True)
        _purge_old(base)
        fname = "run-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".log"
        fh = logging.FileHandler(base / fname, encoding="utf-8")
        fh.setFormatter(logging.Formatter(
            "%(asctime)s.%(msecs)03d %(levelname)-7s %(name)s: %(message)s",
            datefmt="%m-%d %H:%M:%S"))
        logger.addHandler(fh)
        _configured = True
        logger.info("日志开启（保留 1 天）：%s", base / fname)
    except OSError:
        pass                    # 落盘失败：软件照常运行（静默降级）
    return logger


def _purge_old(base: Path, retention_secs: int = RETENTION_SECS) -> None:
    cutoff = time.time() - retention_secs
    for f in base.glob("run-*.log"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass                # 被占用/只读：跳过，下次启动再试
