"""v1.7.0 接口回归：首页可编辑、资料库、知识笔记、AI、权限与路径安全。

全部使用临时 SQLite 与虚拟文件，绝不接触生产数据或真实 DeepSeek Key。
"""
import io
import unittest

from tests.v170 import support  # noqa: F401  必须在导入 app 之前执行

from fastapi.testclient import TestClient

from app.main import app
from app.database import SessionLocal, run_v170_migrations
from app.models import (
    AiConversation,
    AiMessage,
    AiUsageLog,
    Article,
    KnowledgeNote,
    LibraryFile,
    NoteItem,
    User,
    utcnow,
)
from app.auth import create_access_token

client = TestClient(app)


def _make_admin(username="v170_admin"):
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == username).first()
        if user is None:
            user = User(username=username, is_admin=True, password_hash="x")
            db.add(user)
            db.commit()
            db.refresh(user)
        token = create_access_token(user)
        return token
    finally:
        db.close()


def _make_reader(username="v170_reader"):
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == username).first()
        if user is None:
            user = User(username=username, is_admin=False, password_hash="x")
            db.add(user)
            db.commit()
            db.refresh(user)
        return create_access_token(user)
    finally:
        db.close()


class HomeConfigTest(unittest.TestCase):
    def test_home_config_persists(self):
        token = _make_admin()
        cookies = support.auth_cookies(token)
        payload = {
            "site_title": "测试标题",
            "site_subtitle": "测试副标题",
            "home_markdown": "# 你好\n\n公式 $a^2+b^2=c^2$",
            "quick_links": [{"label": "笔记", "url": "#/knowledge"}],
            "home_modules": [
                {"key": "about", "title": "关于", "visible": True, "order": 1}
            ],
        }
        r = client.put("/api/admin/about-profile", json=payload, cookies=cookies)
        self.assertEqual(r.status_code, 200, r.text)
        public = client.get("/api/about-profile").json()
        self.assertEqual(public["site_title"], "测试标题")
        self.assertEqual(public["quick_links"][0]["url"], "#/knowledge")
        self.assertEqual(len(public["home_modules"]), 1)


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.cookies = support.auth_cookies(_make_admin())

    def test_upload_private_and_access_control(self):
        r = client.post(
            "/api/admin/library/upload",
            data={"note": "测试备注", "tags": "数学,复习", "is_public": "false"},
            files={"file": ("测试资料.txt", io.BytesIO("你好世界".encode()), "text/plain")},
            cookies=self.cookies,
        )
        self.assertEqual(r.status_code, 201, r.text)
        file_id = r.json()["id"]
        self.assertFalse(r.json()["is_public"])

        # 管理员能看到，访客看不到私人文件
        admin_list = client.get("/api/library/files", cookies=self.cookies).json()
        self.assertTrue(any(f["id"] == file_id for f in admin_list))
        anon_list = client.get("/api/library/files").json()
        self.assertFalse(any(f["id"] == file_id for f in anon_list))

        # 下载：管理员 200，访客 404
        self.assertEqual(
            client.get(f"/api/library/files/{file_id}/download", cookies=self.cookies).status_code,
            200,
        )
        self.assertEqual(
            client.get(f"/api/library/files/{file_id}/download").status_code, 404
        )

        # 文本预览返回原文
        prev = client.get(f"/api/library/files/{file_id}/preview", cookies=self.cookies)
        self.assertEqual(prev.status_code, 200)
        self.assertIn("你好世界", prev.text)

        # 回收站 → 恢复 → 彻底删除
        self.assertEqual(
            client.delete(f"/api/admin/library/files/{file_id}", cookies=self.cookies).status_code, 204
        )
        self.assertFalse(
            any(f["id"] == file_id for f in client.get("/api/library/files", cookies=self.cookies).json())
        )
        self.assertEqual(
            client.post(f"/api/admin/library/files/{file_id}/restore", cookies=self.cookies).status_code, 200
        )
        self.assertEqual(
            client.delete(f"/api/admin/library/files/{file_id}/permanent", cookies=self.cookies).status_code, 204
        )

    def test_forbidden_extension(self):
        r = client.post(
            "/api/admin/library/upload",
            data={},
            files={"file": ("bad.exe", io.BytesIO(b"MZ..."), "application/octet-stream")},
            cookies=self.cookies,
        )
        self.assertEqual(r.status_code, 400)

    def test_path_traversal_rejected(self):
        db = SessionLocal()
        try:
            bad = LibraryFile(
                kind="file",
                original_name="evil.txt",
                stored_name="evil",
                storage_path="C:/Windows/win.ini",
                ext="txt",
                size=1,
                is_public=False,
            )
            db.add(bad)
            db.commit()
            db.refresh(bad)
            bad_id = bad.id
        finally:
            db.close()
        r = client.get(f"/api/library/files/{bad_id}/download", cookies=self.cookies)
        self.assertIn(r.status_code, (400, 404))
        # 清理
        db = SessionLocal()
        try:
            obj = db.get(LibraryFile, bad_id)
            if obj:
                db.delete(obj)
                db.commit()
        finally:
            db.close()


