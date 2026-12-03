"""v1.8.0 可选本地语义向量。

默认关闭（AI_EMBEDDING_PROVIDER=none）。只有真实安装了本地 Embedding 模型
（fastembed）并显式开启时才会写入向量；不可用时如实返回原因，**绝不生成模拟
向量或假索引**。检索层在无向量时使用全文 FTS5 + AI 查询扩展。
"""
from __future__ import annotations

import gc
import importlib.util
import os
import struct
import threading
import time

from app.config import settings
from app.services import resource_gate

_model = None
_model_lock = threading.Lock()
_status_cache: dict | None = None
_last_error: str | None = None
_last_error_at: float = 0.0
# 本进程是否成功加载过模型。glibc / onnxruntime 卸载后仍保留一部分堆，
# 热重载时继续按「冷加载 + 安全余量」要求内存会导致永远无法再次加载、
# 检索静默回退为空。热重载只需保证模型本身的预估占用即可。
_loaded_once = False
ERROR_RETRY_SECONDS = 300


def _error_active() -> bool:
    return bool(_last_error) and (time.monotonic() - _last_error_at) < ERROR_RETRY_SECONDS


def reset_error() -> None:
    """允许运维在修复网络 / 内存后立即重试加载向量模型。"""
    global _last_error, _last_error_at
    _last_error = None
    _last_error_at = 0.0


class EmbeddingUnavailable(RuntimeError):
    pass


def provider() -> str:
    return (settings.ai_embedding_provider or "none").strip().lower()


def model_version() -> str:
    """索引里记录的模型版本：provider:model。模型更换后重建即可区分。"""
    return f"{provider()}:{settings.ai_embedding_model}"


def _read_int(path: str) -> int | None:
    try:
        raw = open(path, "r", encoding="utf-8").read().strip()
    except OSError:
        return None
    if not raw or raw == "max":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _cgroup_reclaimable_mb() -> int:
    """cgroup 内可回收的页缓存 / slab（memory.stat）。

    memory.current 会把页缓存也算成「已用」，但真正需要内存时内核会回收
    它们。只按 current 计算会把可用内存严重低估（实测把 512MB 容器算成只剩
    356MB，导致向量模型永远被安全闸门拒绝）。这里扣掉 inactive_file 与
    可回收 slab，得到更接近真实可用量的估计。
    """
    total = 0
    for path in ("/sys/fs/cgroup/memory.stat", "/sys/fs/cgroup/memory/memory.stat"):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) == 2 and parts[0] in (
                        "inactive_file",
                        "slab_reclaimable",
                    ):
                        total += int(parts[1])
            return total // (1024 * 1024)
        except (OSError, ValueError):
            continue
    return 0


