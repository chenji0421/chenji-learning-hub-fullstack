"""v1.8.0 知识 Agent 接口。

仅管理员可用（资料库/知识库都是私人空间）。
"""
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auth as auth_service
from app.config import settings
from app.database import get_db
from app.models import LibraryFile, User, utcnow
from app.schemas import AgentAskRequest, CategoryUpdate, EnqueueAllRequest, IngestSettingsUpdate
from app.services import agent, budget, embeddings, indexing, ingest, llm
from app.kb_models import (
    AgentRun,
    AgentToolCall,
    Document,
    DocumentChunk,
    DocumentRelation,
    IngestJob,
    KnowledgeCategory,
    KnowledgePoint,
)

router = APIRouter(prefix="/api/admin/agent", tags=["agent"])

# 每分钟频率限制仍是单进程内存计数（用于防误触，不承担预算职责）。
# 预算与并发由 services.budget 的 SQLite 预留表跨进程共享。
_request_times: dict[int, list[float]] = {}


def _check_rate(user_id: int) -> None:
    now = time.monotonic()
    recent = [t for t in _request_times.get(user_id, []) if now - t < 60]
    if len(recent) >= settings.ai_max_requests_per_min:
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")
    recent.append(now)
    _request_times[user_id] = recent


def _job_dict(db: Session, job: IngestJob) -> dict:
    file = db.get(LibraryFile, job.library_file_id) if job.library_file_id else None
    return {
        "id": job.id,
        "library_file_id": job.library_file_id,
        "file_name": file.original_name if file else "",
        "status": job.status,
        "stage": job.stage,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "error": job.error or "",
        "tokens_used": job.tokens_used,
        "triggered_by": job.triggered_by,
        "result_document_id": job.result_document_id,
        "next_run_at": job.next_run_at.isoformat() if job.next_run_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }


