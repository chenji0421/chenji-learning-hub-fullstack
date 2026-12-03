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

v1.9.x 增补：
* 每日额度可在管理后台修改，运行时以 app_settings 为准（缺省回退配置）；
* 区分「前台问答」(foreground) 与「后台整理」(background)：后台最多只能
  用到「每日上限 − 前台预留」，保证批量整理不会把前台问答额度吃光。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AiUsageLog, utcnow

RESERVE_TTL_SECONDS = 600

# 额度设置的 app_settings 键（管理员可在后台修改这些值）
QUOTA_TOKEN_KEY = "ai_daily_token_limit"
QUOTA_COST_KEY = "ai_daily_budget_usd"
QUOTA_RESERVE_TOKEN_KEY = "ai_foreground_reserve_tokens"
QUOTA_RESERVE_COST_KEY = "ai_foreground_reserve_cost_usd"
_QUOTA_KEYS = (
    QUOTA_TOKEN_KEY,
    QUOTA_COST_KEY,
    QUOTA_RESERVE_TOKEN_KEY,
    QUOTA_RESERVE_COST_KEY,
)


def _today_start() -> datetime:
    now = datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).replace(tzinfo=None)


def _dt(value: datetime) -> str:
    return value.isoformat(sep=" ")


def _parse_limits(rows: dict) -> dict:
    """把原始字符串设置解析成生效额度。

    * 0 表示该维度不限制（沿用原语义）；
    * 前台预留不应超过每日上限；超过则视为「全部额度都给前台」，
      后台最多用到 0（即后台全部暂停），不会出现负数上限。
    """

    def _num(key: str, default, cast):
        raw = rows.get(key)
        if raw is None or str(raw).strip() == "":
            return cast(default)
        try:
            return cast(float(raw))
        except (TypeError, ValueError):
            return cast(default)

    total_t = max(0, _num(QUOTA_TOKEN_KEY, settings.ai_daily_token_limit, int))
    total_c = max(0.0, _num(QUOTA_COST_KEY, settings.ai_daily_budget_usd, float))
    res_t_cfg = max(
        0, _num(QUOTA_RESERVE_TOKEN_KEY, settings.ai_foreground_reserve_tokens, int)
    )
    res_c_cfg = max(
        0.0,
        _num(QUOTA_RESERVE_COST_KEY, settings.ai_foreground_reserve_cost_usd, float),
    )
    # 无限额度时预留无意义；否则预留不超过上限
    res_t = 0 if total_t == 0 else min(total_t, res_t_cfg)
    res_c = 0.0 if total_c == 0 else min(total_c, res_c_cfg)
    return {
        # 展示 / 前台检查用的原始额度（0 = 不限制）
        "daily_token_limit": total_t,
        "daily_budget_usd": total_c,
        "foreground_reserve_tokens": res_t,
        "foreground_reserve_cost": res_c,
        # 后台可用的硬上限（None = 不限制；0 = 后台全部暂停）
        "background_token_cap": None if total_t == 0 else max(0, total_t - res_t),
        "background_cost_cap": None if total_c == 0 else max(0.0, total_c - res_c),
    }


def effective_limits(db: Session) -> dict:
    """读取当前生效额度：数据库设置优先，缺省回退到配置。"""
    try:
        from app.kb_models import AppSetting

        rows = {
            r.key: r.value
            for r in db.query(AppSetting)
            .filter(AppSetting.key.in_(_QUOTA_KEYS))
            .all()
        }
    except Exception:
        rows = {}
    return _parse_limits(rows)


def _read_limits_raw(cur) -> dict:
    """在预留事务内读取额度（与预留共用同一连接，避免跨连接锁）。"""
    try:
        cur.execute(
            "SELECT key, value FROM app_settings WHERE key IN (?,?,?,?)",
            _QUOTA_KEYS,
        )
        rows = {k: v for k, v in cur.fetchall()}
    except Exception:
        rows = {}
    return _parse_limits(rows)


