"""v1.8.0 后台资料整理 Worker（独立进程）。

启动：
    cd backend
    python -m app.worker

设计：
* 任务队列持久化在 SQLite（ingest_jobs），浏览器关闭 / 进程重启都不丢任务；
* 启动时把锁已过期的 processing 任务重新排队（容器重启恢复）；
* 领取用独立连接的 BEGIN IMMEDIATE，多 Worker 也不会领到同一条；
* 失败按指数退避重试，达到上限标记 failed；
* AI 未配置 / 预算不足 / 限流 → 任务 paused（资料保留），可稍后继续。

测试 / 运维：
    python -m app.worker --once       处理一个任务后退出
    python -m app.worker --drain      处理完当前所有到期任务后退出
"""
from __future__ import annotations

import argparse
import asyncio
import os
import signal
import socket
import sys
import time

from app import kb_models  # noqa: F401  （注册 v1.8.0 表）
from app.config import settings
from app.database import (
    Base,
    SessionLocal,
    engine,
    run_migrations,
    run_v170_migrations,
    run_v180_migrations,
)
from app.services import indexing, ingest

_stop = False


def _handle_stop(signum, frame):  # pragma: no cover - 进程信号
    global _stop
    _stop = True


def bootstrap() -> None:
    Base.metadata.create_all(bind=engine)
    run_migrations()
    run_v170_migrations()
    run_v180_migrations()
    indexing.ensure_fts_schema(engine)


def run_once(worker_id: str) -> str:
    """领取并处理一个任务。返回结果状态或 'idle'。"""
    db = SessionLocal()
    try:
        ingest.requeue_stale_jobs(db)
        job = ingest.claim_next_job(db, worker_id, lock_seconds=settings.ingest_lock_seconds)
        if job is None:
            return "idle"
        job_id = job.id
    finally:
        db.close()

    try:
        status = ingest.process_job(job_id, worker_id=worker_id)
        if status == "completed":
            print(f"[worker] job {job_id} completed", flush=True)
        elif status == "paused":
            print(f"[worker] job {job_id} paused", flush=True)
        elif status == "partial":
            print(f"[worker] job {job_id} partial", flush=True)
        return status
    except Exception as exc:  # 未预期异常 → 重试计划
        db = SessionLocal()
        try:
            new_status = ingest.schedule_retry(db, job_id)
        finally:
            db.close()
        print(
            f"[worker] job {job_id} error {type(exc).__name__}: {exc} -> {new_status}",
            file=sys.stderr,
            flush=True,
        )
        return new_status


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Chenji 知识库后台 Worker")
    parser.add_argument("--once", action="store_true", help="处理一个任务后退出")
    parser.add_argument("--drain", action="store_true", help="处理完当前到期任务后退出")
    args = parser.parse_args(argv)

    bootstrap()
    host = socket.gethostname()
    worker_id = f"{host}:{os.getpid()}"
    # 启动恢复：单 Worker 部署下所有遗留 processing 任务立即回队（Docker 重建
    # 容器后 hostname 会变，因此不能只依赖同主机名）；多 Worker 模式才退回
    # 「同主机名 + 锁过期」判定，避免抢走其它 Worker 正在跑的任务。
    db = SessionLocal()
    try:
        recovered = ingest.requeue_stale_jobs(
            db,
            same_host=host,
            all_processing=settings.ingest_single_worker_mode,
        )
    finally:
        db.close()
    print(
        f"[worker] started id={worker_id} model={settings.deepseek_model} "
        f"recovered={recovered}",
        flush=True,
    )

    signal.signal(signal.SIGINT, _handle_stop)
    try:
        signal.signal(signal.SIGTERM, _handle_stop)
    except (AttributeError, ValueError):  # Windows 部分环境
        pass

    while not _stop:
        status = run_once(worker_id)
        if status == "idle":
            if args.once or args.drain:
                break
            time.sleep(max(1, settings.ingest_worker_poll_seconds))
        else:
            if args.once:
                break
            # drain 模式继续处理直到 idle
    print("[worker] stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
