"""v1.8.0 自主知识库 Agent 回归测试。

全部使用临时 SQLite、虚拟资料与 Mock LLM（不消耗真实 DeepSeek 额度）。
覆盖：自动摄取流水线、去重、分类复用、全文检索、后台队列/重试、预算暂停、
Agent 工具调用与来源引用、权限隔离、隐私边界、语义检索诚实状态。
"""
import asyncio
import json
import unittest
import uuid
from datetime import timedelta

from tests.v180 import support  # noqa: F401  必须在导入 app 之前

from fastapi.testclient import TestClient

from app.main import app
from app.config import settings
from app.database import SessionLocal
from app.auth import create_access_token
from app.models import (
    AiConversation,
    AiMessage,
    AiUsageLog,
    KnowledgeNote,
    LibraryFile,
    LibraryFolder,
    User,
    utcnow,
)
from app.kb_models import (
    AgentRun,
    AiBudgetReservation,
    AppSetting,
    Document,
    DocumentChunk,
    DocumentEmbedding,
    IngestJob,
    KnowledgeCategory,
    KnowledgePoint,
)
from app.services import (
    access,
    agent,
    agent_tools,
    budget,
    embeddings,
    indexing,
    ingest,
    llm,
    parsing,
    retrieval,
)

client = TestClient(app)

KEEP = {}


class MockLLM:
    """按系统提示区分「分类 / 摘要 / Agent」三类请求的假模型。"""

    def __init__(self):
        self.calls = 0
        self.agent_calls = 0

    async def __call__(self, messages, tools=None, max_tokens=None, timeout=None,
                       thinking=False, temperature=0.3):
        self.calls += 1
        system = (messages[0].get("content") or "") if messages else ""
        if "知识整理助手" in system:
            return llm.LLMResult(
                content=json.dumps(
                    {"path": ["计算机", "Python"], "tags": ["Python", "面向对象"]},
                    ensure_ascii=False,
                ),
                usage={"prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50},
            )
        if "学习资料整理助手" in system:
            payload = {
                "title": "Python 面向对象笔记",
                "summary": "介绍类与对象的基础概念。",
                "tags": ["Python", "面向对象"],
                "keypoints": [
                    {"title": "类与对象", "content": "类是对象的模板。", "source_ref": "第 1 页"}
                ],
                "note_markdown": "# Python 面向对象\n\n类是对象的模板。",
            }
            return llm.LLMResult(
                content=json.dumps(payload, ensure_ascii=False),
                usage={"prompt_tokens": 80, "completion_tokens": 40, "total_tokens": 120},
            )
        if tools:
            self.agent_calls += 1
            used_tool = any(m.get("role") == "tool" for m in messages)
            if not used_tool:
                return llm.LLMResult(
                    content="",
                    tool_calls=[
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "search_knowledge",
                                "arguments": json.dumps({"query": "面向对象"}, ensure_ascii=False),
                            },
                        }
                    ],
                    usage={"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
                )
            return llm.LLMResult(
                content="根据资料，面向对象包含类与对象。",
                usage={"prompt_tokens": 120, "completion_tokens": 20, "total_tokens": 140},
            )
        return llm.LLMResult(content="[]", usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7})


MOCK = MockLLM()


def setUpModule():
    KEEP.update(
        ai_enabled=settings.ai_enabled,
        key=settings.deepseek_api_key,
        expansion=settings.agent_query_expansion,
        token_limit=settings.ai_daily_token_limit,
        budget=settings.ai_daily_budget_usd,
    )
    settings.ai_enabled = True
    settings.deepseek_api_key = "test-key-not-real"
    settings.agent_query_expansion = False  # 测试不额外调用查询扩展
    settings.ai_daily_token_limit = 10_000_000
    settings.ai_daily_budget_usd = 100.0
    llm.set_mock(MOCK)


def tearDownModule():
    llm.clear_mock()
    settings.ai_enabled = KEEP["ai_enabled"]
    settings.deepseek_api_key = KEEP["key"]
    settings.agent_query_expansion = KEEP["expansion"]
    settings.ai_daily_token_limit = KEEP["token_limit"]
    settings.ai_daily_budget_usd = KEEP["budget"]


def _admin():
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == "v180_admin").first()
        if user is None:
            user = User(username="v180_admin", is_admin=True, password_hash="x")
            db.add(user)
            db.commit()
            db.refresh(user)
        return user.id, create_access_token(user)
    finally:
        db.close()


def _reader():
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == "v180_reader").first()
        if user is None:
            user = User(username="v180_reader", is_admin=False, password_hash="x")
            db.add(user)
            db.commit()
            db.refresh(user)
        return create_access_token(user)
    finally:
        db.close()


