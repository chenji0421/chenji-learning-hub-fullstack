"""DeepSeek AI 学习助手接口（v1.7.0）。

仅管理员可用。API Key 只在服务端；前端通过本模块代理调用，不直接接触密钥。

接口：
- GET    /api/admin/ai/status                      是否配置 / 用量 / 限额
- GET    /api/admin/ai/conversations               会话列表
- POST   /api/admin/ai/conversations               新建会话
- PUT    /api/admin/ai/conversations/{id}          重命名
- DELETE /api/admin/ai/conversations/{id}          删除会话
- GET    /api/admin/ai/conversations/{id}/messages 消息列表
- POST   /api/admin/ai/chat                        流式对话（SSE）
- POST   /api/admin/ai/save-note                   保存为知识笔记（用户确认后）
"""
import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import auth as auth_service
from app.config import LIBRARY_UPLOAD_DIR, settings
from app.database import SessionLocal, get_db
from app.models import (
    AiConversation,
    AiMessage,
    AiUsageLog,
    KnowledgeNote,
    LibraryFile,
    User,
    utcnow,
)
from app.schemas import (
    AiChatRequest,
    AiConversationCreate,
    AiConversationRead,
    AiConversationUpdate,
    AiMessageRead,
    AiSaveNoteRequest,
    AiStatusRead,
    KnowledgeNoteRead,
)
from app.services import ai_client

router = APIRouter(prefix="/api/admin/ai", tags=["ai"])

# 内存版频率限制与并发控制（单进程部署够用；多进程需换共享存储）
_request_times: dict[int, list[float]] = {}
_semaphore = asyncio.Semaphore(max(1, settings.ai_max_concurrency))
HISTORY_LIMIT = 20


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


