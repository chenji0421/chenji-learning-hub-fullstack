# -*- coding: utf-8 -*-
"""Docker 环境联调：后端 + 独立 Worker + 持久化数据卷。

验证（不消耗真实 DeepSeek 额度，使用本地 stub LLM）：
1. 后端与 Worker 容器正常启动；
2. 上传后自动入队，Worker 在独立进程完成解析 / 分类 / 摘要；
3. 删除并重建 Worker 容器（hostname 变化）后，遗留 processing 任务能恢复；
4. 删除所有容器后，用同一数据卷重建后端，资料 / 文档 / 分类 / 笔记仍存在。

在 GitHub Actions（有 docker）运行；本机无 docker 时跳过。
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
IMAGE = "chenji-v180-test"
NET = "chenji-v180-net"
VOL = "chenji-v180-vol"
NAMES = ["chenji-v180-stub", "chenji-v180-be", "chenji-v180-wk"]

ENV = {
    "DATABASE_URL": "sqlite:////data/t.db",
    "DATA_DIR": "/data",
    "AUTH_SECRET": "docker-test-secret-not-production-0123456789",
    "FRONTEND_URL": "http://127.0.0.1:4173",
    "AI_ENABLED": "true",
    "DEEPSEEK_API_KEY": "stub-key-not-real",
    "DEEPSEEK_BASE_URL": "http://chenji-v180-stub:8001",
    "DEEPSEEK_MODEL": "deepseek-flash",
    "AI_EMBEDDING_PROVIDER": "none",
    "INGEST_SINGLE_WORKER_MODE": "true",
    "INGEST_OCR_ENABLED": "false",
    "INGEST_WORKER_POLL_SECONDS": "1",
}


def sh(args, check=True, timeout=1800, capture=True):
    print("$", " ".join(args), flush=True)
    return subprocess.run(args, check=check, timeout=timeout,
                          capture_output=capture, text=True)


def docker(*args, **kw):
    return sh(["docker", *args], **kw)


def cleanup():
    for n in NAMES:
        docker("rm", "-f", n, check=False, capture=False)
    docker("network", "rm", NET, check=False, capture=False)
    docker("volume", "rm", "-f", VOL, check=False, capture=False)


def run_env_args():
    out = []
    for k, v in ENV.items():
        out += ["-e", f"{k}={v}"]
    return out


_SEED_TEMPLATE = r'''
import json
import uuid
from datetime import timedelta

from app.database import SessionLocal
from app.models import KnowledgeNote, LibraryFile, utcnow
from app.kb_models import IngestJob, Document
from app.services import ingest
from app.config import LIBRARY_UPLOAD_DIR

MODE = __MODE__
db = SessionLocal()
if MODE in ("new", "stale"):
    LIBRARY_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    name = "docker_" + uuid.uuid4().hex[:8] + ".md"
    path = LIBRARY_UPLOAD_DIR / (uuid.uuid4().hex + "_" + name)
    # 内容必须唯一：否则 SHA256 去重会让第二份资料不生成新文档（那是正确行为）。
    path.write_text(
        f"Docker Worker 联调资料（{MODE} {uuid.uuid4().hex}）：持久化队列与重启恢复验证。",
        encoding="utf-8",
    )
    rec = LibraryFile(original_name=name, stored_name=path.name, kind="file",
                      ext="md", mime_type="text/markdown", size=path.stat().st_size,
                      storage_path=str(path))
    db.add(rec)
    db.commit()
    db.refresh(rec)
    job = ingest.enqueue_library_file(db, rec.id, triggered_by="manual")
    db.commit()
    if MODE == "stale":
        job.status = "processing"
        job.worker_id = "old-container-host:9999"
        job.locked_until = utcnow() + timedelta(hours=1)
        db.commit()
    print("SEEDED", rec.id, job.id)
else:
    docs = db.query(Document).count()
    notes = db.query(KnowledgeNote).filter(KnowledgeNote.source == "ai_ingest").count()
    done = db.query(IngestJob).filter(IngestJob.status == "completed").count()
    print("COUNTS", json.dumps({"docs": docs, "notes": notes, "completed": done}))
db.close()
'''


def seed_script(mode: str) -> str:
    """在 backend 容器内运行：创建新资料并入队；mode=stale 时制造遗留 processing。"""
    return _SEED_TEMPLATE.replace("__MODE__", repr(mode))


def exec_py(container: str, code: str) -> str:
    p = subprocess.run(
        ["docker", "exec", "-i", container, "python", "-"],
        input=code, text=True, capture_output=True, timeout=300,
    )
    if p.returncode != 0:
        raise RuntimeError(f"exec failed: {p.stdout}\n{p.stderr}")
    return p.stdout.strip()


def main() -> int:
    if sh(["docker", "version"], check=False).returncode != 0:
        print("SKIP: docker 不可用")
        return 0
    cleanup()
    try:
        # GitHub 海外 runner 访问阿里云镜像可能极慢；CI 明确改用 PyPI。
        docker(
            "build", "-t", IMAGE, "-f", "deploy/backend.Dockerfile",
            "--build-arg", "PIP_INDEX_URL=https://pypi.org/simple",
            "--build-arg", "PIP_TRUSTED_HOST=pypi.org",
            ".",
        )
        docker("network", "create", NET)
        docker("volume", "create", VOL)

        docker("run", "-d", "--name", "chenji-v180-stub", "--network", NET,
               "-v", f"{REPO}:/repo:ro", IMAGE,
               "python", "/repo/tests/v180_live/stub_llm.py")
        docker("run", "-d", "--name", "chenji-v180-be", "--network", NET,
               "-v", f"{VOL}:/data", *run_env_args(), IMAGE,
               "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000")

        # 等后端健康
        for _ in range(60):
            p = sh(["docker", "exec", "chenji-v180-be", "python", "-c",
                    "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/api/health',timeout=2).status)"],
                   check=False)
            if "200" in p.stdout:
                break
            time.sleep(2)
        else:
            raise RuntimeError("backend 未就绪")

        docker("run", "-d", "--name", "chenji-v180-wk", "--network", NET,
               "-v", f"{VOL}:/data", *run_env_args(), IMAGE,
               "python", "-m", "app.worker")

        print(exec_py("chenji-v180-be", seed_script("new")))
        for _ in range(90):
            out = exec_py("chenji-v180-be", seed_script("counts"))
            counts = json.loads(out.split("COUNTS", 1)[1].strip())
            if counts["docs"] >= 1 and counts["notes"] >= 1:
                break
            time.sleep(2)
        else:
            raise RuntimeError(f"Worker 未完成自动整理：{counts}")
        print("after first job:", counts)

        # 制造一个「旧容器遗留 processing」任务，再重建 Worker（hostname 变化）
        print(exec_py("chenji-v180-be", seed_script("stale")))
        docker("rm", "-f", "chenji-v180-wk")
        docker("run", "-d", "--name", "chenji-v180-wk", "--network", NET,
               "-v", f"{VOL}:/data", *run_env_args(), IMAGE,
               "python", "-m", "app.worker")
        for _ in range(90):
            out = exec_py("chenji-v180-be", seed_script("counts"))
            counts2 = json.loads(out.split("COUNTS", 1)[1].strip())
            if counts2["docs"] >= 2 and counts2["completed"] >= 2:
                break
            time.sleep(2)
        else:
            raise RuntimeError(f"重建 Worker 后任务未恢复：{counts2}")
        print("after restart recovery:", counts2)

        # 删除所有容器，用同一卷重建后端，验证数据持久化
        docker("rm", "-f", "chenji-v180-be", "chenji-v180-wk")
        docker("run", "-d", "--name", "chenji-v180-be", "--network", NET,
               "-v", f"{VOL}:/data", *run_env_args(), IMAGE,
               "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000")
        for _ in range(30):
            out = exec_py("chenji-v180-be", seed_script("counts"))
            final = json.loads(out.split("COUNTS", 1)[1].strip())
            if final["docs"] >= 2:
                break
            time.sleep(2)
        print("after recreate backend:", final)
        if final["docs"] < 2 or final["notes"] < 2:
            raise RuntimeError("容器重建后数据丢失")

        print("RESULT:", json.dumps({"first": counts, "restart": counts2, "recreated": final}))
        print("DOCKER_WORKER_PROBE_PASS")
        return 0
    finally:
        cleanup()


if __name__ == "__main__":
    sys.exit(main())