class KnowledgeTest(unittest.TestCase):
    def test_visibility_and_search(self):
        cookies = support.auth_cookies(_make_admin())
        r = client.post(
            "/api/admin/knowledge",
            json={
                "title": "私人笔记 唯一标题",
                "content": "内容包含 关键字ABC",
                "tags": ["t1"],
                "is_public": False,
            },
            cookies=cookies,
        )
        self.assertEqual(r.status_code, 201, r.text)
        note_id = r.json()["id"]

        # 访客看不到私人笔记
        self.assertEqual(client.get(f"/api/knowledge/{note_id}").status_code, 404)

        # 公开后访客可读
        client.put(f"/api/admin/knowledge/{note_id}", json={"is_public": True}, cookies=cookies)
        self.assertEqual(client.get(f"/api/knowledge/{note_id}").status_code, 200)

        # 全文搜索命中
        found = client.get("/api/knowledge", params={"q": "关键字ABC"}).json()
        self.assertTrue(any(n["id"] == note_id for n in found))

        # 导出 Markdown
        export = client.get(f"/api/knowledge/{note_id}/export")
        self.assertEqual(export.status_code, 200)
        self.assertIn("私人笔记 唯一标题", export.text)

        client.delete(f"/api/admin/knowledge/{note_id}", cookies=cookies)

    def test_migration_idempotent(self):
        db = SessionLocal()
        try:
            art = Article(title="迁移文章", content="正文", status="published", category="归档")
            db.add(art)
            db.commit()
            db.refresh(art)
            art_id = art.id
        finally:
            db.close()
        run_v170_migrations()
        run_v170_migrations()
        db = SessionLocal()
        try:
            matches = (
                db.query(KnowledgeNote)
                .filter(KnowledgeNote.source == "article", KnowledgeNote.legacy_id == art_id)
                .all()
            )
            self.assertEqual(len(matches), 1)
            self.assertTrue(matches[0].is_public)  # published → 公开
        finally:
            db.close()

    def test_note_item_migration(self):
        db = SessionLocal()
        try:
            item = NoteItem(title="迁移PDF笔记", section_id=1, file_path="", is_public=True)
            db.add(item)
            db.commit()
            db.refresh(item)
            item_id = item.id
        finally:
            db.close()
        run_v170_migrations()
        db = SessionLocal()
        try:
            rows = (
                db.query(KnowledgeNote)
                .filter(KnowledgeNote.source == "note_item", KnowledgeNote.legacy_id == item_id)
                .all()
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].folder, "PDF 资料")
            self.assertTrue(rows[0].is_public)
        finally:
            db.close()