def _upload(name: str, content: bytes, folder_id=None):
    _, token = _admin()
    data = {}
    if folder_id is not None:
        data["folder_id"] = str(folder_id)
    resp = client.post(
        "/api/admin/library/upload",
        cookies=support.auth_cookies(token),
        files={"file": (name, content, "text/markdown")},
        data=data,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _process(file_id: int):
    db = SessionLocal()
    try:
        job = ingest.enqueue_library_file(db, file_id, triggered_by="manual")
        db.commit()
        job_id = job.id
    finally:
        db.close()
    status = ingest.process_job(job_id)
    return status, job_id


def _processed_doc(content: str | None = None) -> tuple[int, int]:
    """上传并处理一份唯一的 Markdown 资料，返回 (file_id, document_id)。"""
    marker = uuid.uuid4().hex[:8]
    body = (content or "面向对象编程介绍。类是对象的模板，对象是类的实例。") + f"\n\n标记 {marker}"
    rec = _upload(f"笔记_{marker}.md", body.encode("utf-8"))
    status, _job = _process(rec["id"])
    assert status == "completed", status
    db = SessionLocal()
    try:
        doc = (
            db.query(Document)
            .filter(Document.library_file_id == rec["id"])
            .order_by(Document.id.desc())
            .first()
        )
        assert doc is not None
        return rec["id"], doc.id
    finally:
        db.close()


class PipelineTest(unittest.TestCase):
    def test_01_pipeline_creates_document_chunks_note_category(self):
        before = MOCK.calls
        file_id, doc_id = _processed_doc()
        self.assertGreater(MOCK.calls, before)
        db = SessionLocal()
        try:
            doc = db.get(Document, doc_id)
            self.assertEqual(doc.parse_status, "ok")
            self.assertIn("面向对象", doc.full_text)
            chunks = db.query(DocumentChunk).filter(DocumentChunk.document_id == doc_id).all()
            self.assertGreaterEqual(len(chunks), 1)
            note = (
                db.query(KnowledgeNote)
                .filter(KnowledgeNote.source == "ai_ingest",
                        KnowledgeNote.library_file_id == file_id)
                .first()
            )
            self.assertIsNotNone(note)
            self.assertFalse(note.is_public)
            self.assertEqual(note.title, "Python 面向对象笔记")
            cat = db.get(KnowledgeCategory, doc.category_id)
            self.assertIsNotNone(cat)
            self.assertEqual(ingest.category_path_of(db, cat.id), ["计算机", "Python"])
            self.assertGreaterEqual(
                db.query(KnowledgePoint).filter(KnowledgePoint.document_id == doc_id).count(), 1
            )
        finally:
            db.close()

    def test_02_fts_chinese_search_hits(self):
        _file_id, doc_id = _processed_doc("深度学习的反向传播算法用于训练神经网络。")
        db = SessionLocal()
        try:
            hits = indexing.search_chunks(db, "反向传播", limit=5)
            self.assertTrue(hits)
            self.assertTrue(any(h["document_id"] == doc_id for h in hits))
            # 无空格连续中文短语也能命中
            hits2 = indexing.search_chunks(db, "神经网络", limit=5)
            self.assertTrue(any(h["document_id"] == doc_id for h in hits2))
        finally:
            db.close()

    def test_03_duplicate_content_no_extra_ai(self):
        content = "重复资料去重测试：线性代数的矩阵乘法。" + uuid.uuid4().hex[:6]
        file1 = _upload("dup_a.md", content.encode())
        status1, _ = _process(file1["id"])
        self.assertEqual(status1, "completed")
        calls_after_first = MOCK.calls

        file2 = _upload("dup_b.md", content.encode())
        status2, job2 = _process(file2["id"])
        self.assertEqual(status2, "completed")
        self.assertEqual(MOCK.calls, calls_after_first, "重复内容不应再次调用 AI")
        db = SessionLocal()
        try:
            job = db.get(IngestJob, job2)
            self.assertIn("相同内容", job.error)
            # 只保留一份 AI 整理笔记
            notes = (
                db.query(KnowledgeNote)
                .filter(KnowledgeNote.source == "ai_ingest",
                        KnowledgeNote.library_file_id.in_([file1["id"], file2["id"]]))
                .count()
            )
            self.assertEqual(notes, 1)
        finally:
            db.close()

    def test_04_category_reuse_not_duplicated(self):
        db = SessionLocal()
        try:
            a = ingest.resolve_category_path(db, ["数学", "高等数学", "微积分"])
            b = ingest.resolve_category_path(db, ["数学", "高等数学", "微积分"])
            db.commit()
            self.assertEqual(a.id, b.id)
            count = (
                db.query(KnowledgeCategory)
                .filter(KnowledgeCategory.name == "微积分")
                .count()
            )
            self.assertEqual(count, 1)
        finally:
            db.close()

    def test_06_cross_document_retrieval(self):
        _f1, d1 = _processed_doc("面向对象编程：类与对象的基本概念。")
        _f2, d2 = _processed_doc("面向对象设计：继承与多态的应用。")
        db = SessionLocal()
        try:
            hits = retrieval.search(db, "面向对象", limit=10, expand=False)
            doc_ids = {h["document_id"] for h in hits}
            self.assertIn(d1, doc_ids)
            self.assertIn(d2, doc_ids)
        finally:
            db.close()

    def test_07_query_expansion_finds_synonym(self):
        _f, doc_id = _processed_doc("继承机制：子类复用父类的属性与方法。")

        async def expand_mock(messages, **kwargs):
            system = (messages[0].get("content") or "") if messages else ""
            if "检索助手" in system:
                return llm.LLMResult(
                    content='["继承"]',
                    usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                )
            return await MOCK(messages, **kwargs)

        old = settings.agent_query_expansion
        settings.agent_query_expansion = True
        llm.set_mock(expand_mock)
        try:
            db = SessionLocal()
            try:
                # 查询本身不含原文关键词，靠 AI 查询扩展补充同义词后命中
                hits = retrieval.search(db, "父子类复用关系", limit=8)
                self.assertTrue(any(h["document_id"] == doc_id for h in hits))
            finally:
                db.close()
        finally:
            llm.set_mock(MOCK)
            settings.agent_query_expansion = old

    def test_05_delete_file_purges_index(self):
        file_id, doc_id = _processed_doc("待删除资料的检索内容：傅里叶变换。")
        _, token = _admin()
        resp = client.delete(
            f"/api/admin/library/files/{file_id}", cookies=support.auth_cookies(token)
        )
        self.assertEqual(resp.status_code, 204)
        db = SessionLocal()
        try:
            self.assertIsNone(db.get(Document, doc_id))
            self.assertEqual(
                db.query(DocumentChunk).filter(DocumentChunk.document_id == doc_id).count(), 0
            )
        finally:
            db.close()


class QueueTest(unittest.TestCase):
    def _job(self, db, status="queued", next_run_at=None):
        job = IngestJob(
            source_kind="text",
            status=status,
            stage="parse",
            next_run_at=next_run_at or utcnow(),
        )
        db.add(job)
        db.commit()
        db.refresh(job)
        return job

    def test_claim_is_exclusive(self):
        db = SessionLocal()
        try:
            j = self._job(db)
            claimed = ingest.claim_next_job(db, "w1")
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed.id, j.id)
            self.assertEqual(claimed.status, "processing")
            second = ingest.claim_next_job(db, "w2")
            self.assertTrue(second is None or second.id != j.id)
        finally:
            db.close()

    def test_stale_job_requeued(self):
        db = SessionLocal()
        try:
            j = self._job(db, status="processing")
            j.locked_until = utcnow() - timedelta(seconds=5)
            db.commit()
            n = ingest.requeue_stale_jobs(db)
            self.assertGreaterEqual(n, 1)
            db.refresh(j)
            self.assertEqual(j.status, "queued")
        finally:
            db.close()

    def test_retry_backoff_and_max(self):
        db = SessionLocal()
        try:
            j = IngestJob(source_kind="text", status="processing", stage="parse",
                          attempts=0, max_attempts=2)
            db.add(j)
            db.commit()
            self.assertEqual(ingest.schedule_retry(db, j.id), "queued")
            db.refresh(j)
            self.assertEqual(j.attempts, 1)
            self.assertGreater(j.next_run_at, utcnow())
            j.status = "processing"
            db.commit()
            self.assertEqual(ingest.schedule_retry(db, j.id), "failed")
            db.refresh(j)
            self.assertEqual(j.status, "failed")
        finally:
            db.close()

    def test_resume_after_parse_crash_does_not_self_dedup(self):
        """解析已提交、stage 未推进就崩溃：重试应继续整理，而不是把自己当重复跳过。"""
        rec = _upload(f"恢复_{uuid.uuid4().hex[:6]}.md", "断点恢复测试：二叉树遍历。".encode())
        status, job_id = _process(rec["id"])
        self.assertEqual(status, "completed")
        db = SessionLocal()
        try:
            job = db.get(IngestJob, job_id)
            doc_id = job.result_document_id
            # 模拟崩溃点：删除 AI 整理笔记与知识点，把任务退回 parse 阶段
            db.query(KnowledgeNote).filter(
                KnowledgeNote.source == "ai_ingest",
                KnowledgeNote.library_file_id == rec["id"],
            ).delete()
            db.query(KnowledgePoint).filter(KnowledgePoint.document_id == doc_id).delete()
            job.status = "queued"
            job.stage = "parse"
            job.attempts = 0
            job.next_run_at = utcnow()
            db.commit()
        finally:
            db.close()

        status2 = ingest.process_job(job_id)
        self.assertEqual(status2, "completed")
        db = SessionLocal()
        try:
            job = db.get(IngestJob, job_id)
            self.assertEqual(job.result_document_id, doc_id)  # 没有重复解析
            notes = (
                db.query(KnowledgeNote)
                .filter(KnowledgeNote.source == "ai_ingest",
                        KnowledgeNote.library_file_id == rec["id"])
                .count()
            )
            self.assertEqual(notes, 1)  # 整理继续执行并只生成一份笔记
            self.assertGreater(
                db.query(Document).filter(Document.library_file_id == rec["id"]).count(), 0
            )
        finally:
            db.close()

    def test_worker_claims_and_processes(self):
        # 清掉前面测试遗留的排队 / 处理中任务，确保 Worker 领到的就是本用例的任务
        db = SessionLocal()
        try:
            for j in db.query(IngestJob).filter(
                IngestJob.status.in_(["queued", "processing"])
            ).all():
                j.status = "cancelled"
            db.commit()
        finally:
            db.close()

        rec = _upload(f"Worker_{uuid.uuid4().hex[:6]}.md", "Worker 独立进程测试：栈与队列。".encode())
        db = SessionLocal()
        try:
            job = ingest.enqueue_library_file(db, rec["id"], triggered_by="manual")
            db.commit()
            job_id = job.id
        finally:
            db.close()

        from app import worker

        status = worker.run_once("unit-worker")
        self.assertEqual(status, "completed")
        db = SessionLocal()
        try:
            job = db.get(IngestJob, job_id)
            self.assertEqual(job.status, "completed")
            self.assertEqual(job.worker_id, "unit-worker")
        finally:
            db.close()

    def test_budget_pause_keeps_document(self):
        db = SessionLocal()
        try:
            db.add(AiUsageLog(user_id=1, total_tokens=99, estimated_cost=0.0, kind="test"))
            db.commit()
        finally:
            db.close()
        old = settings.ai_daily_token_limit
        settings.ai_daily_token_limit = 10
        try:
            rec = _upload(f"预算_{uuid.uuid4().hex[:6]}.md", "预算暂停测试内容。".encode())
            status, job_id = _process(rec["id"])
            self.assertEqual(status, "paused")
            db = SessionLocal()
            try:
                job = db.get(IngestJob, job_id)
                self.assertIn("预算", job.error)
                # 解析与索引已完成，资料未丢
                doc = db.query(Document).filter(
                    Document.library_file_id == rec["id"]).first()
                self.assertIsNotNone(doc)
                self.assertGreater(db.query(DocumentChunk).filter(
                    DocumentChunk.document_id == doc.id).count(), 0)
            finally:
                db.close()
        finally:
            settings.ai_daily_token_limit = old

    def test_ai_unconfigured_pauses(self):
        old_enabled, old_key = settings.ai_enabled, settings.deepseek_api_key
        settings.ai_enabled = False
        settings.deepseek_api_key = ""
        try:
            rec = _upload(f"未配置_{uuid.uuid4().hex[:6]}.md", "AI 未配置时暂停。".encode())
            status, job_id = _process(rec["id"])
            self.assertEqual(status, "paused")
            db = SessionLocal()
            try:
                self.assertIn("未配置", db.get(IngestJob, job_id).error)
            finally:
                db.close()
        finally:
            settings.ai_enabled = old_enabled
            settings.deepseek_api_key = old_key


    def test_doc_token_budget_pauses(self):
        """单份资料预算：超过 INGEST_DOC_TOKEN_BUDGET 即暂停，已解析内容不丢。"""
        old = settings.ingest_doc_token_budget
        settings.ingest_doc_token_budget = 1
        try:
            rec = _upload(f"单份预算_{uuid.uuid4().hex[:6]}.md", "单份预算测试内容。".encode())
            status, job_id = _process(rec["id"])
            self.assertEqual(status, "paused")
            db = SessionLocal()
            try:
                job = db.get(IngestJob, job_id)
                self.assertIn("单份处理预算", job.error)
                doc = db.query(Document).filter(
                    Document.library_file_id == rec["id"]).first()
                self.assertIsNotNone(doc)
                self.assertGreater(db.query(DocumentChunk).filter(
                    DocumentChunk.document_id == doc.id).count(), 0)
            finally:
                db.close()
        finally:
            settings.ingest_doc_token_budget = old

    def test_same_host_restart_requeue(self):
        """容器重启（同主机名）遗留 processing 任务立即回队；其他主机不受影响。"""
        db = SessionLocal()
        try:
            mine = self._job(db, status="processing")
            mine.worker_id = "testhost-xyz:111"
            mine.locked_until = utcnow() + timedelta(hours=1)
            other = self._job(db, status="processing")
            other.worker_id = "otherhost-abc:222"
            other.locked_until = utcnow() + timedelta(hours=1)
            db.commit()
            ingest.requeue_stale_jobs(db, same_host="testhost-xyz")
            db.refresh(mine)
            db.refresh(other)
            self.assertEqual(mine.status, "queued")
            self.assertEqual(other.status, "processing")
            # 清理，避免影响 Worker 用例
            other.status = "cancelled"
            db.commit()
        finally:
            db.close()


