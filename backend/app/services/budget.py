"""v1.8.0 跨进程 AI 预算 / 并发预留。

问题：API 服务与后台 Worker 是两个独立进程，进程内的 dict 预留无法共享，
      并发或「前台问答 + 后台整理」同时跑时会一起穿过每日预算。

方案：SQLite 持久化预留表 ai_budget_reservations。
* 预留写入用 BEGIN IMMEDIATE 串行化（同一时刻只有一个写者），
  在同一个事务里读取「已用 + 当前有效预留」，再决定能否插入，跨进程原子；
* 预留带 expires_at（TTL）。Worker / API 进程崩溃后，过期预留自动失效，
  不会永久占用预算（reserve 时顺手清理过期行）；
* 每次上游调用前预留「预计输入 + 最大输出」，调用后立刻把真实 usage 写入
  ai_usage_logs，再释放预留。即使进程随后崩溃，已发生的费用也已记账。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AiUsageLog, utcnow

RESERVE_TTL_SECONDS = 600


def _today_start() -> datetime:
    now = datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).replace(tzinfo=None)


def _dt(value: datetime) -> str:
    return value.isoformat(sep=" ")


def reserve(
    db: Session,
    *,
    owner: str,
    tokens: int,
    cost: float,
    user_id: int = 0,
    ttl_seconds: int = RESERVE_TTL_SECONDS,
    max_active: int | None = None,
) -> tuple[str | None, str]:
    """尝试预留预算。成功返回 (reservation_id, "")，失败返回 (None, 原因)。

    检查项（同一事务内）：
    * 清理过期预留；
    * 今日已用 + 有效预留 + 本次预留 是否超过每日 token / 费用上限；
    * 可选的最大并发（有效预留条数）。
    """
    tokens = max(0, int(tokens or 0))
    cost = max(0.0, float(cost or 0.0))
    now = utcnow()
    now_s = _dt(now)
    expires_s = _dt(now + timedelta(seconds=max(30, int(ttl_seconds or RESERVE_TTL_SECONDS))))
    today_s = _dt(_today_start())
    rid = uuid.uuid4().hex

    engine = db.get_bind()
    raw = engine.raw_connection()
    try:
        cur = raw.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("DELETE FROM ai_budget_reservations WHERE expires_at <= ?", (now_s,))
        cur.execute(
            "SELECT COALESCE(SUM(total_tokens),0), COALESCE(SUM(estimated_cost),0) "
            "FROM ai_usage_logs WHERE created_at >= ?",
            (today_s,),
        )
        used_t, used_c = cur.fetchone()
        cur.execute(
            "SELECT COUNT(*), COALESCE(SUM(tokens),0), COALESCE(SUM(cost),0) "
            "FROM ai_budget_reservations"
        )
        active_n, res_t, res_c = cur.fetchone()
        used_t, used_c = int(used_t or 0), float(used_c or 0.0)
        active_n, res_t, res_c = int(active_n or 0), int(res_t or 0), float(res_c or 0.0)

        if settings.ai_daily_token_limit and used_t + res_t + tokens > settings.ai_daily_token_limit:
            raw.rollback()
            return None, "本次调用会超出今日 AI token 预算上限"
        if settings.ai_daily_budget_usd and used_c + res_c + cost > settings.ai_daily_budget_usd:
            raw.rollback()
            return None, "本次调用会超出今日 AI 预算上限"
        if max_active and active_n >= max_active:
            raw.rollback()
            return None, "并发请求已达上限，请稍后再试"

        cur.execute(
            "INSERT INTO ai_budget_reservations "
            "(rid, owner, user_id, tokens, cost, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (rid, owner[:120], int(user_id or 0), tokens, cost, now_s, expires_s),
        )
        raw.commit()
        return rid, ""
    except Exception as exc:  # 事务失败一律拒绝，宁可少放行也不超额
        try:
            raw.rollback()
        except Exception:
            pass
        return None, f"预算预留失败：{type(exc).__name__}"
    finally:
        raw.close()


def release(db: Session, reservation_id: str | None) -> None:
    if not reservation_id:
        return
    try:
        db.execute(text("DELETE FROM ai_budget_reservations WHERE rid = :rid"),
                   {"rid": reservation_id})
        db.commit()
    except Exception:
        db.rollback()


def snapshot(db: Session) -> dict:
    """今日已用 / 有效预留（供状态页如实展示）。"""
    now_s = _dt(utcnow())
    today_s = _dt(_today_start())
    used_t, used_c = (
        db.query(
            func.coalesce(func.sum(AiUsageLog.total_tokens), 0),
            func.coalesce(func.sum(AiUsageLog.estimated_cost), 0.0),
        )
        .filter(AiUsageLog.created_at >= _today_start())
        .one()
    )
    raw = db.get_bind().raw_connection()
    try:
        cur = raw.cursor()
        cur.execute(
            "SELECT COUNT(*), COALESCE(SUM(tokens),0), COALESCE(SUM(cost),0) "
            "FROM ai_budget_reservations WHERE expires_at > ?",
            (now_s,),
        )
        n, res_t, res_c = cur.fetchone()
    finally:
        raw.close()
    used_t, used_c = int(used_t or 0), float(used_c or 0.0)
    return {
        "used_tokens": used_t,
        "used_cost": round(used_c, 6),
        "reserved_tokens": int(res_t or 0),
        "reserved_cost": round(float(res_c or 0.0), 6),
        "active_reservations": int(n or 0),
        "daily_token_limit": settings.ai_daily_token_limit,
        "daily_budget_usd": settings.ai_daily_budget_usd,
        "reservation_ttl_seconds": RESERVE_TTL_SECONDS,
        "since": today_s,
        "estimated": True,
    }