def _today_start_utc() -> datetime:
    now = datetime.now(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.replace(tzinfo=None)


def _usage_today(db: Session, user_id: int) -> tuple[int, float]:
    tokens, cost = (
        db.query(
            func.coalesce(func.sum(AiUsageLog.total_tokens), 0),
            func.coalesce(func.sum(AiUsageLog.estimated_cost), 0.0),
        )
        .filter(AiUsageLog.user_id == user_id, AiUsageLog.created_at >= _today_start_utc())
        .one()
    )
    return int(tokens or 0), float(cost or 0.0)


# 正在生成的请求预留的 (token, 费用)，防止并发请求同时通过预算检查后叠加超额
_inflight: dict[int, tuple[int, float]] = {}


def _inflight_totals(user_id: int) -> tuple[int, float]:
    return _inflight.get(user_id, (0, 0))


def _reserve_budget(user_id: int, prompt_tokens: int, max_output: int) -> None:
    tokens, cost = _inflight_totals(user_id)
    reserve_cost = ai_client.estimate_cost_usd(prompt_tokens, max_output)
    _inflight[user_id] = (tokens + prompt_tokens + max_output, cost + reserve_cost)


def _release_budget(user_id: int, prompt_tokens: int, max_output: int) -> None:
    tokens, cost = _inflight_totals(user_id)
    reserve_cost = ai_client.estimate_cost_usd(prompt_tokens, max_output)
    remaining = (max(0, tokens - prompt_tokens - max_output), max(0.0, cost - reserve_cost))
    if remaining == (0, 0.0):
        _inflight.pop(user_id, None)
    else:
        _inflight[user_id] = remaining


def _check_rate(user_id: int) -> None:
    now = time.monotonic()
    recent = [t for t in _request_times.get(user_id, []) if now - t < 60]
    if len(recent) >= settings.ai_max_requests_per_min:
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")
    recent.append(now)
    _request_times[user_id] = recent


def _get_conversation(db: Session, conv_id: int, user: User) -> AiConversation:
    conv = db.get(AiConversation, conv_id)
    if conv is None or conv.user_id != user.id:
        raise HTTPException(status_code=404, detail="会话不存在")
    return conv


# ==================== 状态 / 会话 ====================
@router.get("/status", response_model=AiStatusRead)
def ai_status(
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    used_tokens, used_cost = _usage_today(db, admin.id)
    price = ai_client.pricing_for(settings.deepseek_model)
    return {
        "enabled": settings.ai_enabled,
        "configured": ai_client.is_configured(),
        "model": settings.deepseek_model,
        "known_model": ai_client.is_known_model(settings.deepseek_model),
        "default_thinking": settings.ai_default_thinking,
        "daily_token_limit": settings.ai_daily_token_limit,
        "daily_budget_usd": settings.ai_daily_budget_usd,
        "max_input_tokens": settings.ai_max_input_tokens,
        "max_output_tokens": settings.ai_max_output_tokens,
        "price_cache_hit_per_m": price["cache_hit"],
        "price_cache_miss_per_m": price["cache_miss"],
        "price_output_per_m": price["output"],
        "used_today_tokens": used_tokens,
        "used_today_cost": round(used_cost, 6),
        "used_today_cost_estimated": True,
    }


@router.get("/conversations", response_model=list[AiConversationRead])
def list_conversations(
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    return (
        db.query(AiConversation)
        .filter(AiConversation.user_id == admin.id)
        .order_by(AiConversation.updated_at.desc())
        .all()
    )


@router.post("/conversations", response_model=AiConversationRead, status_code=201)
def create_conversation(
    payload: AiConversationCreate,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    conv = AiConversation(user_id=admin.id, title=(payload.title or "新对话")[:200])
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return conv


@router.put("/conversations/{conv_id}", response_model=AiConversationRead)
def rename_conversation(
    conv_id: int,
    payload: AiConversationUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    conv = _get_conversation(db, conv_id, admin)
    conv.title = (payload.title or "新对话")[:200]
    db.commit()
    db.refresh(conv)
    return conv


@router.delete("/conversations/{conv_id}", status_code=204)
def delete_conversation(
    conv_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    conv = _get_conversation(db, conv_id, admin)
    db.query(AiMessage).filter(AiMessage.conversation_id == conv.id).delete()
    db.delete(conv)
    db.commit()


@router.get("/conversations/{conv_id}/messages", response_model=list[AiMessageRead])
def list_messages(
    conv_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    conv = _get_conversation(db, conv_id, admin)
    return (
        db.query(AiMessage)
        .filter(AiMessage.conversation_id == conv.id)
        .order_by(AiMessage.id.asc())
        .all()
    )


# ==================== 流式对话 ====================
@router.post("/chat")
async def chat(
    payload: AiChatRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    if not ai_client.is_configured():
        raise HTTPException(status_code=503, detail="AI 未配置，请先设置 DEEPSEEK_API_KEY 并开启 AI_ENABLED")

    message = (payload.message or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="消息不能为空")

    used_tokens, used_cost = _usage_today(db, admin.id)
    inflight_tokens, inflight_cost = _inflight_totals(admin.id)
    if (
        settings.ai_daily_token_limit
        and used_tokens + inflight_tokens >= settings.ai_daily_token_limit
    ):
        raise HTTPException(status_code=429, detail="已达到今日 AI 用量上限")
    if (
        settings.ai_daily_budget_usd
        and used_cost + inflight_cost >= settings.ai_daily_budget_usd
    ):
        raise HTTPException(status_code=429, detail="已达到今日 AI 预算上限")
    _check_rate(admin.id)

    # 用户主动选择的资料文件（只有这些会发送给外部 AI）
    context_parts: list[tuple[str, str]] = []
    for fid in payload.file_ids:
        lib = db.get(LibraryFile, fid)
        if lib is None or lib.is_deleted or lib.kind != "file":
            raise HTTPException(status_code=404, detail=f"资料文件不存在：{fid}")
        path = Path(lib.storage_path).resolve()
        # 只读取资料库目录内的文件，防止被污染的路径读取服务器任意内容
        try:
            path.relative_to(LIBRARY_UPLOAD_DIR.resolve())
        except ValueError:
            raise HTTPException(status_code=404, detail=f"资料文件缺失：{lib.original_name}")
        if not path.is_file():
            raise HTTPException(status_code=404, detail=f"资料文件缺失：{lib.original_name}")
        try:
            text = ai_client.extract_text(path, lib.ext)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"{lib.original_name}：{exc}")
        context_parts.append((lib.original_name, text[: ai_client.MAX_FILE_CHARS]))
    context = ai_client.build_context(context_parts)
    context = ai_client.truncate_text(context, settings.ai_max_input_tokens)

    # 会话：没有就新建；标题取首条消息
    if payload.conversation_id is not None:
        conv = _get_conversation(db, payload.conversation_id, admin)
    else:
        conv = AiConversation(user_id=admin.id, title=message[:40] or "新对话")
        db.add(conv)
        db.commit()
        db.refresh(conv)

    history_rows = (
        db.query(AiMessage)
        .filter(AiMessage.conversation_id == conv.id)
        .order_by(AiMessage.id.desc())
        .limit(HISTORY_LIMIT)
        .all()
    )
    history = [{"role": m.role, "content": m.content} for m in reversed(history_rows)]

    user_msg = AiMessage(conversation_id=conv.id, role="user", content=message)
    db.add(user_msg)
    conv.updated_at = utcnow()
    db.commit()

    messages = ai_client.build_messages(history, message, context, payload.mode)
    conv_id = conv.id
    user_id = admin.id
    max_output = settings.ai_max_output_tokens
    timeout = settings.ai_timeout_seconds
    thinking = payload.thinking
    # 输入 token 估算：用于预算预留与「上游未返回 usage」时的兜底记录
    prompt_estimate = ai_client.estimate_tokens(
        "".join(str(m.get("content") or "") for m in messages)
    )
    started_at = datetime.now(timezone.utc)

    # 预算预检：把本次请求的预留也算进去，避免并发请求叠加绕过每日预算
    if (
        settings.ai_daily_token_limit
        and used_tokens + inflight_tokens + prompt_estimate + max_output
        > settings.ai_daily_token_limit
    ):
        raise HTTPException(status_code=429, detail="本次请求会超出今日 AI 用量上限")
    if (
        settings.ai_daily_budget_usd
        and used_cost + inflight_cost
        + ai_client.estimate_cost_usd(prompt_estimate, max_output)
        > settings.ai_daily_budget_usd
    ):
        raise HTTPException(status_code=429, detail="本次请求会超出今日 AI 预算上限")
    _reserve_budget(admin.id, prompt_estimate, max_output)

    async def persist(text: str, usage: dict | None) -> int | None:
        """保存助手消息与用量（流式中断也保存已生成的部分）。

        上游未返回 usage 时（如客户端停止/连接中断），用本地字符估算并标记
        usage_estimated，避免把未知用量简单记为零。
        """
        if not text and not usage:
            return None
        session = SessionLocal()
        try:
            msg = None
            if text:
                msg = AiMessage(conversation_id=conv_id, role="assistant", content=text)
                session.add(msg)
            prompt_tokens = int((usage or {}).get("prompt_tokens") or 0)
            completion_tokens = int((usage or {}).get("completion_tokens") or 0)
            usage_estimated = False
            if not prompt_tokens:
                prompt_tokens = prompt_estimate
                usage_estimated = usage is None
            if not completion_tokens and text:
                completion_tokens = ai_client.estimate_tokens(text)
                usage_estimated = True
            cached = int(
                (usage or {}).get("prompt_cache_hit_tokens")
                or (usage or {}).get("cached_tokens")
                or 0
            )
            total = int((usage or {}).get("total_tokens") or (prompt_tokens + completion_tokens))
            session.add(
                AiUsageLog(
                    user_id=user_id,
                    conversation_id=conv_id,
                    model=settings.deepseek_model,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cached_tokens=cached,
                    total_tokens=total,
                    estimated_cost=ai_client.estimate_cost_usd(
                        prompt_tokens,
                        completion_tokens,
                        cached,
                        settings.deepseek_model,
                        started_at,
                    ),
                    usage_estimated=usage_estimated,
                    kind=payload.mode,
                )
            )
            c = session.get(AiConversation, conv_id)
            if c is not None:
                c.updated_at = utcnow()
            session.commit()
            return msg.id if msg is not None else None
        finally:
            session.close()

    async def event_stream():
        parts: list[str] = []
        usage: dict | None = None
        try:
            async with _semaphore:
                async for kind, data in ai_client.stream_chat(
                    messages, max_output, timeout, thinking
                ):
                    if kind == "delta":
                        parts.append(str(data))
                        yield _sse({"type": "delta", "text": data})
                    elif kind == "reasoning":
                        yield _sse({"type": "reasoning", "text": data})
                    elif kind == "usage" and isinstance(data, dict):
                        usage = data
        except ai_client.AiError as exc:
            # 已生成的部分也保存，避免用户白等
            await persist("".join(parts), usage)
            yield _sse({"type": "error", "message": str(exc)})
            return
        except asyncio.CancelledError:
            # 客户端停止/断开：保存已生成部分，同时关闭上游连接（stream_chat 的
            # async with 在生成器被关闭时会释放 httpx 连接）
            await persist("".join(parts), usage)
            raise
        except GeneratorExit:
            # StreamingResponse 关闭生成器时抛出；同样记录已生成部分与估算用量
            await persist("".join(parts), usage)
            raise
        except Exception:
            await persist("".join(parts), usage)
            yield _sse({"type": "error", "message": "AI 生成失败，请稍后再试"})
            return
        finally:
            _release_budget(user_id, prompt_estimate, max_output)

        message_id = await persist("".join(parts), usage)
        yield _sse(
            {
                "type": "done",
                "conversation_id": conv_id,
                "message_id": message_id,
                "usage": {
                    "prompt_tokens": int((usage or {}).get("prompt_tokens") or 0),
                    "completion_tokens": int((usage or {}).get("completion_tokens") or 0),
                    "total_tokens": int((usage or {}).get("total_tokens") or 0),
                },
            }
        )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ==================== 保存为笔记 ====================
@router.post("/save-note", response_model=KnowledgeNoteRead, status_code=201)
def save_note(
    payload: AiSaveNoteRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(auth_service.require_admin),
):
    """把 AI 回答 / 整段对话保存为私人知识笔记（前端需用户确认后调用）。"""
    content = (payload.content or "").strip()
    if not content and payload.message_id is not None:
        msg = db.get(AiMessage, payload.message_id)
        if msg is not None:
            content = msg.content
    if not content and payload.conversation_id is not None:
        conv = _get_conversation(db, payload.conversation_id, admin)
        rows = (
            db.query(AiMessage)
            .filter(AiMessage.conversation_id == conv.id)
            .order_by(AiMessage.id.asc())
            .all()
        )
        content = "\n\n".join(
            f"{'**我**' if m.role == 'user' else '**AI**'}：{m.content}" for m in rows
        )
    if not content:
        raise HTTPException(status_code=400, detail="没有可保存的内容")

    note = KnowledgeNote(
        title=(payload.title or "AI 整理笔记")[:200],
        content=content,
        folder=(payload.folder or "AI 整理")[:200],
        tags=list(payload.tags or []),
        source="ai",
        is_public=False,
    )
    db.add(note)
    db.commit()
    db.refresh(note)
    return note