def _cgroup_available_mb() -> int | None:
    """容器可用内存（cgroup v2 / v1）。Docker 里 /proc/meminfo 是宿主机视角，
    只看它会忽略 512MB 的容器上限。"""
    # cgroup v2
    limit = _read_int("/sys/fs/cgroup/memory.max")
    used = _read_int("/sys/fs/cgroup/memory.current")
    if limit and used is not None and limit < (1 << 60):
        reclaimable = _cgroup_reclaimable_mb() * 1024 * 1024
        return max(0, (limit - max(0, used - reclaimable)) // (1024 * 1024))
    # cgroup v1
    limit = _read_int("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    used = _read_int("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if limit and used is not None and limit < (1 << 60):
        reclaimable = _cgroup_reclaimable_mb() * 1024 * 1024
        return max(0, (limit - max(0, used - reclaimable)) // (1024 * 1024))
    return None


def _available_memory_mb() -> int | None:
    """可用内存：宿主机 MemAvailable 与容器 cgroup 余量取较小值。"""
    host = None
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    host = int(line.split()[1]) // 1024
                    break
    except OSError:
        host = None
    cgroup = _cgroup_available_mb()
    if host is None:
        return cgroup
    if cgroup is None:
        return host
    return min(host, cgroup)


def _required_free_mb() -> int:
    """加载前要求的最低可用内存。

    * 冷加载（本进程从未成功加载过）：固定阈值与「模型预估 + 安全余量」取大者；
    * 热重载：分配器已持有上一轮模型的堆，按模型预估（不加安全余量）判断，
      否则「已卸载但仍被进程占着」的内存会被重复计算，导致永远无法再加载。
    """
    estimated = int(settings.ai_embedding_estimated_mb)
    if _loaded_once:
        return max(0, estimated)
    return max(
        int(settings.ai_embedding_min_free_mb),
        estimated + int(settings.ai_embedding_safety_mb),
    )


def _load_model():
    global _model, _last_error, _loaded_once
    if _model is not None:
        return _model
    with _model_lock:
        if _model is not None:
            return _model
        free = _available_memory_mb()
        required = _required_free_mb()
        if free is not None and free < required:
            raise EmbeddingUnavailable(
                f"可用内存 {free}MB < 安全阈值 {required}MB"
                f"（固定 {settings.ai_embedding_min_free_mb}MB / 预估 "
                f"{settings.ai_embedding_estimated_mb}MB + 余量 "
                f"{settings.ai_embedding_safety_mb}MB），"
                "为避免影响网站已拒绝加载向量模型（回退全文检索）"
            )
        if settings.hf_endpoint:
            os.environ.setdefault("HF_ENDPOINT", settings.hf_endpoint)
        try:
            from fastembed import TextEmbedding  # 可能未安装 → ImportError

            kwargs = {
                "model_name": settings.ai_embedding_model,
                "threads": max(1, settings.ai_embedding_threads),
            }
            if settings.ai_embedding_cache_dir:
                kwargs["cache_dir"] = settings.ai_embedding_cache_dir
            model = TextEmbedding(**kwargs)
            # 完整性校验：真实跑一次小探测，确认维度与固定模型一致。
            # 模型文件损坏 / 下载到不兼容版本 / 缓存被串改时，这里会立刻失败，
            # 而不是把错误维度的向量写进索引让语义检索悄悄失效。
            expected = int(settings.ai_embedding_expected_dim or 0)
            probe = next(iter(model.embed(["完整性校验"])))
            dim = len(probe)
            if expected and dim != expected:
                raise EmbeddingUnavailable(
                    f"向量维度 {dim} 与预期 {expected} 不一致"
                    f"（模型 {settings.ai_embedding_model}），已拒绝写入向量索引"
                )
            _model = model
            _loaded_once = True
            _last_error = None
            return _model
        except Exception as exc:
            # 记录真实失败原因（模型下载被网络拦截 / 内存不足 / 不兼容），
            # 状态页不再谎报「可用」，检索层继续回退全文检索；5 分钟后可重试。
            global _last_error_at
            _last_error = f"{type(exc).__name__}: {str(exc)[:300]}"
            _last_error_at = time.monotonic()
            raise EmbeddingUnavailable(f"向量模型加载失败：{_last_error}") from exc


def _unload_model() -> None:
    """立即释放模型引用并回收内存。

    服务器没有 Swap，API 与 Worker 又是两个进程；只有「用完即卸」才能保证
    任何时刻最多一个进程持有模型。调用方必须持有重资源闸门。
    """
    global _model
    with _model_lock:
        _model = None
    gc.collect()
    # glibc 的 malloc 可能把已释放的堆留在 arena 里；Linux 生产环境主动
    # malloc_trim(0) 尽量把内存还给系统（Windows 本地开发无此调用）。
    if os.name != "nt":
        try:
            import ctypes

            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass


def _module_available() -> bool:
    return importlib.util.find_spec("fastembed") is not None


def status() -> dict:
    """返回语义检索真实可用状态（供前端如实展示）。

    注意：这里**不加载模型**。只检查依赖是否安装 + 内存是否足够，避免
    一次状态查询就把上百 MB 模型加载进后端进程。
    """
    global _status_cache
    prov = provider()
    if prov == "none":
        return {
            "enabled": False,
            "available": False,
            "provider": "none",
            "model": "",
            "version": "",
            "reason": "未启用本地语义向量（当前使用全文检索 + AI 查询扩展）",
        }
    if prov != "fastembed":
        return {
            "enabled": False,
            "available": False,
            "provider": prov,
            "model": "",
            "version": "",
            "reason": f"不支持的 Embedding Provider：{prov}",
        }
    if not _module_available():
        return {
            "enabled": True,
            "available": False,
            "provider": "fastembed",
            "model": settings.ai_embedding_model,
            "version": model_version(),
            "reason": "已选择 fastembed，但镜像未安装该依赖；已回退全文检索",
        }
    free = _available_memory_mb()
    required = _required_free_mb()
    if free is not None and free < required:
        return {
            "enabled": True,
            "available": False,
            "provider": "fastembed",
            "model": settings.ai_embedding_model,
            "version": model_version(),
            "required_free_mb": required,
            "reason": (
                f"可用内存 {free}MB 低于安全阈值 {required}MB，"
                "暂不加载向量模型以保护网站"
            ),
        }
    if _error_active():
        return {
            "enabled": True,
            "available": False,
            "provider": "fastembed",
            "model": settings.ai_embedding_model,
            "version": model_version(),
            "reason": f"向量模型此前加载失败，已回退全文检索：{_last_error}",
        }
    return {
        "enabled": True,
        "available": True,
        "provider": "fastembed",
        "model": settings.ai_embedding_model,
        "version": model_version(),
        "expected_dim": int(settings.ai_embedding_expected_dim or 0),
        "cache_dir": settings.ai_embedding_cache_dir or "",
        "hf_endpoint_set": bool(settings.hf_endpoint),
        "threads": settings.ai_embedding_threads,
        "required_free_mb": required,
        "unload_after_use": settings.ai_embedding_unload_after_use,
        "reason": "",
    }


def is_available() -> bool:
    return bool(status().get("available"))


def embed_texts(texts: list[str]) -> list[list[float]]:
    global _last_error
    if not is_available():
        raise EmbeddingUnavailable(status().get("reason") or "语义向量不可用")
    try:
        # 跨进程单实例闸门：API 与 Worker 共用数据卷上的文件锁。等待超时
        # 说明另一个进程正在 OCR / 向量化，本次如实回退全文检索。
        with resource_gate.heavy_gate(
            settings.ai_embedding_lock_wait_seconds, "embedding"
        ):
            try:
                model = _load_model()
                # 小批串行：长文档可能有很多分块，一次性编码会让单批张量
                # 峰值过高（生产实测 OOM）。模型只加载一次，按条数分批。
                size = max(1, int(settings.ai_embedding_batch_size or 16))
                out: list[list[float]] = []
                for start in range(0, len(texts), size):
                    for vec in model.embed(texts[start : start + size]):
                        out.append(list(map(float, vec)))
                _last_error = None
                return out
            finally:
                if settings.ai_embedding_unload_after_use:
                    _unload_model()
    except TimeoutError as exc:
        raise EmbeddingUnavailable(
            f"向量模型正被后台整理占用，已回退全文检索：{exc}"
        ) from exc
    except EmbeddingUnavailable:
        raise
    except Exception as exc:
        global _last_error_at
        _last_error = f"{type(exc).__name__}: {str(exc)[:300]}"
        _last_error_at = time.monotonic()
        raise EmbeddingUnavailable(f"向量生成失败：{_last_error}") from exc


def to_bytes(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def from_bytes(blob: bytes) -> list[float]:
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob))


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def index_document(db, document_id: int, chunk_rows) -> str:
    """为文档分块计算并保存向量。返回状态字符串。不可用时如实返回原因。"""
    from app.kb_models import DocumentEmbedding

    if not is_available():
        return "disabled" if not status().get("enabled") else "unavailable"
    try:
        vectors = embed_texts([c.text for c in chunk_rows])
    except EmbeddingUnavailable:
        return "unavailable"
    except Exception:
        return "unavailable"
    db.query(DocumentEmbedding).filter(DocumentEmbedding.document_id == document_id).delete()
    version = model_version()
    for chunk, vec in zip(chunk_rows, vectors):
        db.add(
            DocumentEmbedding(
                document_id=document_id,
                chunk_id=chunk.id,
                model=version,
                dim=len(vec),
                vector=to_bytes(vec),
            )
        )
    db.flush()
    return "ok"


def clear_all(db) -> int:
    """清空全部向量（模型版本变更 / 重建索引前调用）。返回删除条数。"""
    from app.kb_models import DocumentEmbedding

    n = db.query(DocumentEmbedding).delete()
    db.flush()
    return int(n or 0)


def stale_document_ids(db, limit: int = 200, skip_ids: set[int] | None = None) -> list[int]:
    """已解析但缺少当前模型向量的文档 id（用于增量重建）。

    skip_ids：明确不应处理的文档（例如已撤回 AI 授权的私人资料），
    直接跳过，既不计入待补建，也不把它算作「剩余未完成」。
    """
    from app.kb_models import Document, DocumentChunk, DocumentEmbedding

    version = model_version()
    q = (
        db.query(Document.id)
        .filter(Document.parse_status.in_(["ok", "partial"]))
        .filter(Document.full_text != "")
    )
    ids = [r[0] for r in q.all()]
    skip_ids = skip_ids or set()
    out = []
    for did in ids:
        if did in skip_ids:
            continue
        chunk_n = db.query(DocumentChunk.id).filter(DocumentChunk.document_id == did).count()
        emb_n = (
            db.query(DocumentEmbedding.id)
            .filter(
                DocumentEmbedding.document_id == did,
                DocumentEmbedding.model == version,
            )
            .count()
        )
        if chunk_n and emb_n < chunk_n:
            out.append(did)
        if len(out) >= limit:
            break
    return out


def search(db, query: str, limit: int = 8, document_ids: list[int] | None = None) -> list[dict]:
    """语义检索。不可用返回空列表（调用方回退全文检索）。"""
    from app.kb_models import DocumentChunk, DocumentEmbedding

    if not is_available():
        return []
    try:
        qv = embed_texts([query])[0]
    except Exception:
        return []
    q = db.query(DocumentEmbedding).filter(
        DocumentEmbedding.model == model_version()
    )
    if document_ids:
        q = q.filter(DocumentEmbedding.document_id.in_(document_ids))
    scored = []
    for emb in q.limit(5000).all():
        scored.append((cosine(qv, from_bytes(emb.vector)), emb.chunk_id, emb.document_id))
    scored.sort(reverse=True)
    top = scored[:limit]
    if not top:
        return []
    chunk_ids = [c for _s, c, _d in top]
    rows = {r.id: r for r in db.query(DocumentChunk).filter(DocumentChunk.id.in_(chunk_ids)).all()}
    out = []
    for score, chunk_id, doc_id in top:
        row = rows.get(chunk_id)
        if row is None:
            continue
        out.append(
            {
                "chunk_id": row.id,
                "document_id": row.document_id,
                "text": row.text,
                "page_start": row.page_start,
                "page_end": row.page_end,
                "section": row.section,
                "char_start": row.char_start,
                "char_end": row.char_end,
                "score": float(score),
            }
        )
    return out