class AutoIngestTest(unittest.TestCase):
    def tearDown(self):
        db = SessionLocal()
        try:
            ingest.set_auto_ingest(db, False)
            db.commit()
        finally:
            db.close()

    def test_auto_enqueue_on_upload(self):
        db = SessionLocal()
        ingest.set_auto_ingest(db, True)
        db.commit()
        db.close()
        rec = _upload(f"自动_{uuid.uuid4().hex[:6]}.md", "自动入队测试。".encode())
        db = SessionLocal()
        try:
            job = db.query(IngestJob).filter(IngestJob.library_file_id == rec["id"]).first()
            self.assertIsNotNone(job)
            self.assertEqual(job.status, "queued")
            # 清理，避免 Worker 在测试中真的处理
            job.status = "cancelled"
            db.commit()
        finally:
            db.close()

    def test_five_files_auto_pipeline(self):
        """验收 A：一次上传 5 份资料、不输入任何整理指令，自动完成分类 / 笔记 / 索引。"""
        db = SessionLocal()
        ingest.set_auto_ingest(db, True)
        db.commit()
        db.close()
        ids = []
        for i in range(5):
            rec = _upload(
                f"批量_{i}_{uuid.uuid4().hex[:6]}.md",
                f"第 {i} 份虚拟资料：主题内容 {uuid.uuid4().hex}".encode(),
            )
            ids.append(rec["id"])
        db = SessionLocal()
        try:
            jobs = (
                db.query(IngestJob)
                .filter(IngestJob.library_file_id.in_(ids))
                .all()
            )
            self.assertEqual(len(jobs), 5)
            job_ids = [j.id for j in jobs]
        finally:
            db.close()
        for jid in job_ids:
            self.assertEqual(ingest.process_job(jid), "completed")
        db = SessionLocal()
        try:
            self.assertEqual(
                db.query(Document).filter(Document.library_file_id.in_(ids)).count(), 5
            )
            self.assertEqual(
                db.query(KnowledgeNote)
                .filter(
                    KnowledgeNote.source == "ai_ingest",
                    KnowledgeNote.library_file_id.in_(ids),
                )
                .count(),
                5,
            )
            self.assertGreaterEqual(db.query(KnowledgeCategory).count(), 1)
            hits = indexing.search_chunks(db, "虚拟资料", limit=5)
            self.assertGreaterEqual(len(hits), 1)
        finally:
            db.close()

    def test_excluded_file_not_enqueued(self):
        rec = _upload(f"排除_{uuid.uuid4().hex[:6]}.md", "禁止 AI 的文件。".encode())
        db = SessionLocal()
        try:
            ingest.set_auto_ingest(db, True)
            file = db.get(LibraryFile, rec["id"])
            file.ai_excluded = True
            db.commit()
            self.assertIsNone(ingest.maybe_auto_enqueue(db, file))
            self.assertEqual(
                db.query(IngestJob).filter(IngestJob.library_file_id == file.id).count(), 0
            )
        finally:
            db.close()


