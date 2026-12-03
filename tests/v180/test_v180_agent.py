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
from app.models import AiUsageLog, KnowledgeNote, LibraryFile, User, utcnow
from app.kb_models import (
    AgentRun,
    Document,
    DocumentChunk,
    IngestJob,
    KnowledgeCategory,
    KnowledgePoint,
)
from app.services import (
    agent,
    agent_tools,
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


if __name__ == "__main__":
    unittest.main()
