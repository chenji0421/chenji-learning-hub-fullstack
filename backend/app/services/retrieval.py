"""v1.8.0 混合检索：全文 FTS5 + 可选语义向量 + AI 查询扩展。

* 全文检索永远可用（FTS5；不可用时 LIKE 回退）；
* 本地语义向量仅在真实模型可用时参与合并，否则如实跳过；
* AI 查询扩展（同义 / 相关词）让不含原文关键词的问题也能命中，属于真实可运行的
  扩展检索，不是模拟向量。
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.config import settings
from app.kb_models import Document
from app.models import AiUsageLog, User
from app.services import access, ai_client, embeddings, indexing, llm

# 查询扩展结果缓存（单进程、进程内；避免同一问题重复调用模型）
_expansion_cache: dict[str, list[str]] = {}


def _log_expansion_usage(db: Session, usage: dict) -> None:
    """把查询扩展的 token 也计入当日用量，避免低估预算。"""
    if not usage:
        return
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    cached = int(
        usage.get("prompt_cache_hit_tokens") or usage.get("cached_tokens") or 0
    )
    total = int(usage.get("total_tokens") or (prompt + completion))
    if total <= 0:
        return
    admin = db.query(User).filter(User.is_admin == True).first()  # noqa: E712
    try:
        db.add(
            AiUsageLog(
                user_id=admin.id if admin else 0,
                model=settings.deepseek_model,
                prompt_tokens=prompt,
                completion_tokens=completion,
                cached_tokens=cached,
                total_tokens=total,
                estimated_cost=ai_client.estimate_cost_usd(prompt, completion, cached),
                usage_estimated=False,
                kind="query_expansion",
            )
        )
        db.commit()
    except Exception:
        db.rollback()


def expand_query(db: Session, question: str) -> list[str]:
    """用模型生成同义 / 相关检索词。AI 未配置或失败时返回空列表（不影响检索）。"""
    q = (question or "").strip()
    if not q or not llm.is_configured() or not getattr(settings, "agent_query_expansion", True):
        return []
    if q in _expansion_cache:
        return _expansion_cache[q]
    try:
        result = llm.complete_sync(
            [
                {
                    "role": "system",
                    "content": (
                        "你是检索助手。为问题生成 4-8 个中文同义词、近义表达或相关关键词，"
                        "用于在个人知识库中查找资料。只输出 JSON 数组，例如 "
                        '["关键词1","关键词2"]。不要解释。'
                    ),
                },
                {"role": "user", "content": q[:500]},
            ],
            max_tokens=200,
            temperature=0.2,
        )
        _log_expansion_usage(db, result.usage)
        data = llm.extract_json(result.content)
        terms = []
        if isinstance(data, list):
            terms = [str(t).strip() for t in data if str(t).strip()][:8]
        elif isinstance(data, dict):
            terms = [str(t).strip() for t in (data.get("terms") or []) if str(t).strip()][:8]
        _expansion_cache[q] = terms
        return terms
    except Exception:
        _expansion_cache[q] = []
        return []


def _merge(base: list[dict], extra: list[dict], weight: float = 0.6) -> list[dict]:
    merged: dict[int, dict] = {h["chunk_id"]: dict(h) for h in base}
    for h in extra:
        existing = merged.get(h["chunk_id"])
        if existing is None:
            item = dict(h)
            item["score"] = float(h.get("score") or 0.0) * weight
            merged[h["chunk_id"]] = item
        else:
            existing["score"] = float(existing.get("score") or 0.0) + float(h.get("score") or 0.0) * weight
    return sorted(merged.values(), key=lambda x: float(x.get("score") or 0.0), reverse=True)


def search(
    db: Session,
    query: str,
    limit: int = 8,
    document_ids: list[int] | None = None,
    expand: bool = True,
) -> list[dict]:
    """混合检索，返回带来源定位的命中分块。"""
    hits = indexing.search_chunks(db, query, limit=limit, document_ids=document_ids)

    semantic = embeddings.search(db, query, limit=limit, document_ids=document_ids)
    if semantic:
        hits = _merge(hits, semantic, weight=0.8)

    if expand:
        for term in expand_query(db, query)[:3]:
            extra = indexing.search_chunks(db, term, limit=limit, document_ids=document_ids)
            if extra:
                hits = _merge(hits, extra, weight=0.5)

    hits = _attach_documents(db, hits)
    # 授权撤回防护：已禁用 AI 的文件所在文档不得再参与检索（含向量 / 查询扩展命中）
    hits = access.filter_allowed_hits(db, hits)
    return hits[:limit]


def _attach_documents(db: Session, hits: list[dict]) -> list[dict]:
    if not hits:
        return hits
    doc_ids = {h["document_id"] for h in hits}
    docs = {
        d.id: d for d in db.query(Document).filter(Document.id.in_(doc_ids)).all()
    }
    out: list[dict] = []
    for h in hits:
        doc = docs.get(h["document_id"])
        if doc is None:
            continue
        item = dict(h)
        item["document_title"] = doc.title or doc.original_name
        item["original_name"] = doc.original_name
        item["library_file_id"] = doc.library_file_id
        out.append(item)
    return out


def search_documents(db: Session, query: str, limit: int = 6, expand: bool = True) -> list[dict]:
    """按内容检索资料，聚合到文档级。"""
    hits = search(db, query, limit=max(limit * 3, 9), expand=expand)
    seen: dict[int, dict] = {}
    for h in hits:
        did = h["document_id"]
        if did in seen:
            seen[did]["match_count"] += 1
            continue
        seen[did] = {
            "document_id": did,
            "document_title": h["document_title"],
            "original_name": h.get("original_name", ""),
            "library_file_id": h.get("library_file_id"),
            "best_page": h.get("page_start"),
            "best_section": h.get("section"),
            "chunk_id": h.get("chunk_id"),
            "snippet": (h.get("text") or "")[:300],
            "match_count": 1,
            "score": h.get("score", 0.0),
        }
    return sorted(seen.values(), key=lambda d: d["score"], reverse=True)[:limit]
