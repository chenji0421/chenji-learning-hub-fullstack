"""v1.8.0 跨进程「重资源」闸门（OCR / 向量模型）。

服务器只有 1.6 GiB 内存且没有 Swap。后台 Worker 与本 API 是两个独立进程，
如果各自加载一份 fastembed（约 +226 MB）就可能触发 OOM。这里用数据卷上的
一个 advisory 文件锁，保证同一时刻**最多一个进程**执行重资源操作：

* 向量模型：加载 → 推理 → 立即卸载 → 释放锁；
* OCR：单页识别期间持锁，避免与向量模型加载叠加内存峰值。

进程崩溃时操作系统会自动释放文件锁，不会永久卡死。锁等待超时会明确失败，
调用方据此回退全文检索 / 标记该页 OCR 失败，绝不假装成功。
"""
from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from app.config import DATA_DIR

_IS_WIN = os.name == "nt"
# fcntl 的锁是「进程级」的，同一进程内两个线程仍可能同时进入；这里再加一把
# 线程锁，保证同进程内也串行。
_thread_lock = threading.Lock()

GATE_TIMEOUT_MESSAGE = "AI 重资源闸门被占用"


def _lock_path() -> Path:
    base = Path(DATA_DIR)
    base.mkdir(parents=True, exist_ok=True)
    return base / ".ai_heavy.lock"


def _try_lock(fh) -> bool:
    try:
        if _IS_WIN:
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fh) -> None:
    try:
        if _IS_WIN:
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def _acquire_thread(timeout: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if _thread_lock.acquire(timeout=0.1):
            return True
        if time.monotonic() >= deadline:
            return False


@contextmanager
def heavy_gate(wait_seconds: float, purpose: str = ""):
    """独占重资源。超时抛出 TimeoutError（调用方必须如实降级）。"""
    timeout = max(0.0, float(wait_seconds))
    if not _acquire_thread(timeout):
        raise TimeoutError(f"{GATE_TIMEOUT_MESSAGE}（{purpose or 'heavy'}，等待超时）")

    fh = None
    try:
        fh = open(_lock_path(), "a+b")
        # Windows 的 msvcrt.locking 需要文件至少有 1 字节可锁。
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"\0")
            fh.flush()

        deadline = time.monotonic() + timeout
        while True:
            if _try_lock(fh):
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{GATE_TIMEOUT_MESSAGE}（{purpose or 'heavy'}，等待超时）")
            time.sleep(0.1)
        try:
            yield
        finally:
            _unlock(fh)
    finally:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        try:
            _thread_lock.release()
        except RuntimeError:
            pass
