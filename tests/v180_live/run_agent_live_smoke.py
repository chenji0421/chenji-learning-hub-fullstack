# -*- coding: utf-8 -*-
"""真实 DeepSeek Agent 冒烟（硬上限 10 次上游调用）。

仅使用临时 SQLite / 临时数据目录与自造虚拟资料，不接触生产数据；
Key 只从环境变量读取，脚本绝不打印它。

验证：
1. 上传后自动入队并完成分类 / 摘要 / 自动笔记（真实 DeepSeek）；
2. 重复内容不重复调用（SHA256 去重）；
3. 不选附件直接提问 → 模型真实返回 tool calls → 后端实际执行工具；
4. 引用对应真实文档 / 页码；
5. token 用量与费用入账；
6. Key 不出现在数据库 / 数据目录。
"""
import asyncio
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path

MAX_CALLS = 10

TMP = Path(tempfile.mkdtemp(prefix="chl_live_"))
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/live.db"
os.environ["DATA_DIR"] = str(TMP)
os.environ["AI_ENABLED"] = "true"
os.environ["DEEPSEEK_MODEL"] = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
os.environ["DEEPSEEK_BASE_URL"] = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
os.environ["AI_EMBEDDING_PROVIDER"] = "none"
os.environ["AGENT_QUERY_EXPANSION"] = "false"  # 节省调用，避免额外查询扩展
os.environ["INGEST_SINGLE_WORKER_MODE"] = "true"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "backend"))

from app.database import (  # noqa: E402
    Base,
    SessionLocal,
    engine,
    run_migrations,
    run_v170_migrations,
    run_v180_migrations,
)
import app.kb_models  # noqa: F401,E402
from app.models import AiUsageLog, KnowledgeNote, LibraryFile, User, utcnow  # noqa: E402
from app.kb_models import (  # noqa: E402
    AgentRun,
    AgentToolCall,
    Document,
    DocumentChunk,
    IngestJob,
    KnowledgeCategory,
)
from app.config import LIBRARY_UPLOAD_DIR, settings  # noqa: E402
from app.services import agent, budget, indexing, ingest, llm  # noqa: E402

KEY = settings.deepseek_api_key
STATE = {"calls": 0}


async def counted_complete(*args, **kwargs):
    STATE["calls"] += 1
    if STATE["calls"] > MAX_CALLS:
        raise RuntimeError(f"真实调用超过硬上限 {MAX_CALLS} 次，已中止")
    print(f"  → 真实上游调用 #{STATE['calls']}", flush=True)
    return await _orig_complete(*args, **kwargs)


_orig_complete = llm.complete


def _seed_admin(db):
    user = db.query(User).filter(User.username == "live_admin").first()
    if user is None:
        user = User(username="live_admin", is_admin=True, password_hash="x")
        db.add(user)
        db.commit()
        db.refresh(user)
    return user