class LegacyIndexTest(unittest.TestCase):
    def test_legacy_note_indexed_without_duplicate_note(self):
        db = SessionLocal()
        try:
            note = KnowledgeNote(
                title=f"历史笔记{uuid.uuid4().hex[:6]}",
                content="线性代数：矩阵乘法与向量空间的基础。",
                source="article",
                is_public=True,
            )
            db.add(note)
            db.commit()
            note_id = note.id
            before_ai = db.query(KnowledgeNote).filter(
                KnowledgeNote.source == "ai_ingest"
            ).count()
            preview = ingest.estimate_batch(db)
            self.assertGreaterEqual(preview["pending_legacy"], 1)
            job = ingest.enqueue_legacy_note(db, note_id, triggered_by="manual")
            db.commit()
            self.assertIsNotNone(job)
            job_id = job.id
        finally:
            db.close()

        status = ingest.process_job(job_id)
        self.assertEqual(status, "completed")
        db = SessionLocal()
        try:
            doc = (
                db.query(Document)
                .filter(Document.source_kind == "knowledge_note",
                        Document.source_id == note_id)
                .first()
            )
            self.assertIsNotNone(doc)
            self.assertEqual(doc.library_file_id, None)
            self.assertTrue(doc.index_version)
            hits = indexing.search_chunks(db, "矩阵乘法", limit=5)
            self.assertTrue(any(h["document_id"] == doc.id for h in hits))
            after_ai = db.query(KnowledgeNote).filter(
                KnowledgeNote.source == "ai_ingest"
            ).count()
            self.assertEqual(after_ai, before_ai, "历史笔记只建索引，不额外生成 AI 笔记")
        finally:
            db.close()


class AgentTest(unittest.TestCase):
    def test_tool_loop_with_citations(self):
        _file_id, doc_id = _processed_doc("面向对象编程：类、对象、封装、继承、多态。")
        db = SessionLocal()
        try:
            admin = db.query(User).filter(User.username == "v180_admin").first()
            before_agent = MOCK.agent_calls
            result = asyncio.run(
                agent.run_agent(db, admin, "面向对象是什么？", thinking=False)
            )
            self.assertGreater(MOCK.agent_calls, before_agent)
            self.assertTrue(result["answer"])
            self.assertEqual(result["steps"], 1)
            self.assertTrue(result["tool_calls"])
            self.assertTrue(result["citations"])
            doc_ids = {c["document_id"] for c in result["citations"]}
            self.assertIn(doc_id, doc_ids)
            run = db.get(AgentRun, result["run_id"])
            self.assertEqual(run.status, "completed")
            self.assertGreater(run.total_tokens, 0)
            usage = db.query(AiUsageLog).filter(AiUsageLog.kind == "agent").count()
            self.assertGreaterEqual(usage, 1)
        finally:
            db.close()

    def test_create_note_tool_private(self):
        db = SessionLocal()
        try:
            result, ok = agent_tools.execute_tool(
                db,
                "create_knowledge_note",
                {"title": "Agent 生成笔记", "content": "内容", "tags": ["AI"]},
            )
            self.assertTrue(ok)
            note = db.get(KnowledgeNote, result["note_id"])
            self.assertFalse(note.is_public)
            self.assertEqual(note.source, "ai_agent")
        finally:
            db.close()

    def test_tool_argument_validation(self):
        db = SessionLocal()
        try:
            _res, ok = agent_tools.execute_tool(db, "read_document_chunks", {"document_id": "abc"})
            self.assertFalse(ok)
            _res, ok2 = agent_tools.execute_tool(db, "no_such_tool", {})
            self.assertFalse(ok2)
        finally:
            db.close()

    def test_job_control_endpoints(self):
        _, token = _admin()
        db = SessionLocal()
        try:
            job = IngestJob(source_kind="text", status="paused", stage="parse")
            db.add(job)
            db.commit()
            job_id = job.id
        finally:
            db.close()
        cookies = support.auth_cookies(token)
        r = client.post(f"/api/admin/agent/jobs/{job_id}/retry", cookies=cookies)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "queued")
        r = client.post(f"/api/admin/agent/jobs/{job_id}/pause", cookies=cookies)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "paused")
        r = client.post(f"/api/admin/agent/jobs/{job_id}/cancel", cookies=cookies)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "cancelled")

    def test_endpoints_permissions(self):
        _, admin_token = _admin()
        reader_token = _reader()
        self.assertEqual(client.get("/api/admin/agent/status").status_code, 401)
        self.assertEqual(
            client.get("/api/admin/agent/status",
                       cookies=support.auth_cookies(reader_token)).status_code, 403
        )
        resp = client.get("/api/admin/agent/status",
                          cookies=support.auth_cookies(admin_token))
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("semantic", data)
        self.assertFalse(data["semantic"]["available"])
        self.assertIn("未启用", data["semantic"]["reason"])

    def test_ask_endpoint_and_unconfigured(self):
        _, admin_token = _admin()
        _processed_doc("面向对象与类的区别。")
        resp = client.post(
            "/api/admin/agent/ask",
            cookies=support.auth_cookies(admin_token),
            json={"question": "面向对象是什么", "thinking": False},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["answer"])

        old_enabled, old_key = settings.ai_enabled, settings.deepseek_api_key
        settings.ai_enabled = False
        settings.deepseek_api_key = ""
        try:
            resp2 = client.post(
                "/api/admin/agent/ask",
                cookies=support.auth_cookies(admin_token),
                json={"question": "测试"},
            )
            self.assertEqual(resp2.status_code, 503)
            # 未配置不影响状态接口与其它功能
            self.assertEqual(
                client.get("/api/health").status_code, 200
            )
        finally:
            settings.ai_enabled = old_enabled
            settings.deepseek_api_key = old_key