# ==================== 状态 ====================
@router.get("/status")
def agent_status(
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    counts = dict(
        db.query(IngestJob.status, func.count(IngestJob.id))
        .group_by(IngestJob.status)
        .all()
    )
    usage = budget.snapshot(db)
    return {
        "ai_enabled": settings.ai_enabled,
        "ai_configured": llm.is_configured(),
        "model": settings.deepseek_model,
        "default_thinking": settings.ai_default_thinking,
        "auto_ingest_enabled": ingest.auto_ingest_enabled(db),
        "auto_consent_at": ingest.get_setting(db, ingest.AUTO_CONSENT_KEY),
        "semantic": embeddings.status(),
        "fts_ready": indexing.fts_ready(),
        "index_version": indexing.INDEX_VERSION,
        "stale_index_documents": db.query(Document)
        .filter(
            Document.indexed_at != None,  # noqa: E711
            Document.index_version != indexing.INDEX_VERSION,
        )
        .count(),
        "job_counts": counts,
        "document_count": db.query(Document).count(),
        "chunk_count": db.query(DocumentChunk).count(),
        "category_count": db.query(KnowledgeCategory).count(),
        "knowledge_point_count": db.query(KnowledgePoint).count(),
        "relation_count": db.query(DocumentRelation).count(),
        "limits": {
            "daily_token_limit": settings.ai_daily_token_limit,
            "daily_budget_usd": settings.ai_daily_budget_usd,
            "max_tool_calls": settings.agent_max_tool_calls,
            "agent_timeout_seconds": settings.agent_timeout_seconds,
            "ingest_doc_token_budget": settings.ingest_doc_token_budget,
            "ingest_max_attempts": settings.ingest_max_attempts,
            "ocr_enabled": settings.ingest_ocr_enabled,
        },
        "usage_today": {
            "tokens": usage["used_tokens"],
            "cost": usage["used_cost"],
            "reserved_tokens": usage["reserved_tokens"],
            "reserved_cost": usage["reserved_cost"],
            "active_reservations": usage["active_reservations"],
            "estimated": True,
        },
        "budget": usage,
    }


@router.get("/usage")
def agent_usage(
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    since = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).replace(tzinfo=None)
    from app.models import AiUsageLog

    rows = (
        db.query(
            AiUsageLog.kind,
            func.count(AiUsageLog.id),
            func.coalesce(func.sum(AiUsageLog.total_tokens), 0),
            func.coalesce(func.sum(AiUsageLog.estimated_cost), 0.0),
        )
        .filter(AiUsageLog.created_at >= since)
        .group_by(AiUsageLog.kind)
        .all()
    )
    return {
        "since": since.isoformat(),
        "estimated": True,
        "by_kind": [
            {
                "kind": r[0],
                "requests": int(r[1]),
                "tokens": int(r[2]),
                "cost": round(float(r[3]), 6),
            }
            for r in rows
        ],
        "limits": {
            "daily_token_limit": settings.ai_daily_token_limit,
            "daily_budget_usd": settings.ai_daily_budget_usd,
        },
    }


# ==================== 全库问答 ====================
@router.post("/ask")
async def agent_ask(
    payload: AgentAskRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    if not llm.is_configured():
        raise HTTPException(
            status_code=503,
            detail="AI 未配置，请先在服务器配置 DEEPSEEK_API_KEY 并开启 AI_ENABLED",
        )
    question = (payload.question or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="问题不能为空")

    # 快速失败：今日已用 + 当前有效预留已触顶就不再创建会话 / 运行记录。
    # 真正的「调用前原子预留」在 agent._call_llm 里逐次执行，跨进程共享。
    snap = budget.snapshot(db)
    if (
        settings.ai_daily_token_limit
        and snap["used_tokens"] + snap["reserved_tokens"] >= settings.ai_daily_token_limit
    ):
        raise HTTPException(status_code=429, detail="今日 AI token 预算已达上限")
    if (
        settings.ai_daily_budget_usd
        and snap["used_cost"] + snap["reserved_cost"] >= settings.ai_daily_budget_usd
    ):
        raise HTTPException(status_code=429, detail="今日 AI 预算已达上限")
    _check_rate(admin.id)

    thinking = settings.ai_default_thinking if payload.thinking is None else bool(payload.thinking)

    async def _disconnected() -> bool:
        return await request.is_disconnected()

    try:
        result = await agent.run_agent(
            db,
            admin,
            question,
            conversation_id=payload.conversation_id,
            thinking=thinking,
            should_abort=_disconnected,
        )
    except llm.LLMAuthError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    except llm.LLMBudgetError as exc:
        raise HTTPException(status_code=402, detail=str(exc))
    except llm.LLMRateLimited as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    except llm.LLMUpstreamError as exc:
        raise HTTPException(status_code=504, detail=str(exc))
    except llm.LLMNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return result


@router.get("/runs")
def list_runs(
    limit: int = 20,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    limit = max(1, min(100, int(limit or 20)))
    rows = (
        db.query(AgentRun)
        .filter(AgentRun.user_id == admin.id)
        .order_by(AgentRun.id.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "id": r.id,
            "conversation_id": r.conversation_id,
            "question": r.question[:200],
            "answer": r.answer,
            "citations": agent.filter_allowed_citations(db, r.citations or []),
            "status": r.status,
            "tool_calls": r.tool_calls,
            "total_tokens": r.total_tokens,
            "estimated_cost": r.estimated_cost,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@router.get("/runs/{run_id}/tools")
def run_tools(
    run_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    run = db.get(AgentRun, run_id)
    if run is None or run.user_id != admin.id:
        raise HTTPException(status_code=404, detail="执行记录不存在")
    rows = (
        db.query(AgentToolCall)
        .filter(AgentToolCall.run_id == run_id)
        .order_by(AgentToolCall.step.asc(), AgentToolCall.id.asc())
        .all()
    )
    return [
        {
            "step": r.step,
            "tool": r.tool_name,
            "ok": r.ok,
            "duration_ms": r.duration_ms,
            "arguments": r.arguments or {},
            "result_summary": r.result_summary,
        }
        for r in rows
    ]


@router.post("/reindex")
def reindex_embeddings(
    document_id: int | None = None,
    limit: int = 200,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    """重建语义向量索引（增量：只补缺少当前模型向量的文档）。

    模型版本变化后，旧向量不会参与检索；调用本接口即可按新模型补建。
    """
    # 允许在修复网络 / 内存后立即重试，而不是一直沿用上一次失败状态
    embeddings.reset_error()
    if not embeddings.is_available():
        raise HTTPException(
            status_code=400,
            detail=embeddings.status().get("reason") or "语义向量当前不可用",
        )
    if document_id is not None:
        ids = [int(document_id)]
    else:
        ids = embeddings.stale_document_ids(db, limit=max(1, min(1000, int(limit or 200))))
    reindexed = 0
    skipped = 0
    for did in ids:
        doc = db.get(Document, did)
        if doc is None or not doc.full_text:
            skipped += 1
            continue
        chunks = (
            db.query(DocumentChunk)
            .filter(DocumentChunk.document_id == did)
            .order_by(DocumentChunk.ord.asc())
            .all()
        )
        if not chunks:
            skipped += 1
            continue
        status = embeddings.index_document(db, did, chunks)
        doc.embedding_status = status
        if status == "ok":
            reindexed += 1
        else:
            skipped += 1
        db.commit()
    return {
        "reindexed": reindexed,
        "skipped": skipped,
        "model": embeddings.status().get("version", ""),
        "remaining_stale": len(embeddings.stale_document_ids(db, limit=1)),
    }


# ==================== 队列 / 整理 ====================
@router.get("/jobs")
def list_jobs(
    status: str | None = None,
    limit: int = 50,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    limit = max(1, min(200, int(limit or 50)))
    q = db.query(IngestJob)
    if status:
        q = q.filter(IngestJob.status == status)
    rows = q.order_by(IngestJob.id.desc()).limit(limit).all()
    return [_job_dict(db, j) for j in rows]


@router.post("/ingest/{file_id}")
def ingest_file(
    file_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    file = db.get(LibraryFile, file_id)
    if file is None or file.is_deleted:
        raise HTTPException(status_code=404, detail="资料不存在")
    if file.ai_excluded:
        raise HTTPException(status_code=400, detail="该资料已禁止 AI 处理")
    job = ingest.enqueue_library_file(db, file_id, triggered_by="manual")
    db.commit()
    if job is None:
        raise HTTPException(status_code=400, detail="无法创建任务")
    return _job_dict(db, job)


@router.post("/ingest/{file_id}/reprocess")
def reprocess_file(
    file_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    file = db.get(LibraryFile, file_id)
    if file is None or file.is_deleted:
        raise HTTPException(status_code=404, detail="资料不存在")
    if file.ai_excluded:
        raise HTTPException(status_code=400, detail="该资料已禁止 AI 处理")
    job = ingest.reset_file_for_reprocess(db, file_id)
    db.commit()
    if job is None:
        raise HTTPException(status_code=400, detail="无法创建任务")
    return _job_dict(db, job)


@router.get("/ingest-all/preview")
def ingest_all_preview(
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    """整理现有资料的预计范围（只统计，不发送任何资料）。"""
    return ingest.estimate_batch(db)


@router.post("/ingest-all")
def ingest_all(
    payload: EnqueueAllRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="请先确认处理范围后再提交")
    result = ingest.enqueue_all(db, include_legacy_notes=payload.include_legacy_notes)
    return result


@router.post("/jobs/{job_id}/retry")
def retry_job(
    job_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    job = db.get(IngestJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if job.status in ("queued", "processing"):
        raise HTTPException(status_code=400, detail="任务已在队列中")
    job.status = "queued"
    job.next_run_at = utcnow()
    job.locked_until = None
    job.worker_id = ""
    job.error = ""
    db.commit()
    return _job_dict(db, job)


@router.post("/jobs/{job_id}/pause")
def pause_job(
    job_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    job = db.get(IngestJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if job.status == "completed":
        raise HTTPException(status_code=400, detail="任务已完成")
    job.status = "paused"
    db.commit()
    return _job_dict(db, job)


@router.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    job = db.get(IngestJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    job.status = "cancelled"
    job.finished_at = utcnow()
    db.commit()
    return _job_dict(db, job)


# ==================== 文档 / 分类 ====================
@router.get("/documents")
def list_documents(
    q: str | None = None,
    limit: int = 50,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    limit = max(1, min(200, int(limit or 50)))
    query = db.query(Document)
    if q and q.strip():
        like = f"%{q.strip()}%"
        query = query.filter(
            (Document.title.like(like)) | (Document.original_name.like(like))
        )
    rows = query.order_by(Document.updated_at.desc()).limit(limit).all()
    return [
        {
            "id": d.id,
            "title": d.title,
            "original_name": d.original_name,
            "ext": d.ext,
            "parse_status": d.parse_status,
            "parse_note": d.parse_note,
            "page_count": d.page_count,
            "char_count": d.char_count,
            "category_id": d.category_id,
            "library_file_id": d.library_file_id,
            "ai_note_id": d.ai_note_id,
            "embedding_status": d.embedding_status,
            "index_version": d.index_version,
            "indexed_at": d.indexed_at.isoformat() if d.indexed_at else None,
        }
        for d in rows
    ]


@router.get("/documents/{document_id}/chunks")
def document_chunks(
    document_id: int,
    start: int = 0,
    limit: int = 10,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    doc = db.get(Document, document_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    limit = max(1, min(50, int(limit or 10)))
    rows = (
        db.query(DocumentChunk)
        .filter(DocumentChunk.document_id == document_id)
        .order_by(DocumentChunk.ord.asc())
        .offset(max(0, int(start or 0)))
        .limit(limit)
        .all()
    )
    total = (
        db.query(func.count(DocumentChunk.id))
        .filter(DocumentChunk.document_id == document_id)
        .scalar()
    )
    return {
        "document_id": doc.id,
        "title": doc.title or doc.original_name,
        "parse_status": doc.parse_status,
        "total": int(total or 0),
        "chunks": [
            {
                "chunk_id": c.id,
                "ord": c.ord,
                "page": c.page_start,
                "section": c.section,
                "text": c.text,
            }
            for c in rows
        ],
    }


@router.get("/categories")
def list_categories(
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    cats = db.query(KnowledgeCategory).order_by(KnowledgeCategory.id.asc()).all()
    return [
        {
            "id": c.id,
            "name": c.name,
            "parent_id": c.parent_id,
            "path": ingest.category_path_of(db, c.id),
            "locked": c.locked,
            "created_by": c.created_by,
            "document_count": db.query(Document)
            .filter(Document.category_id == c.id)
            .count(),
        }
        for c in cats
    ]


@router.put("/categories/{category_id}")
def update_category(
    category_id: int,
    payload: CategoryUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    cat = db.get(KnowledgeCategory, category_id)
    if cat is None:
        raise HTTPException(status_code=404, detail="分类不存在")
    if payload.name is not None:
        cat.name = payload.name.strip()[:120] or cat.name
    if payload.locked is not None:
        cat.locked = payload.locked
        if payload.locked:
            cat.created_by = "manual"
    if payload.description is not None:
        cat.description = payload.description[:500]
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="同一上级下已存在同名分类")
    return {
        "id": cat.id,
        "name": cat.name,
        "path": ingest.category_path_of(db, cat.id),
        "locked": cat.locked,
    }


@router.delete("/categories/{category_id}", status_code=204)
def delete_category(
    category_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    cat = db.get(KnowledgeCategory, category_id)
    if cat is None:
        raise HTTPException(status_code=404, detail="分类不存在")
    if db.query(KnowledgeCategory).filter(KnowledgeCategory.parent_id == category_id).count():
        raise HTTPException(status_code=400, detail="该分类下还有子分类，不能删除")
    db.query(Document).filter(Document.category_id == category_id).update(
        {Document.category_id: None}
    )
    db.delete(cat)
    db.commit()


# ==================== 设置 ====================
@router.get("/settings")
def get_settings(
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    return {
        "auto_ingest_enabled": ingest.auto_ingest_enabled(db),
        "auto_consent_at": ingest.get_setting(db, ingest.AUTO_CONSENT_KEY),
        "notice": (
            "开启后，符合授权范围的资料文字会自动发送到 DeepSeek API 进行整理。"
            "私人敏感文件可在文件或文件夹上单独禁止 AI 处理。"
        ),
    }


@router.put("/settings")
def update_settings(
    payload: IngestSettingsUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    ingest.set_auto_ingest(db, payload.auto_ingest_enabled)
    db.commit()
    return {
        "auto_ingest_enabled": ingest.auto_ingest_enabled(db),
        "auto_consent_at": ingest.get_setting(db, ingest.AUTO_CONSENT_KEY),
    }