def set_limits(
    db: Session,
    *,
    daily_token_limit: int,
    daily_budget_usd: float,
    foreground_reserve_tokens: int,
    foreground_reserve_cost_usd: float,
) -> dict:
    """保存 AI 额度设置（管理员调用）。只改这几个键，不影响历史用量记录。"""
    from app.kb_models import AppSetting

    values = {
        QUOTA_TOKEN_KEY: str(int(daily_token_limit)),
        QUOTA_COST_KEY: str(float(daily_budget_usd)),
        QUOTA_RESERVE_TOKEN_KEY: str(int(foreground_reserve_tokens)),
        QUOTA_RESERVE_COST_KEY: str(float(foreground_reserve_cost_usd)),
    }
    for key, value in values.items():
        row = db.get(AppSetting, key)
        if row is None:
            db.add(AppSetting(key=key, value=value))
        else:
            row.value = value
    db.commit()
    return effective_limits(db)


def reserve(
    db: Session,
    *,
    owner: str,
    tokens: int,
    cost: float,
    user_id: int = 0,
    ttl_seconds: int = RESERVE_TTL_SECONDS,
    max_active: int | None = None,
    kind: str = "foreground",
) -> tuple[str | None, str]:
    """尝试预留预算。成功返回 (reservation_id, "")，失败返回 (None, 原因)。

    kind：
    * "foreground"（前台问答）：可用到每日总上限；
    * "background"（后台整理）：只能用到「每日上限 − 前台预留」，
      确保批量整理不会耗尽前台额度。

    检查项（同一事务内）：
    * 清理过期预留；
    * 今日已用 + 有效预留 + 本次预留 是否超过对应上限；
    * 可选的最大并发（有效预留条数）。
    """
    tokens = max(0, int(tokens or 0))
    cost = max(0.0, float(cost or 0.0))
    now = utcnow()
    now_s = _dt(now)
    expires_s = _dt(now + timedelta(seconds=max(30, int(ttl_seconds or RESERVE_TTL_SECONDS))))
    today_s = _dt(_today_start())
    rid = uuid.uuid4().hex
    background = (kind or "foreground") == "background"

    engine = db.get_bind()
    raw = engine.raw_connection()
    try:
        cur = raw.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("DELETE FROM ai_budget_reservations WHERE expires_at <= ?", (now_s,))
        limits = _read_limits_raw(cur)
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

        if background:
            token_cap = limits["background_token_cap"]
            cost_cap = limits["background_cost_cap"]
            token_msg = "后台整理已达到可用来前台预留之外的今日 AI token 预算，任务已暂停"
            cost_msg = "后台整理已达到可用来前台预留之外的今日 AI 预算，任务已暂停"
        else:
            token_cap = None if not limits["daily_token_limit"] else limits["daily_token_limit"]
            cost_cap = None if not limits["daily_budget_usd"] else limits["daily_budget_usd"]
            token_msg = "本次调用会超出今日 AI token 预算上限"
            cost_msg = "本次调用会超出今日 AI 预算上限"

        # token_cap / cost_cap 为 None 表示不限制；数值（含 0）则硬性比较。
        if token_cap is not None and used_t + res_t + tokens > token_cap:
            raw.rollback()
            return None, token_msg
        if cost_cap is not None and used_c + res_c + cost > cost_cap:
            raw.rollback()
            return None, cost_msg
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
    """今日已用 / 有效预留 / 生效额度（供状态页如实展示）。"""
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
    limits = effective_limits(db)
    return {
        "used_tokens": used_t,
        "used_cost": round(used_c, 6),
        "reserved_tokens": int(res_t or 0),
        "reserved_cost": round(float(res_c or 0.0), 6),
        "active_reservations": int(n or 0),
        "daily_token_limit": limits["daily_token_limit"],
        "daily_budget_usd": limits["daily_budget_usd"],
        "foreground_reserve_tokens": limits["foreground_reserve_tokens"],
        "foreground_reserve_cost": limits["foreground_reserve_cost"],
        "background_token_cap": limits["background_token_cap"],
        "background_cost_cap": limits["background_cost_cap"],
        "reservation_ttl_seconds": RESERVE_TTL_SECONDS,
        "since": today_s,
        "estimated": True,
    }