class EmbeddingHonestyTest(unittest.TestCase):
    def test_semantic_disabled_is_honest(self):
        st = embeddings.status()
        self.assertFalse(st["available"])
        self.assertIn("未启用", st["reason"])
        db = SessionLocal()
        try:
            self.assertEqual(embeddings.search(db, "任意查询"), [])
        finally:
            db.close()


class ParsingTest(unittest.TestCase):
    def test_markdown_and_unsupported(self):
        import tempfile
        from pathlib import Path

        tmp = Path(tempfile.mkdtemp(prefix="v180_parse_"))
        md = tmp / "a.md"
        md.write_text("# 标题\n\n内容", encoding="utf-8")
        res = parsing.parse_file(md, "md")
        self.assertEqual(res.status, "ok")
        self.assertIn("标题", res.text)

        svg = tmp / "b.svg"
        svg.write_text("<svg></svg>", encoding="utf-8")
        res2 = parsing.parse_file(svg, "svg")
        self.assertEqual(res2.status, "unsupported")
        self.assertIn("不支持", res2.note or "不支持")

        png = tmp / "c.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
        res3 = parsing.parse_file(png, "png")
        self.assertEqual(res3.status, "unsupported")
        self.assertIn("OCR", res3.note)

    def test_cjk_normalization(self):
        self.assertEqual(indexing.normalize_fts("知识库"), "知 识 库")
        self.assertIn('"知 识"', indexing.fts_query("知识"))


class PasteTextTest(unittest.TestCase):
    """直接粘贴文字到资料库：落成 .txt，可被解析 / 索引 / 检索。"""

    def test_paste_text_created_and_indexed(self):
        _, token = _admin()
        resp = client.post(
            "/api/admin/library/text",
            cookies=support.auth_cookies(token),
            json={"title": "传感器摘录", "content": "粘贴文字测试：传感器读数需要校准。"},
        )
        self.assertEqual(resp.status_code, 201, resp.text)
        rec = resp.json()
        self.assertEqual(rec["ext"], "txt")
        self.assertEqual(rec["kind"], "file")
        # 文件真实落盘
        db = SessionLocal()
        try:
            row = db.get(LibraryFile, rec["id"])
            from pathlib import Path

            self.assertTrue(Path(row.storage_path).is_file())
            self.assertIn("传感器读数", Path(row.storage_path).read_text(encoding="utf-8"))
        finally:
            db.close()
        # 走同一套整理管线，完成后可被全文检索命中
        status, _job = _process(rec["id"])
        self.assertEqual(status, "completed")
        db = SessionLocal()
        try:
            hits = indexing.search_chunks(db, "传感器", limit=5)
            self.assertTrue(any(h["text"].find("传感器") >= 0 for h in hits))
        finally:
            db.close()

    def test_paste_requires_admin_and_content(self):
        reader = _reader()
        resp = client.post(
            "/api/admin/library/text",
            cookies=support.auth_cookies(reader),
            json={"title": "x", "content": "y"},
        )
        self.assertIn(resp.status_code, (401, 403))
        _, token = _admin()
        empty = client.post(
            "/api/admin/library/text",
            cookies=support.auth_cookies(token),
            json={"title": "空", "content": "   "},
        )
        self.assertEqual(empty.status_code, 400)


