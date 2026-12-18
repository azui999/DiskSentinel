"""运行日志：保留任务状态与异常堆栈，限制日志占用空间。"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from threading import Lock

from .paths import data_dir


_lock = Lock()


def get_logger() -> logging.Logger:
    """按需初始化，工作线程共用一个滚动日志，避免逐文件记录撑大目录。"""
    logger = logging.getLogger("disksentinel")
    with _lock:
        if not logger.handlers:
            try:
                folder = data_dir() / "logs"
                folder.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(
                    folder / "runtime.log", maxBytes=5 * 1024 * 1024,
                    backupCount=3, encoding="utf-8",
                )
                handler.setFormatter(logging.Formatter(
                    "%(asctime)s %(levelname)s [%(threadName)s] %(message)s"
                ))
                logger.addHandler(handler)
            except OSError:
                # 日志目录不可写时仍允许检查任务运行。
                logger.addHandler(logging.NullHandler())
            logger.setLevel(logging.INFO)
            logger.propagate = False
    return logger
