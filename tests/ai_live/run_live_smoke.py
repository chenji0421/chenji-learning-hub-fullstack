# -*- coding: utf-8 -*-
"""DeepSeek 真实调用冒烟测试（手动工作流专用，绝不打印/落盘 API Key）。

设计约束：
* 最多发起 6 次真实上游调用，实际约 5 次；
* 只在临时 SQLite + 临时数据目录里运行，绝不触碰生产数据；
* 使用虚拟资料（自造 Markdown / PDF），不发送任何真实私人文件；
* 只从环境变量读取 DEEPSEEK_API_KEY，任何输出与数据库都不包含它。

运行（CI 内）：PYTHONPATH=backend python tests/ai_live/run_live_smoke.py
"""
import asyncio
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="ai_live_"))
os.environ["DATABASE_URL"] = f"sqlite:///{(TMP / 'live.db').as_posix()}"
os.environ["DATA_DIR"] = str(TMP / "data")
os.environ["AUTH_SECRET"] = "live-smoke-test-only-not-a-real-secret-0123456789abcdef"
os.environ["AI_ENABLED"] = "true"
os.environ["FRONTEND_URL"] = "http://localhost:5173"
os.environ.setdefault("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
os.environ.setdefault("DEEPSEEK_MODEL", "deepseek-flash")

KEY = os.environ.get("DEEPSEEK_API_KEY", "").strip()
if not KEY:
    print("FAIL: DEEPSEEK_API_KEY 未配置")
    sys.exit(2)

from fastapi.testclient import TestClient  # noqa: E402

from app import auth as auth_service  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from app.config import DATA_DIR, LIBRARY_UPLOAD_DIR, settings  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AiUsageLog, KnowledgeNote, LibraryFile, User  # noqa: E402
from app.services import ai_client  # noqa: E402

RESULT = []
CALLS = {"n": 0}
MAX_CALLS = 6
CAPTURED_BODIES = []


def check(name, cond, detail=""):
    RESULT.append({"check": name, "ok": bool(cond), "detail": str(detail)[:300]})
    print(("PASS " if cond else "FAIL ") + name + (f" :: {detail}" if detail else ""))


def sse_events(text):
    events = []
    for line in text.splitlines():
        if line.startswith("data:"):
            try:
                events.append(json.loads(line[5:].strip()))
            except json.JSONDecodeError:
                pass
    return events


def chat(client, payload, abort=False):
    CALLS["n"] += 1
    assert CALLS["n"] <= MAX_CALLS, "upstream call budget exceeded"
    r = client.post("/api/admin/ai/chat", json=payload)
    CAPTURED_BODIES.append(r.text)
    return r


def main():
    check("key_present", bool(KEY))
    check("ai_configured", ai_client.is_configured())
    check("model_is_flash", settings.deepseek_model == "deepseek-flash", settings.deepseek_model)
    check("default_thinking_off", settings.ai_default_thinking is False)

    # 临时管理员 + 鉴权依赖覆盖（不修改任何真实账号）
    s = SessionLocal()
    admin = s.query(User).filter(User.username == "live_smoke_admin").first()
    if admin is None:
        admin = User(username="live_smoke_admin", name="Live Smoke", is_admin=True)
        s.add(admin)
        s.commit()
        s.refresh(admin)
    admin_id = admin.id
    s.close()

    class FakeUser:
        def __init__(self):
            self.id = admin_id
            self.is_admin = True

    fake = FakeUser()
    app.dependency_overrides[auth_service.require_admin] = lambda: fake
    app.dependency_overrides[auth_service.get_optional_user] = lambda: fake

    # 虚拟资料：Markdown + 自造 PDF
    lib_dir = Path(LIBRARY_UPLOAD_DIR)
    lib_dir.mkdir(parents=True, exist_ok=True)
    md_path = lib_dir / "live_md_notes.md"
    md_text = (
        "# 光合作用小抄\n\n"
        "光合作用是绿色植物利用光能，把二氧化碳和水合成有机物并放出氧气的过程。\n"
        "它发生在叶绿体中，主要分为光反应和暗反应两个阶段。\n"
        "光照强度、二氧化碳浓度和温度都会影响光合作用速率。\n"
    )
    md_path.write_text(md_text, encoding="utf-8")

    pdf_path = lib_dir / "live_pdf_lesson.pdf"
    try:
        from reportlab.pdfgen import canvas
    except ImportError:
        print("FAIL: reportlab not installed")
        sys.exit(2)
    c = canvas.Canvas(str(pdf_path))
    c.drawString(72, 760, "Arduino Lesson 1: Blink the on-board LED.")
    c.drawString(72, 740, "The LED is connected to pin 13.")
    c.drawString(72, 720, "Use pinMode(13, OUTPUT) and digitalWrite(13, HIGH).")
    c.showPage()
    c.save()

    s = SessionLocal()
    md_file = LibraryFile(kind="file", original_name="光合作用小抄.md",
                          stored_name=md_path.name, storage_path=str(md_path),
                          mime_type="text/markdown", ext="md", size=md_path.stat().st_size)
    pdf_file = LibraryFile(kind="file", original_name="Arduino 第1课.pdf",
                           stored_name=pdf_path.name, storage_path=str(pdf_path),
                           mime_type="application/pdf", ext="pdf", size=pdf_path.stat().st_size)
    s.add_all([md_file, pdf_file])
    s.commit()
    s.refresh(md_file)
    s.refresh(pdf_file)
    md_id, pdf_id = md_file.id, pdf_file.id
    s.close()

    pdf_bytes_before = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    md_bytes_before = hashlib.sha256(md_path.read_bytes()).hexdigest()

    check("pdf_extract_pages", "[第 1 页]" in ai_client.extract_text(pdf_path, "pdf"))
    check("pdf_extract_text", "pin 13" in ai_client.extract_text(pdf_path, "pdf").lower())
    check("md_extract", "光合作用" in ai_client.extract_text(md_path, "md"))

    client = TestClient(app)
    conv_id = None

    # 1) 普通流式对话
    r = chat(client, {"message": "用一句话回答：1+1 等于几？"})
    check("chat1_status_200", r.status_code == 200, r.status_code)
    ev1 = sse_events(r.text)
    done1 = next((e for e in ev1 if e.get("type") == "done"), None)
    delta1 = "".join(e.get("text", "") for e in ev1 if e.get("type") == "delta")
    check("chat1_sse_deltas", len(delta1) > 0, len(delta1))
    check("chat1_done", done1 is not None and done1.get("conversation_id") is not None)
    if done1:
        conv_id = done1["conversation_id"]
        check("chat1_upstream_usage", int(done1.get("usage", {}).get("total_tokens") or 0) > 0,
              done1.get("usage"))

    # 2) 多轮对话（同一会话）
    r = chat(client, {"conversation_id": conv_id, "message": "我刚才问了你什么？用一句话回答。"})
    ev2 = sse_events(r.text)
    done2 = next((e for e in ev2 if e.get("type") == "done"), None)
    delta2 = "".join(e.get("text", "") for e in ev2 if e.get("type") == "delta")
    check("chat2_same_conversation", bool(done2) and done2.get("conversation_id") == conv_id)
    check("chat2_content", len(delta2) > 0, len(delta2))

    # 3) PDF 资料分析（用户主动选择的虚拟 PDF）
    r = chat(client, {"message": "请用两点摘要这份资料。", "file_ids": [pdf_id], "mode": "summarize"})
    ev3 = sse_events(r.text)
    done3 = next((e for e in ev3 if e.get("type") == "done"), None)
    delta3 = "".join(e.get("text", "") for e in ev3 if e.get("type") == "delta")
    check("pdf_summary_ok", r.status_code == 200 and bool(done3) and len(delta3) > 0)

    # 4) 知识整理（Markdown 资料提取知识点）
    r = chat(client, {"message": "提取两个核心知识点。", "file_ids": [md_id], "mode": "keypoints"})
    ev4 = sse_events(r.text)
    done4 = next((e for e in ev4 if e.get("type") == "done"), None)
    delta4 = "".join(e.get("text", "") for e in ev4 if e.get("type") == "delta")
    check("keypoints_ok", r.status_code == 200 and bool(done4) and len(delta4) > 0)

    # 5) 停止生成：服务层取消，验证上游连接随生成器关闭而释放
    async def cancel_probe():
        msgs = ai_client.build_messages([], "请写一段大约一百五十字的学习建议。", "", "chat")
        gen = ai_client.stream_chat(msgs, 2000, 60, False)
        first = None
        async for kind, data in gen:
            if kind == "delta" and data:
                first = str(data)
                break
        await gen.aclose()
        return first

    CALLS["n"] += 1
    first_delta = asyncio.run(cancel_probe())
    check("cancel_gets_partial", bool(first_delta), (first_delta or "")[:40])

    # 会话与消息
    r = client.get(f"/api/admin/ai/conversations/{conv_id}/messages")
    msgs = r.json() if r.status_code == 200 else []
    check("conversation_messages", r.status_code == 200 and len(msgs) >= 4, len(msgs))

    # 保存为私人笔记（用户确认后的动作，无上游调用）
    r = client.post("/api/admin/ai/save-note", json={"conversation_id": conv_id, "title": "AI 冒烟测试笔记"})
    check("save_note_201", r.status_code == 201, r.status_code)
    note_id = r.json().get("id") if r.status_code == 201 else None
    check("save_note_private", r.status_code == 201 and r.json().get("is_public") is False)

    # 用量与状态
    st = client.get("/api/admin/ai/status")
    data = st.json() if st.status_code == 200 else {}
    check("status_enabled_configured", data.get("enabled") is True and data.get("configured") is True, data.get("model"))
    check("status_known_model", data.get("known_model") is True)
    check("status_usage_recorded", (data.get("used_today_tokens") or 0) > 0 and (data.get("used_today_cost") or 0) > 0,
          {"tokens": data.get("used_today_tokens"), "cost": data.get("used_today_cost")})
    check("status_cost_marked_estimated", data.get("used_today_cost_estimated") is True)
    check("status_price_tiers", all((data.get(k) or 0) > 0 for k in
                                    ("price_cache_hit_per_m", "price_cache_miss_per_m", "price_output_per_m")))

    s = SessionLocal()
    logs = s.query(AiUsageLog).filter(AiUsageLog.user_id == admin_id).all()
    row_info = [{
        "model": row.model,
        "prompt": row.prompt_tokens,
        "completion": row.completion_tokens,
        "cached": row.cached_tokens,
        "total": row.total_tokens,
        "cost": round(float(row.estimated_cost or 0.0), 8),
        "estimated": bool(row.usage_estimated),
    } for row in logs]
    s.close()
    check("usage_rows_ge4", len(logs) >= 4, len(logs))
    check("usage_rows_model", all(x["model"] == "deepseek-flash" for x in row_info))
    check("usage_rows_tokens", all(x["total"] > 0 for x in row_info))
    check("usage_rows_cost", all(x["cost"] > 0 for x in row_info))
    check("usage_upstream_reported", any(not x["estimated"] for x in row_info),
          [x["estimated"] for x in row_info])

    # 费用估算分档 + 高峰 ×2 + 模型单价（纯本地计算，不花钱）
    nonpeak = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)   # 周一白天（UTC 12 点，非高峰）
    peak = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)        # 周一 UTC 02 点，高峰
    flash_nonpeak = ai_client.estimate_cost_usd(1_000_000, 1_000_000, 0, "deepseek-flash", nonpeak)
    flash_cached = ai_client.estimate_cost_usd(1_000_000, 0, 1_000_000, "deepseek-flash", nonpeak)
    flash_peak = ai_client.estimate_cost_usd(1_000_000, 1_000_000, 0, "deepseek-flash", peak)
    pro_nonpeak = ai_client.estimate_cost_usd(1_000_000, 1_000_000, 0, "deepseek-v4-pro", nonpeak)
    check("cost_cache_miss_plus_output", abs(flash_nonpeak - (0.15 + 0.6)) < 1e-9, flash_nonpeak)
    check("cost_cache_hit", abs(flash_cached - 0.003) < 1e-9, flash_cached)
    check("cost_peak_double", abs(flash_peak - 1.5) < 1e-9, flash_peak)
    check("cost_pro_model", abs(pro_nonpeak - (0.66 + 1.98)) < 1e-9, pro_nonpeak)
    check("unknown_model_flagged", ai_client.is_known_model("no-such-model") is False)

    # 每日限额（本地强制，不发起上游调用）
    saved_limit = settings.ai_daily_token_limit
    saved_budget = settings.ai_daily_budget_usd
    try:
        settings.ai_daily_token_limit = 1
        r = client.post("/api/admin/ai/chat", json={"conversation_id": conv_id, "message": "还会再调用吗？"})
        check("daily_token_limit_429", r.status_code == 429, r.status_code)
        settings.ai_daily_token_limit = saved_limit
        settings.ai_daily_budget_usd = 1e-9
        r = client.post("/api/admin/ai/chat", json={"conversation_id": conv_id, "message": "还会再调用吗？"})
        check("daily_budget_429", r.status_code == 429, r.status_code)
    finally:
        settings.ai_daily_token_limit = saved_limit
        settings.ai_daily_budget_usd = saved_budget

    # 未登录访客：AI / 私人资料一律拒绝
    pub = TestClient(app)
    app.dependency_overrides.clear()  # 模拟真实访客，无任何鉴权覆盖
    r = pub.get("/api/admin/ai/status")
    check("public_ai_status_401", r.status_code == 401, r.status_code)
    r = pub.post("/api/admin/ai/chat", json={"message": "hi"})
    check("public_ai_chat_401", r.status_code == 401, r.status_code)
    r = pub.get("/api/library/files")
    check("public_library_no_private", r.status_code == 200 and r.json() == [], r.status_code)
    for path in (f"/api/library/files/{pdf_id}", f"/api/library/files/{pdf_id}/download",
                 f"/api/library/files/{pdf_id}/preview"):
        r = pub.get(path)
        check("public_private_file_blocked" + path.split("/")[-1], r.status_code in (404, 403), r.status_code)
    r = pub.get("/api/knowledge")
    pub_notes = r.json() if r.status_code == 200 else []
    check("public_knowledge_hides_private", all(n.get("id") != note_id for n in pub_notes), len(pub_notes))

    # 管理员视角仍能看到自己保存的私人笔记
    app.dependency_overrides[auth_service.require_admin] = lambda: fake
    app.dependency_overrides[auth_service.get_optional_user] = lambda: fake
    r = client.get("/api/knowledge")
    admin_notes = r.json() if r.status_code == 200 else []
    check("admin_sees_saved_note", any(n.get("id") == note_id for n in admin_notes))

    # AI 只读：资料文件字节未被修改
    check("files_unmodified_by_ai",
          hashlib.sha256(pdf_path.read_bytes()).hexdigest() == pdf_bytes_before
          and hashlib.sha256(md_path.read_bytes()).hexdigest() == md_bytes_before)

    # Key 泄漏检查：响应体 / SQLite / 数据目录 都不含 Key
    key_hit = any(KEY in body for body in CAPTURED_BODIES)
    db_path = Path(make_url(settings.database_url).database)
    key_in_db = KEY.encode() in db_path.read_bytes() if db_path.is_file() else False
    key_in_files = False
    data_root = Path(DATA_DIR)
    candidates = list(data_root.rglob("*")) + [db_path]
    for fp in candidates:
        if fp.is_file() and KEY.encode() in fp.read_bytes():
            key_in_files = True
            break
    check("key_not_in_responses", not key_hit)
    check("key_not_in_sqlite", not key_in_db)
    check("key_not_in_data_dir", not key_in_files)

    # 调用次数预算
    check("upstream_calls_le_6", CALLS["n"] <= MAX_CALLS, CALLS["n"])

    failed = [x for x in RESULT if not x["ok"]]
    summary = {
        "total_checks": len(RESULT),
        "failed": len(failed),
        "upstream_calls": CALLS["n"],
        "usage_rows": row_info,
        "failed_checks": [x["check"] for x in failed],
    }
    print("\nSUMMARY " + json.dumps(summary, ensure_ascii=False))
    sys.exit(0 if not failed else 1)


if __name__ == "__main__":
    main()
