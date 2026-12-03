"""v1.8.0 可选本地语义向量。

默认关闭（AI_EMBEDDING_PROVIDER=none）。只有真实安装了本地 Embedding 模型
（fastembed）并显式开启时才会写入向量；不可用时如实返回原因，**绝不生成模拟
向量或假索引**。检索层在无向量时使用全文 FTS5 + AI 查询扩展。
"""
from __future__ import annotations

import struct
import threading

from app.config import settings

_model = None
_model_lock = threading.Lock()
_status_cache: dict | None = None


class EmbeddingUnavailable(RuntimeError):
    pass


def provider() -> str:
    return (settings.ai_embedding_provider or "none").strip().lower()


def _load_model():
    global _model
    if _model is not None:
        return _model
    with _model_lock:
        if _model is not None:
            return _model
        from fastembed import TextEmbedding  # 可能未安装 → ImportError

        _model = TextEmbedding(model_name=settings.ai_embedding_model)
        return _model


def status() -> dict:
    """返回语义检索真实可用状态（供前端如实展示）。"""
    global _status_cache
    prov = provider()
    if prov == "none":
        return {
            "enabled": False,
            "available": False,
            "provider": "none",
            "model": "",
            "reason": "未启用本地语义向量（当前使用全文检索 + AI 查询扩展）",
        }
    if prov != "fastembed":
        return {
            "enabled": False,
            "available": False,
            "provider": prov,
            "model": "",
            "reason": f"不支持的 Embedding Provider：{prov}",
        }
    if _status_cache is not None:
        return _status_cache
    try:
        _load_model()
        _status_cache = {
            "enabled": True,
            "available": True,
            "provider": "fastembed",
            "model": settings.ai_embedding_model,
            "reason": "",
        }
    except Exception as exc:
        _status_cache = {
            "enabled": True,
            "available": False,
            "provider": "fastembed",
            "model": settings.ai_embedding_model,
            "reason": f"本地 Embedding 不可用（{type(exc).__name__}），已回退全文检索",
        }
    return _status_cache


def is_available() -> bool:
    return bool(status().get("available"))


def embed_texts(texts: list[str]) -> list[list[float]]:
    if not is_available():
        raise EmbeddingUnavailable(status().get("reason") or "语义向量不可用")
    model = _load_model()
    return [list(map(float, vec)) for vec in model.embed(texts)]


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
    for chunk, vec in zip(chunk_rows, vectors):
        db.add(
            DocumentEmbedding(
                document_id=document_id,
                chunk_id=chunk.id,
                model=settings.ai_embedding_model,
                dim=len(vec),
                vector=to_bytes(vec),
            )
        )
    db.flush()
    return "ok"


def search(db, query: str, limit: int = 8, document_ids: list[int] | None = None) -> list[dict]:
    """语义检索。不可用返回空列表（调用方回退全文检索）。"""
    from app.kb_models import DocumentChunk, DocumentEmbedding

    if not is_available():
        return []
    try:
        qv = embed_texts([query])[0]
    except Exception:
        return []
    q = db.query(DocumentEmbedding)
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