class CrossProcessBudgetTest(unittest.TestCase):
    """v1.8.0 收口：API 与 Worker 是独立进程，预算预留必须持久化共享。"""

    def _clean(self):
        db = SessionLocal()
        try:
            db.query(AiBudgetReservation).delete()
            db.commit()
        finally:
            db.close()

    def _clean_quota(self):
        db = SessionLocal()
        try:
            db.query(AppSetting).filter(
                AppSetting.key.in_(list(budget._QUOTA_KEYS))
            ).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()

    def test_reservation_shared_across_sessions_and_denies_over_limit(self):
        db = SessionLocal()
        try:
            self._clean()
            used = budget.snapshot(db)["used_tokens"]
            old_limit, old_budget = settings.ai_daily_token_limit, settings.ai_daily_budget_usd
            settings.ai_daily_token_limit = used + 1000
            settings.ai_daily_budget_usd = 0  # 关闭费用检查，单测 token 维度
            s1, s2 = SessionLocal(), SessionLocal()
            try:
                rid, reason = budget.reserve(s1, owner="api", tokens=700, cost=0.0)
                self.assertIsNotNone(rid, reason)
                # 另一个独立会话（模拟另一个进程）能看到这条预留
                snap = budget.snapshot(s2)
                self.assertGreaterEqual(snap["reserved_tokens"], 700)
                self.assertGreaterEqual(snap["active_reservations"], 1)
                # 已用 0 + 预留 700 + 本次 400 > 1000 → 必须拒绝
                rid2, reason2 = budget.reserve(s2, owner="worker", tokens=400, cost=0.0)
                self.assertIsNone(rid2)
                self.assertIn("预算", reason2)
                budget.release(s1, rid)
                rid3, _ = budget.reserve(s2, owner="worker", tokens=400, cost=0.0)
                self.assertIsNotNone(rid3)
                budget.release(s2, rid3)
            finally:
                s1.close()
                s2.close()
                settings.ai_daily_token_limit = old_limit
                settings.ai_daily_budget_usd = old_budget
                self._clean()
        finally:
            db.close()

    def test_db_quota_overrides_config(self):
        """管理员在后台改的额度存到 app_settings，运行时优先于配置默认值。"""
        self._clean_quota()
        db = SessionLocal()
        old_limit = settings.ai_daily_token_limit
        try:
            settings.ai_daily_token_limit = 10  # 配置里很小
            budget.set_limits(
                db,
                daily_token_limit=1_000_000,
                daily_budget_usd=1.0,
                foreground_reserve_tokens=200_000,
                foreground_reserve_cost_usd=0.2,
            )
            limits = budget.effective_limits(db)
            self.assertEqual(limits["daily_token_limit"], 1_000_000)
            self.assertEqual(limits["foreground_reserve_tokens"], 200_000)
            self.assertEqual(limits["background_token_cap"], 800_000)
        finally:
            settings.ai_daily_token_limit = old_limit
            self._clean_quota()
            db.close()

    def test_background_cannot_eat_foreground_reserve(self):
        """后台整理最多用到「每日上限 − 前台预留」，前台仍可用满每日上限。"""
        self._clean()
        self._clean_quota()
        db = SessionLocal()
        old_limit, old_budget = settings.ai_daily_token_limit, settings.ai_daily_budget_usd
        try:
            settings.ai_daily_budget_usd = 0  # 关闭费用维度，单测 token
            used = budget.snapshot(db)["used_tokens"]
            total = used + 1000
            budget.set_limits(
                db,
                daily_token_limit=total,
                daily_budget_usd=0,
                foreground_reserve_tokens=400,
                foreground_reserve_cost_usd=0,
            )
            # 后台可用上限 = total - 400 = used + 600
            rid, reason = budget.reserve(
                db, owner="worker:big", tokens=700, cost=0.0, kind="background"
            )
            self.assertIsNone(rid)
            self.assertIn("预算", reason)
            # 600 以内允许
            rid_ok, reason_ok = budget.reserve(
                db, owner="worker:ok", tokens=500, cost=0.0, kind="background"
            )
            self.assertIsNotNone(rid_ok, reason_ok)
            # 前台问答仍可用满每日上限（已预留 500 + 500 = 1000 恰好到达）
            rid_fg, reason_fg = budget.reserve(
                db, owner="chat", tokens=500, cost=0.0, kind="foreground"
            )
            self.assertIsNotNone(rid_fg, reason_fg)
            budget.release(db, rid_ok)
            budget.release(db, rid_fg)
        finally:
            settings.ai_daily_token_limit = old_limit
            settings.ai_daily_budget_usd = old_budget
            self._clean_quota()
            self._clean()
            db.close()

    def test_max_active_concurrency_is_shared(self):
        db = SessionLocal()
        try:
            self._clean()
            old_limit = settings.ai_daily_token_limit
            settings.ai_daily_token_limit = 0  # 不限制 token，只测并发
            s1, s2 = SessionLocal(), SessionLocal()
            try:
                rid, _ = budget.reserve(s1, owner="a", tokens=10, cost=0.0, max_active=1)
                self.assertIsNotNone(rid)
                rid2, reason = budget.reserve(s2, owner="b", tokens=10, cost=0.0, max_active=1)
                self.assertIsNone(rid2)
                self.assertIn("并发", reason)
                budget.release(s1, rid)
            finally:
                s1.close()
                s2.close()
                settings.ai_daily_token_limit = old_limit
                self._clean()
        finally:
            db.close()

    def test_expired_reservation_is_cleaned(self):
        db = SessionLocal()
        try:
            self._clean()
            db.add(
                AiBudgetReservation(
                    rid="expired-rid", owner="dead-worker", user_id=1,
                    tokens=999999, cost=99.0,
                    created_at=utcnow() - timedelta(hours=1),
                    expires_at=utcnow() - timedelta(hours=1),
                )
            )
            db.commit()
            old_limit, old_budget = settings.ai_daily_token_limit, settings.ai_daily_budget_usd
            settings.ai_daily_token_limit = 10**7
            settings.ai_daily_budget_usd = 0
            try:
                snap = budget.snapshot(db)
                self.assertEqual(snap["reserved_tokens"], 0)
                rid, reason = budget.reserve(db, owner="x", tokens=10, cost=0.0)
                self.assertIsNotNone(rid, reason)
                budget.release(db, rid)
                db.expire_all()
                self.assertEqual(
                    db.query(AiBudgetReservation)
                    .filter(AiBudgetReservation.rid == "expired-rid")
                    .count(),
                    0,
                )
            finally:
                settings.ai_daily_token_limit = old_limit
                settings.ai_daily_budget_usd = old_budget
                self._clean()
        finally:
            db.close()