def _make_file(db, name: str, content: str) -> LibraryFile:
    LIBRARY_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    fname = f"{uuid.uuid4().hex}_{name}"
    path = LIBRARY_UPLOAD_DIR / fname
    path.write_text(content, encoding="utf-8")
    rec = LibraryFile(
        original_name=name,
        stored_name=fname,
        kind="file",
        ext="md",
        mime_type="text/markdown",
        size=path.stat().st_size,
        storage_path=str(path),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return rec


def main() -> int:
    if not llm.is_configured():
        print("FAIL: AI 未配置（缺少 DEEPSEEK_API_KEY / AI_ENABLED）")
        return 2
    print(f"model={settings.deepseek_model} max_calls={MAX_CALLS}")

    Base.metadata.create_all(bind=engine)
    run_migrations()
    run_v170_migrations()
    run_v180_migrations()
    indexing.ensure_fts_schema(engine)
    llm.complete = counted_complete

    db = SessionLocal()
    try:
        admin = _seed_admin(db)
        ingest.set_auto_ingest(db, True)
        db.commit()

        text = (
            "蓝鲸算法分为三步：第一步采集样本并用滑动窗口做归一化；"
            "第二步用双层循环计算每个特征的权重；第三步按误差反向修正参数。"
            "该算法适合处理传感器时序数据，在第 3 页给出了完整公式。"
        )
        f1 = _make_file(db, "蓝鲸算法说明.md", text)
        job1 = ingest.maybe_auto_enqueue(db, f1)
        db.commit()
        assert job1 is not None, "上传后未自动入队"
        print("自动入队 job", job1.id)
        status1 = ingest.process_job(job1.id)
        print("job1 status:", status1)
        if status1 != "completed":
            print("FAIL: 自动整理未完成：", status1)
            return 1
        calls_after_ingest = STATE["calls"]

        doc = db.query(Document).filter(Document.library_file_id == f1.id).first()
        note = db.query(KnowledgeNote).filter(KnowledgeNote.library_file_id == f1.id).first()
        cat = db.get(KnowledgeCategory, doc.category_id) if doc and doc.category_id else None
        chunks = db.query(DocumentChunk).filter(DocumentChunk.document_id == doc.id).count() if doc else 0
        print(f"doc={doc.id if doc else None} chunks={chunks} category={cat.name if cat else None} note_public={note.is_public if note else None}")
        if not doc or not doc.full_text or not note or note.is_public or not cat or chunks < 1:
            print("FAIL: 自动分类 / 笔记 / 索引结果不完整")
            return 1

        # 同主题但内容不同的资料：应自动复用已有分类，并只做必要调用
        text2 = (
            "蓝鲸算法的工程实现：采样阶段使用环形缓冲区降低内存；"
            "权重的双层循环可以并行化；误差修正采用指数滑动平均。"
            "文中第 5 页讨论了在传感器阵列上的部署方式。"
        )
        f3 = _make_file(db, "蓝鲸算法工程实现.md", text2)
        calls_before_same = STATE["calls"]
        job3 = ingest.maybe_auto_enqueue(db, f3)
        db.commit()
        assert job3 is not None, "第二份资料未自动入队"
        status3 = ingest.process_job(job3.id)
        calls_same = STATE["calls"] - calls_before_same
        doc3 = db.query(Document).filter(Document.library_file_id == f3.id).first()
        print(f"same-topic job status={status3} calls={calls_same} category={doc3.category_id if doc3 else None}")
        if status3 != "completed" or doc3 is None:
            print("FAIL: 同主题资料处理失败", status3)
            return 1
        if doc3.category_id != doc.category_id:
            print("FAIL: 同主题资料没有复用已有分类")
            return 1

        # 重复内容：不应再调用上游
        f2 = _make_file(db, "蓝鲸算法副本.md", text)
        job2 = ingest.maybe_auto_enqueue(db, f2)
        db.commit()
        before_dup = STATE["calls"]
        status2 = ingest.process_job(job2.id)
        after_dup = STATE["calls"]
        print(f"duplicate job status={status2} calls_before={before_dup} calls_after={after_dup}")
        if status2 != "completed" or after_dup != before_dup:
            print("FAIL: 重复内容产生了额外 AI 调用")
            return 1

        # 不选附件直接提问：Agent 自己调用工具
        calls_before_agent = STATE["calls"]
        result = asyncio.run(agent.run_agent(
            db, admin,
            "必须先用知识库工具检索资料再回答：根据我上传的资料，蓝鲸算法分几步？"
            "请引用原文页码或章节。",
        ))
        calls_agent = STATE["calls"] - calls_before_agent
        print("agent answer:", (result.get("answer") or "")[:200])
        print("tool_calls:", [(t["tool"], t["ok"]) for t in result.get("tool_calls") or []])
        print("citations:", result.get("citations"))
        if not result.get("answer"):
            print("FAIL: Agent 没有回答")
            return 1
        if not result.get("tool_calls"):
            print("FAIL: 模型没有产生任何真实工具调用")
            return 1
        citations = result.get("citations") or []
        if not citations:
            print("FAIL: 回答没有真实来源引用")
            return 1
        for c in citations:
            cdoc = db.get(Document, c.get("document_id"))
            if cdoc is None:
                print("FAIL: 引用指向不存在的文档", c)
                return 1
        # Markdown 资料没有页码/章节，但必须有真实的 chunk 定位；
        # 至少一条引用必须能定位到原文位置（page / section / chunk_id）。
        located = [
            c for c in citations
            if c.get("page") is not None or c.get("section") or c.get("chunk_id") is not None
        ]
        if not located:
            print("FAIL: 所有引用都缺少真实页码 / 章节 / 原文分块定位", citations)
            return 1

        tool_rows = db.query(AgentToolCall).count()
        usage = (
            db.query(AiUsageLog)
            .filter(AiUsageLog.total_tokens > 0)
            .all()
        )
        kinds = sorted({u.kind for u in usage})
        total_tokens = sum(u.total_tokens for u in usage)
        total_cost = sum(u.estimated_cost for u in usage)
        print(f"usage rows={len(usage)} kinds={kinds} tokens={total_tokens} cost≈${total_cost:.6f} tool_rows={tool_rows}")
        if not usage or total_tokens <= 0:
            print("FAIL: 没有记录真实 token 用量")
            return 1

        # Key 泄漏扫描（数据库 + 数据目录）
        if KEY:
            key_bytes = KEY.encode()
            for p in [TMP / "live.db", *TMP.rglob("*")]:
                if p.is_file() and key_bytes in p.read_bytes():
                    print("FAIL: 数据目录中出现 API Key")
                    return 1

        if STATE["calls"] > MAX_CALLS:
            print(f"FAIL: 调用次数 {STATE['calls']} 超过硬上限 {MAX_CALLS}")
            return 1

        snap = budget.snapshot(db)
        print("budget snapshot:", json.dumps(snap, ensure_ascii=False))
        print("RESULT:", json.dumps({
            "calls_total": STATE["calls"],
            "calls_ingest": calls_after_ingest,
            "calls_same_topic": calls_same,
            "calls_agent": calls_agent,
            "usage_rows": len(usage),
            "usage_kinds": kinds,
            "total_tokens": total_tokens,
            "estimated_cost_usd": round(total_cost, 6),
            "tool_calls": len(result.get("tool_calls") or []),
            "citations": len(citations),
        }, ensure_ascii=False))
        print("LIVE_AGENT_SMOKE_PASS")
        return 0
    finally:
        llm.complete = _orig_complete
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
