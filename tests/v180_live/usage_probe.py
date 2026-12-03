# -*- coding: utf-8 -*-
"""真实 DeepSeek 单次用量 / 费用记录探针（硬上限 1 次调用）。

只验证：真实上游返回 usage → ai_usage_logs 落库 → 费用估算与跨进程预算快照。
不写入生产数据，不调用工具，不发送任何私人资料。
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

MAX_CALLS = 1
TMP = Path(tempfile.mkdtemp(prefix="chl_usage_"))
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/usage.db"
os.environ["DATA_DIR"] = str(TMP)
os.environ["AI_ENABLED"] = "true"
os.environ["DEEPSEEK_MODEL"] = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
os.environ["DEEPSEEK_BASE_URL"] = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
os.environ["AI_EMBEDDING_PROVIDER"] = "none"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "backend"))

from app.database import Base, SessionLocal, engine, run_migrations, run_v170_migrations, run_v180_migrations  # noqa: E402
import app.kb_models  # noqa: F401,E402
from app.config import settings  # noqa: E402
from app.models import AiUsageLog, User  # noqa: E402
from app.services import agent, budget, llm  # noqa: E402

KEY = settings.deepseek_api_key
STATE = {"calls": 0}


async def counted(*args, **kwargs):
    STATE["calls"] += 1
    if STATE["calls"] > MAX_CALLS:
        raise RuntimeError("超过单次用量探针硬上限")
    return await _orig(*args, **kwargs)


_orig = llm.complete


def main() -> int:
    if not llm.is_configured():
        print("FAIL: AI 未配置")
        return 2
    Base.metadata.create_all(bind=engine)
    run_migrations()
    run_v170_migrations()
    run_v180_migrations()
    llm.complete = counted
    db = SessionLocal()
    try:
        admin = User(username="usage_probe", is_admin=True, password_hash="x")
        db.add(admin)
        db.commit()
        db.refresh(admin)
        messages = [
            {"role": "system", "content": "你是测试助手，只按要求回复。"},
            {"role": "user", "content": "请只回复：OK"},
        ]
        result = asyncio.run(llm.complete(messages, max_tokens=8, thinking=False))
        print("content:", (result.content or "").strip()[:40])
        print("usage:", json.dumps(result.usage, ensure_ascii=False))
        prompt, completion, cached, cost = agent._record_call_usage(
            db, admin, None, result.usage, messages, result.content or ""
        )
        row = (
            db.query(AiUsageLog)
            .filter(AiUsageLog.user_id == admin.id)
            .order_by(AiUsageLog.id.desc())
            .first()
        )
        snap = budget.snapshot(db)
        print("recorded:", row.prompt_tokens, row.completion_tokens, row.total_tokens, row.estimated_cost)
        print("budget snapshot:", json.dumps(snap, ensure_ascii=False))
        if STATE["calls"] != 1:
            print("FAIL: 调用次数异常", STATE["calls"])
            return 1
        if not result.usage or int(result.usage.get("total_tokens") or 0) <= 0:
            print("FAIL: 上游未返回真实 usage")
            return 1
        if row is None or row.total_tokens <= 0:
            print("FAIL: 用量未落库")
            return 1
        if snap["used_tokens"] < row.total_tokens:
            print("FAIL: 预算快照未包含本次用量")
            return 1
        if KEY:
            for p in [TMP / "usage.db", *TMP.rglob("*")]:
                if p.is_file() and KEY.encode() in p.read_bytes():
                    print("FAIL: 数据目录出现 API Key")
                    return 1
        print("RESULT:", json.dumps({
            "calls": STATE["calls"],
            "model": settings.deepseek_model,
            "prompt_tokens": row.prompt_tokens,
            "completion_tokens": row.completion_tokens,
            "total_tokens": row.total_tokens,
            "estimated_cost_usd": round(row.estimated_cost, 8),
            "usage_estimated": bool(row.usage_estimated),
        }, ensure_ascii=False))
        print("USAGE_PROBE_PASS")
        return 0
    finally:
        llm.complete = _orig
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