class AgentUsageAccountingTest(unittest.TestCase):
    def test_partial_usage_recorded_when_upstream_fails_mid_run(self):
        """一次成功调用后上游异常：已发生的 token 必须记账，不能记为零。"""
        db = SessionLocal()
        try:
            user = db.query(User).filter(User.username == "v180_admin").first()
            self.assertIsNotNone(user)
            state = {"n": 0}

            async def flaky(messages, tools=None, max_tokens=None, timeout=None,
                            thinking=False, temperature=0.3):
                state["n"] += 1
                if state["n"] == 1:
                    return llm.LLMResult(
                        content="",
                        tool_calls=[{
                            "id": "call_1", "type": "function",
                            "function": {"name": "list_categories", "arguments": "{}"},
                        }],
                        usage={"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
                    )
                raise llm.LLMUpstreamError("上游连接中断")

            llm.set_mock(flaky)
            before = db.query(AiUsageLog).filter(AiUsageLog.kind == "agent").count()
            with self.assertRaises(llm.LLMUpstreamError):
                asyncio.run(agent.run_agent(db, user, "测试部分记账"))
            db.expire_all()
            after = (
                db.query(AiUsageLog)
                .filter(AiUsageLog.kind == "agent")
                .order_by(AiUsageLog.id.desc())
                .all()
            )
            self.assertGreater(len(after), before)
            self.assertGreaterEqual(after[0].total_tokens, 110)
            run = db.query(AgentRun).order_by(AgentRun.id.desc()).first()
            self.assertEqual(run.status, "failed")
            self.assertGreaterEqual(run.total_tokens, 110)
        finally:
            llm.set_mock(MOCK)
            db.close()

    def test_doc_budget_accounts_for_next_call(self):
        job = IngestJob(tokens_used=100, status="processing")
        old = settings.ingest_doc_token_budget
        settings.ingest_doc_token_budget = 1000
        try:
            ingest._check_doc_budget(job, 500)  # 100 + 500 <= 1000
            with self.assertRaises(ingest.BudgetPaused):
                ingest._check_doc_budget(job, 950)  # 100 + 950 > 1000
        finally:
            settings.ingest_doc_token_budget = old


class PrivacyRevocationTest(unittest.TestCase):
    def test_excluded_file_not_retrievable_nor_readable(self):
        file_id, doc_id = _processed_doc("隐私撤回测试：量子纠缠的基本概念。")
        db = SessionLocal()
        try:
            hits = retrieval.search(db, "量子纠缠", limit=10)
            self.assertTrue(any(h["document_id"] == doc_id for h in hits))
            lib = db.get(LibraryFile, file_id)
            lib.ai_excluded = True
            db.commit()
            # 检索层必须立即过滤
            hits2 = retrieval.search(db, "量子纠缠", limit=10)
            self.assertFalse(any(h["document_id"] == doc_id for h in hits2))
            doc = db.get(Document, doc_id)
            self.assertFalse(access.document_ai_allowed(db, doc))
            with self.assertRaises(agent_tools.ToolError):
                agent_tools._require_doc(db, doc_id)
        finally:
            db.close()

    def test_folder_disabled_blocks_document(self):
        file_id, doc_id = _processed_doc("文件夹撤回测试：线性代数的矩阵运算。")
        db = SessionLocal()
        try:
            folder = LibraryFolder(name=f"私密_{uuid.uuid4().hex[:6]}", ai_disabled=True)
            db.add(folder)
            db.commit()
            db.refresh(folder)
            lib = db.get(LibraryFile, file_id)
            lib.folder_id = folder.id
            db.commit()
            doc = db.get(Document, doc_id)
            self.assertFalse(access.document_ai_allowed(db, doc))
            hits = retrieval.search(db, "矩阵运算", limit=10)
            self.assertFalse(any(h["document_id"] == doc_id for h in hits))
        finally:
            db.close()

    def test_job_cancelled_when_file_revoked_before_run(self):
        marker = uuid.uuid4().hex[:6]
        rec = _upload(f"撤回任务_{marker}.md", f"撤回任务内容 {marker}".encode())
        db = SessionLocal()
        try:
            job = ingest.enqueue_library_file(db, rec["id"], triggered_by="manual")
            db.commit()
            jid = job.id
            lib = db.get(LibraryFile, rec["id"])
            lib.ai_excluded = True
            db.commit()
        finally:
            db.close()
        status = ingest.process_job(jid)
        self.assertEqual(status, "cancelled")
        db = SessionLocal()
        try:
            job = db.get(IngestJob, jid)
            self.assertEqual(job.status, "cancelled")
        finally:
            db.close()


class StartupRecoveryTest(unittest.TestCase):
    def test_all_processing_requeued_on_restart_with_new_hostname(self):
        db = SessionLocal()
        try:
            rec = _upload(f"恢复_{uuid.uuid4().hex[:6]}.md", b"restart recovery")
            job = ingest.enqueue_library_file(db, rec["id"], triggered_by="manual")
            db.commit()
            job.status = "processing"
            job.worker_id = "old-container-host:1234"
            job.locked_until = utcnow() + timedelta(minutes=30)  # 锁尚未过期
            db.commit()
            n = ingest.requeue_stale_jobs(db, all_processing=True)
            self.assertGreaterEqual(n, 1)
            db.refresh(job)
            self.assertEqual(job.status, "queued")
        finally:
            db.close()


class OcrTest(unittest.TestCase):
    def test_ocr_disabled_reports_honestly_without_fake_text(self):
        import tempfile
        from pathlib import Path
        from PIL import Image

        old = settings.ingest_ocr_enabled
        settings.ingest_ocr_enabled = False
        try:
            p = Path(tempfile.mkdtemp()) / "blank.png"
            Image.new("RGB", (200, 80), "white").save(p)
            result = parsing.parse_file(p, "png")
            self.assertEqual(result.status, "unsupported")
            self.assertEqual(result.segments, [])
            self.assertIn("OCR", result.note)
        finally:
            settings.ingest_ocr_enabled = old

    @unittest.skipUnless(parsing.ocr_availability()[0], "本机未安装 tesseract，CI 中执行真实 OCR")
    def test_real_ocr_reads_english_text(self):
        import tempfile
        from pathlib import Path
        from PIL import Image, ImageDraw, ImageFont

        old = settings.ingest_ocr_enabled
        settings.ingest_ocr_enabled = True
        try:
            p = Path(tempfile.mkdtemp()) / "ocr.png"
            img = Image.new("RGB", (900, 200), "white")
            try:
                font = ImageFont.load_default(size=64)
            except TypeError:  # 旧版 Pillow 不支持 size
                font = ImageFont.load_default()
            ImageDraw.Draw(img).text((30, 60), "HELLO OCR 12345", fill="black", font=font)
            img.save(p)
            result = parsing.parse_file(p, "png")
            text = result.text.upper()
            self.assertIn(result.status, ("ok", "partial"))
            self.assertIn("HELLO", text)
            self.assertIn("12345", text)
        finally:
            settings.ingest_ocr_enabled = old


class EmbeddingFilterTest(unittest.TestCase):
    def test_semantic_search_uses_current_model_only(self):
        from unittest import mock

        file_id, doc_id = _processed_doc("向量模型版本过滤测试：傅里叶变换。")
        db = SessionLocal()
        try:
            chunk = db.query(DocumentChunk).filter(DocumentChunk.document_id == doc_id).first()
            self.assertIsNotNone(chunk)
            db.add(DocumentEmbedding(document_id=doc_id, chunk_id=chunk.id,
                                     model="old-model", dim=2, vector=embeddings.to_bytes([1.0, 0.0])))
            db.add(DocumentEmbedding(document_id=doc_id, chunk_id=chunk.id,
                                     model=embeddings.model_version(), dim=2,
                                     vector=embeddings.to_bytes([1.0, 0.0])))
            db.commit()
            with mock.patch.object(embeddings, "is_available", return_value=True), \
                 mock.patch.object(embeddings, "embed_texts", return_value=[[1.0, 0.0]]):
                hits = embeddings.search(db, "查询", limit=5)
            self.assertTrue(hits)
            self.assertTrue(all(h["document_id"] == doc_id for h in hits))
            # 只应命中当前模型（同一 chunk 只出现一次）
            self.assertEqual(len([h for h in hits if h["document_id"] == doc_id]), 1)
        finally:
            db.close()


class EmbeddingReindexPrivacyTest(unittest.TestCase):
    """存量增量补建向量时，必须遵守 AI 授权边界。"""

    def test_reindex_skips_ai_excluded_document(self):
        from unittest import mock

        from app.routers.agent import reindex_embeddings

        file_id, doc_id = _processed_doc("向量补建隐私测试：热力学第二定律。")
        db = SessionLocal()
        try:
            lib = db.get(LibraryFile, file_id)
            lib.ai_excluded = True
            db.commit()
            with mock.patch.object(embeddings, "is_available", return_value=True), \
                 mock.patch.object(
                     embeddings, "status",
                     return_value={"enabled": True, "version": "test:model"},
                 ), \
                 mock.patch.object(embeddings, "index_document", return_value="ok") as idx:
                result = reindex_embeddings(
                    document_id=doc_id, limit=200, db=db, admin=None
                )
            idx.assert_not_called()
            self.assertEqual(result["excluded"], 1)
            self.assertEqual(result["reindexed"], 0)
            doc = db.get(Document, doc_id)
            self.assertEqual(doc.embedding_status, "skipped")
            self.assertEqual(
                db.query(DocumentEmbedding)
                .filter(DocumentEmbedding.document_id == doc_id)
                .count(),
                0,
            )
        finally:
            db.close()

    def test_reindex_indexes_allowed_document(self):
        from unittest import mock

        from app.routers.agent import reindex_embeddings

        _file_id, doc_id = _processed_doc("向量补建授权测试：动量守恒。")
        db = SessionLocal()
        try:
            with mock.patch.object(embeddings, "is_available", return_value=True), \
                 mock.patch.object(
                     embeddings, "status",
                     return_value={"enabled": True, "version": "test:model"},
                 ), \
                 mock.patch.object(embeddings, "index_document", return_value="ok") as idx:
                result = reindex_embeddings(
                    document_id=doc_id, limit=200, db=db, admin=None
                )
            idx.assert_called_once()
            self.assertEqual(result["reindexed"], 1)
            self.assertEqual(result["excluded"], 0)
        finally:
            db.close()


class CitationLocatorTest(unittest.TestCase):
    """文档级检索结果也要带真实分块定位（Markdown 没有页码时靠 chunk_id）。"""

    def test_search_documents_and_citations_keep_chunk_locator(self):
        _file_id, doc_id = _processed_doc("引用定位测试：光合作用的能量转换。")
        db = SessionLocal()
        try:
            docs = retrieval.search_documents(db, "光合作用", limit=5)
            self.assertTrue(docs)
            hit = next(d for d in docs if d["document_id"] == doc_id)
            self.assertIsNotNone(hit.get("chunk_id"))
            acc = {}
            agent._collect_citations({"documents": docs}, acc)
            located = [
                c for c in acc.values()
                if c.get("page") is not None or c.get("section") or c.get("chunk_id") is not None
            ]
            self.assertTrue(located)
        finally:
            db.close()


class AgentCancellationTest(unittest.TestCase):
    """停止生成 / 断线：取消在途请求、记录估算用量、释放跨进程预留。"""

    def test_cancel_closes_inflight_and_records_estimated_usage(self):
        admin_id, _token = _admin()
        db = SessionLocal()
        try:
            admin = db.get(User, admin_id)
            started = {"n": 0}

            async def slow(messages, **kwargs):
                started["n"] += 1
                await asyncio.sleep(30)  # 模拟在途上游请求
                return llm.LLMResult(content="不应返回")

            checks = {"n": 0}

            async def aborted():
                # 第一次（调用前）放行，让请求真正在途；轮询时再返回 True。
                checks["n"] += 1
                return checks["n"] >= 2

            llm.set_mock(slow)
            try:
                result = asyncio.run(
                    agent.run_agent(db, admin, "测试取消", should_abort=aborted)
                )
            finally:
                llm.set_mock(MOCK)
            self.assertEqual(result["stop_reason"], "cancelled")
            self.assertEqual(result["answer"], "")
            self.assertEqual(started["n"], 1)
            run = db.get(AgentRun, result["run_id"])
            self.assertEqual(run.status, "cancelled")
            # 上游可能已收费但拿不到 usage：必须落一条估算用量，不能当零费用
            usage = (
                db.query(AiUsageLog)
                .filter(
                    AiUsageLog.conversation_id == result["conversation_id"],
                    AiUsageLog.kind == "agent",
                    AiUsageLog.usage_estimated == True,  # noqa: E712
                )
                .all()
            )
            self.assertTrue(usage)
            self.assertGreater(sum(u.total_tokens for u in usage), 0)
            left = (
                db.query(AiBudgetReservation)
                .filter(AiBudgetReservation.owner.like("agent:%"))
                .count()
            )
            self.assertEqual(left, 0)
        finally:
            db.close()


class HistoryPrivacyTest(unittest.TestCase):
    """撤回授权后，旧回答里的引用文档不能继续作为上下文发给模型。"""

    def test_history_drops_answer_whose_citation_was_revoked(self):
        file_id, doc_id = _processed_doc("历史上下文隐私：傅里叶变换的频域分析。")
        admin_id, _token = _admin()
        db = SessionLocal()
        try:
            admin = db.get(User, admin_id)
            conv = AiConversation(user_id=admin.id, title="历史隐私")
            db.add(conv)
            db.commit()
            db.refresh(conv)
            q = AiMessage(conversation_id=conv.id, role="user", content="傅里叶变换是什么？")
            a = AiMessage(conversation_id=conv.id, role="assistant", content="敏感回答：频域分析内容。")
            run = AgentRun(
                user_id=admin.id,
                conversation_id=conv.id,
                question=q.content,
                answer=a.content,
                citations=[{"document_id": doc_id, "title": "傅里叶", "page": 1}],
                status="completed",
            )
            db.add_all([q, a, run])
            db.commit()

            hist = agent._load_history(db, conv.id, admin.id)
            self.assertIn(a.content, [m["content"] for m in hist if m["role"] == "assistant"])

            lib = db.get(LibraryFile, file_id)
            lib.ai_excluded = True
            db.commit()

            hist2 = agent._load_history(db, conv.id, admin.id)
            contents = [m["content"] for m in hist2]
            self.assertNotIn(a.content, contents)
            self.assertIn(q.content, contents)  # 用户自己的问题保留
        finally:
            db.close()

    def test_note_linked_to_revoked_file_is_blocked(self):
        file_id, _doc_id = _processed_doc("笔记关联撤回：热力学第二定律。")
        db = SessionLocal()
        try:
            lib = db.get(LibraryFile, file_id)
            lib.ai_excluded = True
            db.commit()
            note = KnowledgeNote(
                title="关联笔记",
                content="热力学内容",
                source="manual",
                library_file_id=file_id,
                is_public=False,
            )
            db.add(note)
            db.commit()
            db.refresh(note)
            doc = Document(
                title="关联笔记文档",
                original_name="note.md",
                ext="md",
                parse_status="ok",
                full_text="热力学内容",
                source_kind="knowledge_note",
                source_id=note.id,
            )
            db.add(doc)
            db.commit()
            db.refresh(doc)
            self.assertFalse(access.document_ai_allowed(db, doc))
        finally:
            db.close()

    def test_revoke_during_ai_call_discards_results(self):
        marker = uuid.uuid4().hex[:8]
        rec = _upload(f"处理中撤回_{marker}.md", f"处理中撤回内容 {marker}".encode())
        flipped = {"done": False}

        async def revoke_handler(messages, **kwargs):
            if not flipped["done"]:
                flipped["done"] = True
                s = SessionLocal()
                try:
                    lib = s.get(LibraryFile, rec["id"])
                    lib.ai_excluded = True
                    s.commit()
                finally:
                    s.close()
            return await MOCK(messages, **kwargs)

        llm.set_mock(revoke_handler)
        try:
            status, _job_id = _process(rec["id"])
        finally:
            llm.set_mock(MOCK)
        self.assertEqual(status, "cancelled")
        db = SessionLocal()
        try:
            notes = (
                db.query(KnowledgeNote)
                .filter(KnowledgeNote.library_file_id == rec["id"])
                .count()
            )
            self.assertEqual(notes, 0)  # 结果未落库
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