class AiTest(unittest.TestCase):
    def test_requires_admin(self):
        self.assertEqual(client.get("/api/admin/ai/status").status_code, 401)
        reader = support.auth_cookies(_make_reader())
        self.assertEqual(client.get("/api/admin/ai/status", cookies=reader).status_code, 403)

    def test_status_unconfigured_and_chat_503(self):
        cookies = support.auth_cookies(_make_admin())
        status = client.get("/api/admin/ai/status", cookies=cookies)
        self.assertEqual(status.status_code, 200)
        body = status.json()
        self.assertFalse(body["configured"])
        self.assertFalse(body["enabled"])
        # 未配置时对话明确返回 503，不会假装成功
        r = client.post("/api/admin/ai/chat", json={"message": "你好"}, cookies=cookies)
        self.assertEqual(r.status_code, 503)

    def test_save_note_private(self):
        cookies = support.auth_cookies(_make_admin())
        r = client.post(
            "/api/admin/ai/save-note",
            json={"title": "AI 保存测试", "content": "AI 生成内容", "folder": "AI 整理"},
            cookies=cookies,
        )
        self.assertEqual(r.status_code, 201, r.text)
        self.assertFalse(r.json()["is_public"])
        # 清理
        client.delete(f"/api/admin/knowledge/{r.json()['id']}", cookies=cookies)

    def test_api_key_never_echoed(self):
        cookies = support.auth_cookies(_make_admin())
        status = client.get("/api/admin/ai/status", cookies=cookies).text
        self.assertNotIn("api_key", status.lower())

    def test_streaming_chat_and_usage(self):
        import app.routers.ai as ai_mod

        async def fake_stream(messages, max_tokens, timeout, thinking=None):
            self.assertIs(thinking, None)  # 未指定时交给后端默认（默认非思考）
            yield "delta", "你好"
            yield "delta", "，世界"
            yield "usage", {
                "prompt_tokens": 10,
                "completion_tokens": 4,
                "total_tokens": 14,
            }

        orig_conf = ai_mod.ai_client.is_configured
        orig_stream = ai_mod.ai_client.stream_chat
        ai_mod.ai_client.is_configured = lambda: True
        ai_mod.ai_client.stream_chat = fake_stream
        try:
            cookies = support.auth_cookies(_make_admin())
            r = client.post(
                "/api/admin/ai/chat",
                json={"message": "流式测试唯一消息"},
                cookies=cookies,
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIn('"delta"', r.text)
            self.assertIn("你好", r.text)
            self.assertIn('"done"', r.text)
        finally:
            ai_mod.ai_client.is_configured = orig_conf
            ai_mod.ai_client.stream_chat = orig_stream

        db = SessionLocal()
        try:
            conv = (
                db.query(AiConversation)
                .filter(AiConversation.title.like("%流式测试唯一消息%"))
                .order_by(AiConversation.id.desc())
                .first()
            )
            self.assertIsNotNone(conv)
            msgs = db.query(AiMessage).filter(AiMessage.conversation_id == conv.id).all()
            self.assertTrue(any(m.role == "assistant" and "世界" in m.content for m in msgs))
            usage = (
                db.query(AiUsageLog)
                .filter(AiUsageLog.conversation_id == conv.id)
                .order_by(AiUsageLog.id.desc())
                .first()
            )
            self.assertIsNotNone(usage)
            self.assertEqual(usage.total_tokens, 14)
        finally:
            db.close()

    def test_daily_limit_blocks_chat(self):
        import app.routers.ai as ai_mod

        db = SessionLocal()
        try:
            admin = db.query(User).filter(User.username == "v170_admin").first()
            log = AiUsageLog(
                user_id=admin.id,
                total_tokens=10**9,
                estimated_cost=0.0,
                created_at=utcnow(),
            )
            db.add(log)
            db.commit()
            db.refresh(log)
            log_id = log.id
        finally:
            db.close()

        orig_conf = ai_mod.ai_client.is_configured
        ai_mod.ai_client.is_configured = lambda: True
        try:
            cookies = support.auth_cookies(_make_admin())
            r = client.post(
                "/api/admin/ai/chat",
                json={"message": "限额测试"},
                cookies=cookies,
            )
            self.assertEqual(r.status_code, 429, r.text)
        finally:
            ai_mod.ai_client.is_configured = orig_conf
            # 清理超限记录，避免影响后续测试
            db = SessionLocal()
            try:
                obj = db.get(AiUsageLog, log_id)
                if obj:
                    db.delete(obj)
                    db.commit()
            finally:
                db.close()


class SecurityTest(unittest.TestCase):
    def test_library_admin_only_writes(self):
        reader = support.auth_cookies(_make_reader())
        r = client.post(
            "/api/admin/library/upload",
            data={},
            files={"file": ("x.txt", io.BytesIO(b"hi"), "text/plain")},
            cookies=reader,
        )
        self.assertEqual(r.status_code, 403)

    def test_folders_admin_only(self):
        self.assertEqual(client.get("/api/library/folders").status_code, 401)

    def test_upload_disguised_active_content_rejected(self):
        """伪造扩展名：.png 实为 HTML，必须拒绝。"""
        cookies = support.auth_cookies(_make_admin())
        r = client.post(
            "/api/admin/library/upload",
            data={},
            files={
                "file": (
                    "evil.png",
                    io.BytesIO(b"<!doctype html><script>alert(1)</script>"),
                    "image/png",
                )
            },
            cookies=cookies,
        )
        self.assertEqual(r.status_code, 400, r.text)

    def test_upload_real_png_accepted(self):
        cookies = support.auth_cookies(_make_admin())
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
        r = client.post(
            "/api/admin/library/upload",
            data={},
            files={"file": ("ok.png", io.BytesIO(png), "image/png")},
            cookies=cookies,
        )
        self.assertEqual(r.status_code, 201, r.text)
        # 内联预览使用扩展名推导的 MIME，不信任上传时的 Content-Type
        prev = client.get(f"/api/library/files/{r.json()['id']}/preview", cookies=cookies)
        self.assertEqual(prev.status_code, 200)
        self.assertTrue(prev.headers["content-type"].startswith("image/png"))
        self.assertEqual(prev.headers.get("x-content-type-options"), "nosniff")

    def test_cross_origin_write_rejected(self):
        cookies = support.auth_cookies(_make_admin())
        r = client.post(
            "/api/admin/library/upload",
            data={},
            files={"file": ("x.txt", io.BytesIO(b"hi"), "text/plain")},
            cookies=cookies,
            headers={"origin": "https://evil.example"},
        )
        self.assertEqual(r.status_code, 403, r.text)
        # 合法来源放行
        from app.config import settings

        ok = client.post(
            "/api/admin/library/upload",
            data={},
            files={"file": ("y.txt", io.BytesIO(b"hi"), "text/plain")},
            cookies=cookies,
            headers={"origin": settings.frontend_url},
        )
        self.assertEqual(ok.status_code, 201, ok.text)

    def test_legacy_write_endpoints_gone(self):
        cookies = support.auth_cookies(_make_admin())
        r = client.post("/api/admin/articles", json={"title": "旧接口"}, cookies=cookies)
        self.assertEqual(r.status_code, 410, r.text)
        r2 = client.post("/api/admin/notes/sections", json={"title": "旧"}, cookies=cookies)
        self.assertEqual(r2.status_code, 410, r2.text)


class PrivateFileLeakTest(unittest.TestCase):
    def test_public_note_cannot_leak_private_library_file(self):
        cookies = support.auth_cookies(_make_admin())
        up = client.post(
            "/api/admin/library/upload",
            data={"is_public": "false"},
            files={"file": ("私人.pdf", io.BytesIO(b"%PDF-1.4 fake"), "application/pdf")},
            cookies=cookies,
        )
        self.assertEqual(up.status_code, 201, up.text)
        lib_id = up.json()["id"]
        note = client.post(
            "/api/admin/knowledge",
            json={
                "title": "公开笔记",
                "content": "正文",
                "is_public": True,
                "library_file_id": lib_id,
            },
            cookies=cookies,
        )
        self.assertEqual(note.status_code, 201, note.text)
        note_id = note.json()["id"]
        # 访客能看公开笔记本身，但不能借此读到私人资料文件
        self.assertEqual(client.get(f"/api/knowledge/{note_id}").status_code, 200)
        self.assertEqual(client.get(f"/api/knowledge/{note_id}/file").status_code, 404)
        # 管理员可以
        self.assertEqual(
            client.get(f"/api/knowledge/{note_id}/file", cookies=cookies).status_code, 200
        )

    def test_permanent_delete_cannot_escape_library_root(self):
        import tempfile
        from pathlib import Path

        # 项目外临时文件，模拟被污染的 storage_path
        outside = Path(tempfile.mkdtemp(prefix="chl_outside_")) / "victim.txt"
        outside.write_text("do not delete", encoding="utf-8")
        db = SessionLocal()
        try:
            rec = LibraryFile(
                kind="file",
                original_name="victim.txt",
                stored_name="victim",
                storage_path=str(outside),
                ext="txt",
                size=9,
                is_deleted=True,
            )
            db.add(rec)
            db.commit()
            db.refresh(rec)
            rec_id = rec.id
        finally:
            db.close()
        cookies = support.auth_cookies(_make_admin())
        r = client.delete(f"/api/admin/library/files/{rec_id}/permanent", cookies=cookies)
        self.assertEqual(r.status_code, 204, r.text)
        self.assertTrue(outside.exists(), "资料库根目录外的文件不能被删除")
        outside.unlink(missing_ok=True)


class MigrationTombstoneTest(unittest.TestCase):
    def test_deleted_migrated_note_not_resurrected(self):
        db = SessionLocal()
        try:
            art = Article(
                title="墓碑测试文章",
                summary="",
                content="内容",
                category="测试",
                tags=[],
                status="published",
            )
            db.add(art)
            db.commit()
            db.refresh(art)
            art_id = art.id
        finally:
            db.close()

        run_v170_migrations()
        db = SessionLocal()
        try:
            note = (
                db.query(KnowledgeNote)
                .filter(KnowledgeNote.source == "article", KnowledgeNote.legacy_id == art_id)
                .first()
            )
            self.assertIsNotNone(note)
            self.assertTrue(note.is_public)  # 公开文章迁移后仍公开
            db.delete(note)
            db.commit()
        finally:
            db.close()

        # 再次执行迁移：用户删掉的迁移笔记不能被重新生成
        run_v170_migrations()
        db = SessionLocal()
        try:
            again = (
                db.query(KnowledgeNote)
                .filter(KnowledgeNote.source == "article", KnowledgeNote.legacy_id == art_id)
                .first()
            )
            self.assertIsNone(again, "已删除的迁移笔记不应复活")
            db.query(Article).filter(Article.id == art_id).delete()
            db.commit()
        finally:
            db.close()


class AiPricingTest(unittest.TestCase):
    def test_peak_and_tiered_pricing(self):
        from datetime import datetime, timezone

        from app.services import ai_client

        off = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)   # 周三非高峰
        peak = datetime(2026, 12, 2, 2, 0, tzinfo=timezone.utc)   # 周三高峰
        weekend = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)  # 周六
        self.assertFalse(ai_client.is_peak(off))
        self.assertTrue(ai_client.is_peak(peak))
        self.assertFalse(ai_client.is_peak(weekend))

        # 1M 输入全部缓存命中 + 1M 输出，flash 非高峰 = 0.003 + 0.6
        self.assertAlmostEqual(
            ai_client.estimate_cost_usd(1_000_000, 1_000_000, 1_000_000, "deepseek-flash", off),
            0.603,
            places=6,
        )
        # 高峰 ×2
        self.assertAlmostEqual(
            ai_client.estimate_cost_usd(1_000_000, 1_000_000, 1_000_000, "deepseek-flash", peak),
            1.206,
            places=6,
        )
        # 缓存未命中按未命中单价
        self.assertAlmostEqual(
            ai_client.estimate_cost_usd(1_000_000, 0, 0, "deepseek-flash", off),
            0.15,
            places=6,
        )
        # 未知模型按 flash 估算并标记
        self.assertFalse(ai_client.is_known_model("some-custom-model"))

    def test_thinking_flag_passed_through(self):
        import app.routers.ai as ai_mod

        seen = {}

        async def fake_stream(messages, max_tokens, timeout, thinking=None):
            seen["thinking"] = thinking
            yield "delta", "好"

        orig_conf = ai_mod.ai_client.is_configured
        orig_stream = ai_mod.ai_client.stream_chat
        ai_mod.ai_client.is_configured = lambda: True
        ai_mod.ai_client.stream_chat = fake_stream
        try:
            cookies = support.auth_cookies(_make_admin())
            r = client.post(
                "/api/admin/ai/chat",
                json={"message": "思考开关测试", "thinking": True},
                cookies=cookies,
            )
            self.assertEqual(r.status_code, 200, r.text)
        finally:
            ai_mod.ai_client.is_configured = orig_conf
            ai_mod.ai_client.stream_chat = orig_stream
        self.assertIs(seen.get("thinking"), True)


if __name__ == "__main__":
    unittest.main()
