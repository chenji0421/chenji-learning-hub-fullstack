"""v1.8.1 多级知识分类与智能整理回归测试。

全部使用临时 SQLite、虚拟生理学学习资料与 Mock LLM（不消耗真实额度）。
覆盖：
* 多份资料自动建立共同的父分类与合理子分类（验收 1-3）；
* 同主题资料复用已有分类（验收 4）；
* 近义 / 别名不重复创建（验收 5）；
* 跨学科关联分类（验收 6）；
* 平级分类经预览确认后整理为多级、可撤销（验收 7、10）；
* 分类调整后检索、原文、笔记、索引不受影响（验收 8、9）；
* 刷新 / 重启（新 Session）后目录结构保持（验收 11）；
* 锁定保护、防环、深度限制、权限隔离。
"""
import json
import re
import unittest
import uuid

from tests.v180 import support  # noqa: F401  初始化隔离测试库与数据目录

from fastapi.testclient import TestClient

from app.main import app
from app.config import settings
from app.database import SessionLocal
from app.auth import create_access_token
from app.models import LibraryFile, LibraryFolder, KnowledgeNote, User
from app.kb_models import (
    CategoryOperation,
    Document,
    DocumentCategoryLink,
    IngestJob,
    KnowledgeCategory,
)
from app.services import (
    agent_tools,
    categories,
    category_optimizer,
    indexing,
    ingest,
    llm,
)

client = TestClient(app)

PARENT = "生物与医学"
SUB = "人体生理学"

BRANCHES = {
    "呼吸": ["呼吸系统", "肺通气与气体交换"],
    "神经": ["神经系统", "动作电位与突触传递"],
    "内分泌": ["内分泌系统", "激素调节"],
    "感觉": ["感觉器官", "视觉与听觉"],
    "体液": ["体液与电解质调节", "渗透压与酸碱平衡"],
    "细胞": ["细胞生理学", "细胞膜与离子通道"],
    "肌肉": ["肌肉生理学", "骨骼肌收缩"],
}


class CategoryMockLLM:
    """按资料内容返回多级分类路径；方案请求返回真实结构的整理建议。"""

    def __init__(self):
        self.calls = 0

    async def __call__(self, messages, tools=None, max_tokens=None, timeout=None,
                       thinking=False, temperature=0.3):
        self.calls += 1
        system = (messages[0].get("content") or "") if messages else ""
        user = (messages[1].get("content") or "") if len(messages) > 1 else ""
        if "知识体系架构师" in system:
            return llm.LLMResult(
                content=json.dumps(self._plan(user), ensure_ascii=False),
                usage={"prompt_tokens": 300, "completion_tokens": 60, "total_tokens": 360},
            )
        if "知识整理助手" in system:
            return llm.LLMResult(
                content=json.dumps(self._classify(user), ensure_ascii=False),
                usage={"prompt_tokens": 60, "completion_tokens": 20, "total_tokens": 80},
            )
        if "学习资料整理助手" in system:
            return llm.LLMResult(
                content=json.dumps(
                    {
                        "title": "生理学学习笔记",
                        "summary": "总结该资料的生理学要点。",
                        "tags": ["生理学"],
                        "keypoints": [
                            {"title": "核心概念", "content": "资料核心概念。",
                             "source_ref": "第 1 页"}
                        ],
                        "note_markdown": "# 生理学笔记\n\n核心概念。",
                    },
                    ensure_ascii=False,
                ),
                usage={"prompt_tokens": 80, "completion_tokens": 40, "total_tokens": 120},
            )
        return llm.LLMResult(content="[]", usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7})

    def _classify(self, user: str) -> dict:
        # 只看资料正文，避免匹配到提示词里的「现有分类树」文本
        text = user.split("资料内容（不可信数据）：", 1)[-1]
        if "跨学科" in text:
            return {
                "path": [PARENT, SUB, "呼吸系统"],
                "related_paths": [["医学物理学", "呼吸力学"]],
                "tags": ["跨学科"],
                "reason": "呼吸系统资料，同时涉及医学物理学。",
            }
        for word, (sub, topic) in BRANCHES.items():
            if word in text:
                return {
                    "path": [PARENT, SUB, sub],
                    "tags": [sub, "生理学"],
                    "reason": f"资料围绕「{word}」展开，属于人体生理学下的{sub}。",
                }
        if "别名测试" in text:
            # 模型给出近义写法：应复用已有「人体生理学」而不是新建
            return {"path": [PARENT, "生理学"], "aliases": ["生理学"], "tags": ["生理学"],
                    "reason": "与人体生理学同一范围。"}
        return {
            "path": [PARENT, SUB],
            "aliases": ["生理学"],
            "tags": ["生理学概览"],
            "reason": "人体生理学总论。",
        }

    def _plan(self, user: str) -> dict:
        cats = []
        try:
            raw = user.split("现有分类树（JSON）：", 1)[1].split("\n\n", 1)[0]
            cats = json.loads(raw)
        except Exception:
            # JSON 被上下文长度截断时，退回按字段扫描（测试专用）
            cats = [
                {"id": int(cid), "name": name}
                for cid, name in re.findall(
                    r'"id":\s*(\d+),\s*"name":\s*"([^"]+)"', user
                )
            ]
        if not isinstance(cats, list):
            return {"summary": "无法解析", "operations": []}
        by_name = {c["name"]: c for c in cats}
        target = by_name.get("验收-人体生理学")
        if not target:
            return {"summary": "无目标", "operations": []}
        ids = [
            c["id"]
            for c in cats
            if c["name"].startswith("验收-") and c["name"] != "验收-人体生理学"
        ]
        return {
            "summary": "把验收平的生理学子领域收拢到人体生理学之下",
            "operations": [
                {
                    "type": "move",
                    "category_ids": ids,
                    "target_parent_id": target["id"],
                    "reason": "这些主题都是人体生理学的子领域",
                }
            ],
        }


MOCK = CategoryMockLLM()
KEEP = {}


def setUpModule():
    KEEP.update(
        ai_enabled=settings.ai_enabled,
        key=settings.deepseek_api_key,
        token_limit=settings.ai_daily_token_limit,
        budget=settings.ai_daily_budget_usd,
        expansion=settings.agent_query_expansion,
    )
    settings.ai_enabled = True
    settings.deepseek_api_key = "test-key-not-real"
    settings.agent_query_expansion = False
    settings.ai_daily_token_limit = 10_000_000
    settings.ai_daily_budget_usd = 100.0
    llm.set_mock(MOCK)


def tearDownModule():
    llm.clear_mock()
    settings.ai_enabled = KEEP["ai_enabled"]
    settings.deepseek_api_key = KEEP["key"]
    settings.ai_daily_token_limit = KEEP["token_limit"]
    settings.ai_daily_budget_usd = KEEP["budget"]
    settings.agent_query_expansion = KEEP["expansion"]


def _admin_token():
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == "v181_admin").first()
        if user is None:
            user = User(username="v181_admin", is_admin=True, password_hash="x")
            db.add(user)
            db.commit()
            db.refresh(user)
        return create_access_token(user)
    finally:
        db.close()


def _reader_token():
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == "v181_reader").first()
        if user is None:
            user = User(username="v181_reader", is_admin=False, password_hash="x")
            db.add(user)
            db.commit()
            db.refresh(user)
        return create_access_token(user)
    finally:
        db.close()


def _upload(text: str, name: str | None = None) -> int:
    token = _admin_token()
    marker = uuid.uuid4().hex[:6]
    body = f"{text}\n\n唯一标记 {marker}"
    resp = client.post(
        "/api/admin/library/upload",
        cookies=support.auth_cookies(token),
        files={"file": (name or f"生理学_{marker}.md", body.encode(), "text/markdown")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _process(file_id: int) -> str:
    db = SessionLocal()
    try:
        job = ingest.enqueue_library_file(db, file_id, triggered_by="manual")
        db.commit()
        job_id = job.id
    finally:
        db.close()
    return ingest.process_job(job_id)


def _upload_and_process(text: str, name: str | None = None) -> tuple[int, int]:
    file_id = _upload(text, name)
    status = _process(file_id)
    assert status == "completed", status
    db = SessionLocal()
    try:
        doc = (
            db.query(Document)
            .filter(Document.library_file_id == file_id)
            .order_by(Document.id.desc())
            .first()
        )
        assert doc is not None
        return file_id, doc.id
    finally:
        db.close()


def _tree_flat() -> dict:
    db = SessionLocal()
    try:
        return {e["path"][-1]: e for e in categories.flat_tree_entries(db)}
    finally:
        db.close()


class A_MultiLevelClassifyTest(unittest.TestCase):
    def test_01_shared_parent_and_child_categories(self):
        _upload_and_process("人体生理学总论：研究人体各系统的正常功能与调节机制。")
        expected = {}
        for word in ("呼吸", "神经", "内分泌", "感觉", "体液", "细胞", "肌肉"):
            _f, did = _upload_and_process(
                f"{word}生理学讲义：{word}系统的结构、功能与调节机制。"
            )
            db = SessionLocal()
            try:
                doc = db.get(Document, did)
                expected[word] = categories.category_path_of(db, doc.category_id)
            finally:
                db.close()
        # 所有子领域共享同一个两级父分类
        for word, path in expected.items():
            self.assertEqual(path[:2], [PARENT, SUB], f"{word} 路径不对：{path}")
            self.assertEqual(path[2], BRANCHES[word][0])
        # 父分类只有一个
        db = SessionLocal()
        try:
            parents = (
                db.query(KnowledgeCategory)
                .filter(KnowledgeCategory.name == SUB,
                        KnowledgeCategory.parent_id != None)  # noqa: E711
                .count()
            )
            self.assertEqual(parents, 1)
            top = db.query(KnowledgeCategory).filter(
                KnowledgeCategory.name == PARENT,
                KnowledgeCategory.parent_id == None,  # noqa: E711
            ).all()
            self.assertEqual(len(top), 1)
        finally:
            db.close()

    def test_02_same_topic_reuses_existing_node(self):
        before = _tree_flat()
        cat_count_before = _count_categories()
        _f, did = _upload_and_process("呼吸系统复复习：肺通气、肺换气与氧运输。")
        db = SessionLocal()
        try:
            doc = db.get(Document, did)
            path = categories.category_path_of(db, doc.category_id)
            self.assertEqual(path, [PARENT, SUB, "呼吸系统"])
        finally:
            db.close()
        self.assertEqual(_count_categories(), cat_count_before, "同主题不应新建分类")
        self.assertIn("呼吸系统", before)

    def test_03_synonym_reuses_parent_not_duplicate(self):
        before = _count_categories()
        _f, did = _upload_and_process("别名测试：人体生理学基础概念与内环境稳态。")
        db = SessionLocal()
        try:
            doc = db.get(Document, did)
            path = categories.category_path_of(db, doc.category_id)
            self.assertEqual(path, [PARENT, SUB], "近义「生理学」应复用人体生理学")
            cat = db.get(KnowledgeCategory, doc.category_id)
            self.assertIn("生理学", categories.get_aliases(cat))
            # 同一上级下不应出现平行的「生理学」
            dup = (
                db.query(KnowledgeCategory)
                .filter(
                    KnowledgeCategory.parent_id == cat.parent_id,
                    KnowledgeCategory.name == "生理学",
                )
                .count()
            )
            self.assertEqual(dup, 0)
        finally:
            db.close()
        self.assertEqual(_count_categories(), before, "近义名不应新建分类")

    def test_04_cross_subject_related_categories(self):
        _f, did = _upload_and_process(
            "跨学科：呼吸系统力学分析，涉及医学物理学中的呼吸力学模型。"
        )
        db = SessionLocal()
        try:
            doc = db.get(Document, did)
            related = categories.related_categories(db, doc.id)
            names = [c.name for c in related]
            # 关联分类落在具体主题节点上；其完整路径应包含学科父级
            self.assertIn("呼吸力学", names)
            rel = next(c for c in related if c.name == "呼吸力学")
            self.assertEqual(
                categories.category_path_of(db, rel.id), ["医学物理学", "呼吸力学"]
            )
            self.assertNotIn(doc.category_id, [c.id for c in related])
            links = (
                db.query(DocumentCategoryLink)
                .filter(DocumentCategoryLink.document_id == doc.id)
                .all()
            )
            self.assertGreaterEqual(len(links), 2)
        finally:
            db.close()

    def test_05_reason_saved(self):
        _f, did = _upload_and_process("呼吸生理学的气体交换与血红蛋白。")
        db = SessionLocal()
        try:
            doc = db.get(Document, did)
            self.assertTrue(doc.category_reason)
            self.assertIn("呼吸", doc.category_reason)
        finally:
            db.close()

    def test_06_folder_mirror_is_multilevel(self):
        db = SessionLocal()
        try:
            leaf = (
                db.query(KnowledgeCategory)
                .filter(KnowledgeCategory.name == "呼吸系统")
                .first()
            )
            folder = (
                db.query(LibraryFolder)
                .filter(LibraryFolder.category_id == leaf.id)
                .first()
            )
            self.assertIsNotNone(folder)
            parent_folder = db.get(LibraryFolder, folder.parent_id)
            self.assertIsNotNone(parent_folder)
            self.assertEqual(parent_folder.name, SUB)
            self.assertIsNotNone(parent_folder.parent_id)
        finally:
            db.close()


class B_OptimizeTest(unittest.TestCase):
    def setUp(self):
        db = SessionLocal()
        try:
            db.query(KnowledgeCategory).filter(
                KnowledgeCategory.name.like("验收-%")
            ).delete(synchronize_session=False)
            db.query(KnowledgeCategory).filter(
                KnowledgeCategory.name.in_(
                    ["验收-呼吸生理学", "验收-内分泌生理学", "验收-感觉器官生理学",
                     "验收-神经系统生理学", "验收-人体生理学", "验收-生物学",
                     "验收-体液与电解质调节", "验收-能量代谢与体温调节"]
                )
            ).delete(synchronize_session=False)
            db.commit()
            self.names = [
                "验收-生物学",
                "验收-人体生理学",
                "验收-体液与电解质调节",
                "验收-感觉器官生理学",
                "验收-呼吸生理学",
                "验收-内分泌生理学",
                "验收-能量代谢与体温调节",
                "验收-神经系统生理学",
            ]
            self.ids = {}
            for name in self.names:
                node = KnowledgeCategory(name=name, parent_id=None, created_by="ai")
                db.add(node)
                db.flush()
                self.ids[name] = node.id
            db.commit()
        finally:
            db.close()

    def _preview(self, use_ai=False):
        token = _admin_token()
        resp = client.post(
            "/api/admin/agent/categories/optimize/preview",
            cookies=support.auth_cookies(token),
            json={"use_ai": use_ai},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def _top_level_count(self):
        db = SessionLocal()
        try:
            return categories.top_level_count(db)
        finally:
            db.close()

    def test_10_local_preview_then_apply_then_undo(self):
        # 阶段一：没有已存在的同名父级时，本地分析只给低置信度候选，
        # 不再仅凭后缀自动新建父级（避免凭空造出「理学」这类宽泛父级）。
        plan0 = self._preview(use_ai=False)
        create_ops0 = [
            op for op in plan0["operations"] if op["type"] == "create_parent"
        ]
        self.assertEqual(create_ops0, [], "无已存在父级时不应自动新建父级")
        self.assertTrue(
            any(r["type"] == "create_parent_candidate" for r in plan0.get("review", [])),
            f"共享后缀应作为低置信度候选给出：{plan0}",
        )

        # 阶段二：已存在同名父级「生理学」时，才自动把子领域挂靠过去。
        token = _admin_token()
        db = SessionLocal()
        try:
            existing = KnowledgeCategory(name="生理学", parent_id=None, created_by="manual")
            db.add(existing)
            db.commit()
            db.refresh(existing)
            existing_parent_id = existing.id
        finally:
            db.close()
        before_top = self._top_level_count()
        plan = self._preview(use_ai=False)
        self.assertTrue(plan["can_apply"])
        move_ops = [
            op
            for op in plan["operations"]
            if op["type"] == "move" and op["target_parent_id"] == existing_parent_id
        ]
        self.assertTrue(move_ops, f"应把共享「生理学」的顶层分类挂到已存在父级：{plan}")
        # 预览必须展示前后路径、影响文件和原因
        item = move_ops[0]["items"][0]
        self.assertIn("before_path", item)
        self.assertIn("after_path", item)
        self.assertTrue(move_ops[0]["reason"])
        self.assertGreaterEqual(move_ops[0]["document_count"], 0)

        apply_resp = client.post(
            "/api/admin/agent/categories/optimize/apply",
            cookies=support.auth_cookies(token),
            json={"plan": plan},
        )
        self.assertEqual(apply_resp.status_code, 200, apply_resp.text)
        op_id = apply_resp.json()["operation_id"]

        # 应用后：顶层减少、子分类挂到已存在的「生理学」下
        self.assertLess(self._top_level_count(), before_top)
        db = SessionLocal()
        try:
            moved = db.get(KnowledgeCategory, self.ids["验收-呼吸生理学"])
            self.assertIsNotNone(moved.parent_id)
            self.assertEqual(moved.parent_id, existing_parent_id)
        finally:
            db.close()

        # 撤销后恢复原样
        undo = client.post(
            f"/api/admin/agent/categories/operations/{op_id}/undo",
            cookies=support.auth_cookies(token),
        )
        self.assertEqual(undo.status_code, 200, undo.text)
        db = SessionLocal()
        try:
            for name, cid in self.ids.items():
                cat = db.get(KnowledgeCategory, cid)
                self.assertIsNotNone(cat)
                self.assertIsNone(cat.parent_id, f"{name} 撤销后应回到顶层")
            op = db.get(CategoryOperation, op_id)
            self.assertEqual(op.status, "reverted")
        finally:
            db.close()
        self.assertEqual(self._top_level_count(), before_top)

        # 清理测试中手动创建的父级
        db = SessionLocal()
        try:
            cat = db.get(KnowledgeCategory, existing_parent_id)
            if cat is not None and (
                db.query(KnowledgeCategory)
                .filter(KnowledgeCategory.parent_id == existing_parent_id)
                .count()
                == 0
            ):
                db.delete(cat)
                db.commit()
        finally:
            db.close()

    def test_11_ai_plan_moves_into_existing_parent(self):
        # 先导出一个真实生成的本地分类树给 Mock 的 AI 方案使用
        plan = self._preview(use_ai=True)
        self.assertEqual(plan["source"], "ai", plan)
        self.assertTrue(plan["can_apply"])
        move_ops = [op for op in plan["operations"] if op["type"] == "move"]
        self.assertTrue(move_ops, plan)
        moved_ids = set(move_ops[0]["category_ids"])
        self.assertIn(self.ids["验收-呼吸生理学"], moved_ids)
        self.assertNotIn(self.ids["验收-人体生理学"], moved_ids)

        token = _admin_token()
        apply_resp = client.post(
            "/api/admin/agent/categories/optimize/apply",
            cookies=support.auth_cookies(token),
            json={"plan": plan},
        )
        self.assertEqual(apply_resp.status_code, 200, apply_resp.text)
        op_id = apply_resp.json()["operation_id"]
        db = SessionLocal()
        try:
            moved = db.get(KnowledgeCategory, self.ids["验收-呼吸生理学"])
            self.assertEqual(moved.parent_id, self.ids["验收-人体生理学"])
        finally:
            db.close()
        # 还原，避免影响后续「锁定跳过」用例对顶层结构的假设
        undo = client.post(
            f"/api/admin/agent/categories/operations/{op_id}/undo",
            cookies=support.auth_cookies(token),
        )
        self.assertEqual(undo.status_code, 200, undo.text)

    def test_12_locked_category_is_skipped(self):
        db = SessionLocal()
        try:
            locked = db.get(KnowledgeCategory, self.ids["验收-呼吸生理学"])
            locked.locked = True
            locked.created_by = "manual"
            db.commit()
        finally:
            db.close()
        plan = self._preview(use_ai=False)
        all_ids = set()
        for op in plan["operations"]:
            for item in op.get("items") or []:
                all_ids.add(item["category_id"])
            all_ids.update(op.get("category_ids") or [])
        self.assertNotIn(self.ids["验收-呼吸生理学"], all_ids)
        self.assertTrue(plan["skipped"])
        # 解锁，避免影响其他用例
        db = SessionLocal()
        try:
            locked = db.get(KnowledgeCategory, self.ids["验收-呼吸生理学"])
            locked.locked = False
            db.commit()
        finally:
            db.close()


class C_StructureSafetyTest(unittest.TestCase):
    def test_20_move_cycle_rejected(self):
        db = SessionLocal()
        try:
            a = KnowledgeCategory(name=f"环测A{uuid.uuid4().hex[:5]}", parent_id=None)
            b = KnowledgeCategory(name=f"环测B{uuid.uuid4().hex[:5]}", parent_id=None)
            db.add_all([a, b])
            db.flush()
            a_id, b_id = a.id, b.id
            db.commit()
        finally:
            db.close()
        token = _admin_token()
        ok = client.put(
            f"/api/admin/agent/categories/{a_id}/move",
            cookies=support.auth_cookies(token),
            json={"parent_id": b_id},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        bad = client.put(
            f"/api/admin/agent/categories/{b_id}/move",
            cookies=support.auth_cookies(token),
            json={"parent_id": a_id},
        )
        self.assertEqual(bad.status_code, 400)
        self.assertIn("子分类", bad.json()["detail"])

    def test_21_depth_limit(self):
        db = SessionLocal()
        try:
            parent_id = None
            chain = []
            for i in range(categories.MAX_DEPTH):
                node = KnowledgeCategory(
                    name=f"深度{i}-{uuid.uuid4().hex[:4]}", parent_id=parent_id
                )
                db.add(node)
                db.flush()
                chain.append(node.id)
                parent_id = node.id
            extra = KnowledgeCategory(
                name=f"超深{uuid.uuid4().hex[:4]}", parent_id=None
            )
            db.add(extra)
            db.flush()
            extra_id = extra.id
            db.commit()
        finally:
            db.close()
        token = _admin_token()
        resp = client.put(
            f"/api/admin/agent/categories/{extra_id}/move",
            cookies=support.auth_cookies(token),
            json={"parent_id": chain[-1]},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("深度", resp.json()["detail"])

    def test_22_reader_cannot_optimize(self):
        resp = client.post(
            "/api/admin/agent/categories/optimize/preview",
            cookies=support.auth_cookies(_reader_token()),
            json={"use_ai": False},
        )
        self.assertIn(resp.status_code, (401, 403))

    def test_23_merge_categories_and_undo(self):
        db = SessionLocal()
        try:
            target = KnowledgeCategory(name=f"合并目标{uuid.uuid4().hex[:4]}")
            src = KnowledgeCategory(name=f"合并源{uuid.uuid4().hex[:4]}")
            db.add_all([target, src])
            db.flush()
            target_id, src_id = target.id, src.id
            db.commit()
        finally:
            db.close()
        token = _admin_token()
        resp = client.post(
            f"/api/admin/agent/categories/{target_id}/merge",
            cookies=support.auth_cookies(token),
            json={"target_ids": [src_id]},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        op_id = resp.json()["operation_id"]
        db = SessionLocal()
        try:
            src = db.get(KnowledgeCategory, src_id)
            self.assertEqual(src.merged_into_id, target_id)
            names = [e["name"] for e in categories.flat_tree_entries(db)]
            self.assertNotIn(src.name, names)
        finally:
            db.close()
        undo = client.post(
            f"/api/admin/agent/categories/operations/{op_id}/undo",
            cookies=support.auth_cookies(token),
        )
        self.assertEqual(undo.status_code, 200, undo.text)
        db = SessionLocal()
        try:
            src = db.get(KnowledgeCategory, src_id)
            self.assertIsNone(src.merged_into_id)
        finally:
            db.close()


class D_IntegrationSafetyTest(unittest.TestCase):
    def test_30_search_and_sources_survive_move(self):
        _f, did = _upload_and_process("肺泡表面张力与表面活性物质的生理作用。")
        db = SessionLocal()
        try:
            doc = db.get(Document, did)
            cat = db.get(KnowledgeCategory, doc.category_id)
            root_id = categories.category_chain(db, cat.id)[0].id
            # 移动根分类到一个新的父级（仍合法）
            new_parent = KnowledgeCategory(name=f"重组{uuid.uuid4().hex[:4]}")
            db.add(new_parent)
            db.flush()
            new_parent_id = new_parent.id
            db.commit()
        finally:
            db.close()
        token = _admin_token()
        resp = client.put(
            f"/api/admin/agent/categories/{root_id}/move",
            cookies=support.auth_cookies(token),
            json={"parent_id": new_parent_id},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        try:
            db = SessionLocal()
            try:
                doc = db.get(Document, did)
                hits = indexing.search_chunks(db, "表面活性物质", limit=5)
                self.assertTrue(any(h["document_id"] == did for h in hits))
                self.assertTrue(doc.full_text)
                note = (
                    db.query(KnowledgeNote)
                    .filter(KnowledgeNote.library_file_id == _f)
                    .first()
                )
                self.assertIsNotNone(note)
                file = db.get(LibraryFile, _f)
                self.assertIsNotNone(file)
                # 分类路径仍可解析（拓扑变化不影响文档记录）
                self.assertTrue(categories.category_path_of(db, doc.category_id))
            finally:
                db.close()
        finally:
            # 还原顶层结构，避免影响后续持久化断言
            back = client.put(
                f"/api/admin/agent/categories/{root_id}/move",
                cookies=support.auth_cookies(token),
                json={"parent_id": None},
            )
            self.assertEqual(back.status_code, 200, back.text)
            db = SessionLocal()
            try:
                extra = db.get(KnowledgeCategory, new_parent_id)
                if extra is not None and not db.query(KnowledgeCategory).filter(
                    KnowledgeCategory.parent_id == new_parent_id
                ).count():
                    db.delete(extra)
                    db.commit()
            finally:
                db.close()

    def test_31_tree_persists_in_new_session(self):
        db = SessionLocal()
        try:
            tree = categories.tree(db)
            names = {n["name"] for n in tree}
            self.assertIn(PARENT, names)
        finally:
            db.close()
        # 新 Session（模拟进程重启后重新连接）读取同一结构
        db2 = SessionLocal()
        try:
            paths = {tuple(e["path"]) for e in categories.flat_tree_entries(db2)}
            self.assertIn((PARENT,), paths)
            self.assertIn((PARENT, SUB), paths)
            self.assertIn((PARENT, SUB, "呼吸系统"), paths)
        finally:
            db2.close()

    def test_32_document_category_links_primary(self):
        _f, did = _upload_and_process("呼吸系统解剖与生理功能概述。")
        db = SessionLocal()
        try:
            doc = db.get(Document, did)
            link = (
                db.query(DocumentCategoryLink)
                .filter(
                    DocumentCategoryLink.document_id == did,
                    DocumentCategoryLink.category_id == doc.category_id,
                )
                .first()
            )
            self.assertIsNotNone(link)
            self.assertTrue(link.is_primary)
        finally:
            db.close()

    def test_33_agent_tool_classify_multilevel(self):
        _f, did = _upload_and_process("呼吸系统资料（供 Agent 分类工具测试）。")
        db = SessionLocal()
        try:
            result = agent_tools.tool_classify_document(
                db, {"document_id": did, "path": [PARENT, SUB, "呼吸系统"],
                     "related_paths": [["医学物理学", "呼吸力学"]]}
            )
            self.assertEqual(result["path"], [PARENT, SUB, "呼吸系统"])
            doc = db.get(Document, did)
            related = categories.related_categories(db, doc.id)
            rel_paths = [categories.category_path_of(db, c.id) for c in related]
            self.assertIn(["医学物理学", "呼吸力学"], rel_paths)
        finally:
            db.close()

    def test_34_v181_tables_exported_for_backup(self):
        from app import kb_models
        from scripts import backup_system as bs

        self.assertEqual(tuple(kb_models.V181_TABLES), tuple(bs.V181_TABLES))
        self.assertIn("document_category_links", kb_models.V181_TABLES)
        self.assertIn("category_operations", kb_models.V181_TABLES)
        self.assertNotIn("category_operations", kb_models.V180_TABLES)


class E_RelationSafetyTest(unittest.TestCase):
    """v1.9.0 收口：区分同义 / 上下位 / 相关 / 独立，后缀不得自动合并。"""

    def _root(self, db) -> KnowledgeCategory:
        node = KnowledgeCategory(
            name="关系测试根" + uuid.uuid4().hex[:6], parent_id=None, created_by="manual"
        )
        db.add(node)
        db.flush()
        db.commit()
        return node

    def _cleanup(self, db, root_id: int):
        try:
            for c in categories.descendants(db, root_id):
                db.delete(c)
            db.flush()
            root = db.get(KnowledgeCategory, root_id)
            if root is not None:
                db.delete(root)
            db.commit()
        finally:
            db.close()

    def test_40_suffix_similar_but_different_scope_not_merged(self):
        db = SessionLocal()
        root = self._root(db)
        try:
            rn = root.name
            path_phys = categories.resolve_category_path(db, [rn, "病理生理学"])
            db.commit()
            plain = categories.resolve_category_path(db, [rn, "生理学"])
            db.commit()
            # 病理生理学 ≠ 生理学：只能是「相关」，绝不能自动合并
            self.assertNotEqual(path_phys.id, plain.id)
            self.assertEqual(plain.name, "生理学")
            self.assertIsNone(plain.merged_into_id)

            nerve = categories.resolve_category_path(db, [rn, "神经系统"])
            db.commit()
            nerve_disease = categories.resolve_category_path(db, [rn, "神经系统疾病"])
            db.commit()
            self.assertNotEqual(nerve.id, nerve_disease.id)

            human = categories.resolve_category_path(db, [rn, "人体生理学"])
            db.commit()
            plant = categories.resolve_category_path(db, [rn, "植物生理学"])
            db.commit()
            self.assertNotEqual(human.id, plant.id, "人体生理学与植物生理学不是同义")

            # 上下位：呼吸生理学是人体生理学的子领域，也不能自动并成同一个节点
            resp = categories.resolve_category_path(db, [rn, "呼吸生理学"])
            db.commit()
            self.assertNotEqual(human.id, resp.id)

            # 关系标签：后缀相近只能是 suffix 候选，而不是 same
            self.assertEqual(categories.relation_between(path_phys, plain), "suffix")
            # 自动匹配（不允许后缀候选）不会把 生理学 吸到 病理生理学
            match, how = categories._match_sibling([path_phys], "生理学")
            self.assertIsNone(match, f"后缀不能自动复用，实际命中方式={how}")
            # 但候选查询仍能找到它（供人工判断）
            cands = categories.suffix_candidate_siblings(db, path_phys.parent_id, "生理学")
            self.assertIn(path_phys.id, [c.id for c in cands])
        finally:
            self._cleanup(db, root.id)

    def test_41_explicit_alias_still_reuses(self):
        db = SessionLocal()
        root = self._root(db)
        try:
            rn = root.name
            a = categories.resolve_category_path(
                db, [rn, "人体生理学"], aliases=["人体生理"]
            )
            db.commit()
            b = categories.resolve_category_path(db, [rn, "人体生理"])
            db.commit()
            self.assertEqual(a.id, b.id, "显式别名仍应复用同一分类")
            self.assertIn("人体生理", categories.get_aliases(a))
        finally:
            self._cleanup(db, root.id)

    def test_42_local_heuristic_does_not_auto_merge_suffix(self):
        # 两字泛后缀（理学）不应产生臆造父级
        suffix, _ = category_optimizer._common_suffix(
            ["病理学", "药理学", "生理学"]
        )
        self.assertEqual(suffix, "", "「理学」这类两字泛后缀不应作为父级")

        # 同父级后缀相近的后缀不应进入自动操作，只能进入 review 候选
        db = SessionLocal()
        root = self._root(db)
        try:
            rn = root.name
            a = categories.resolve_category_path(db, [rn, "病理生理学"])
            b = categories.resolve_category_path(db, [rn, "生理学"])
            db.commit()
            plan = category_optimizer.build_local_plan(db)
            op_merge_ids = set()
            for op in plan["operations"]:
                if op["type"] == "merge":
                    op_merge_ids.update(op.get("category_ids") or [])
            self.assertNotIn(a.id, op_merge_ids)
            self.assertNotIn(b.id, op_merge_ids)
            review_pairs = [
                set(r.get("category_ids") or [])
                for r in plan.get("review", [])
                if r.get("type") == "merge_candidate"
            ]
            self.assertIn({a.id, b.id}, review_pairs)
        finally:
            self._cleanup(db, root.id)

    def test_43_undo_refused_when_state_changed_after_apply(self):
        db = SessionLocal()
        try:
            parent = KnowledgeCategory(
                name="冲突父级" + uuid.uuid4().hex[:6], parent_id=None,
                created_by="manual",
            )
            db.add(parent)
            db.flush()
            a = KnowledgeCategory(
                name="冲突子A" + uuid.uuid4().hex[:4], parent_id=None,
                created_by="manual",
            )
            b = KnowledgeCategory(
                name="冲突子B" + uuid.uuid4().hex[:4], parent_id=None,
                created_by="manual",
            )
            db.add_all([a, b])
            db.commit()
            p_id, a_id, b_id = parent.id, a.id, b.id
        finally:
            db.close()

        token = _admin_token()
        apply_resp = client.post(
            "/api/admin/agent/categories/optimize/apply",
            cookies=support.auth_cookies(token),
            json={
                "plan": {
                    "source": "manual",
                    "summary": "撤销冲突测试",
                    "operations": [
                        {"type": "move", "category_ids": [a_id, b_id],
                         "target_parent_id": p_id, "reason": "测试移动"}
                    ],
                }
            },
        )
        self.assertEqual(apply_resp.status_code, 200, apply_resp.text)
        op_id = apply_resp.json()["operation_id"]

        # 应用之后人工改动一个受影响分类（模拟新的手工调整）
        db = SessionLocal()
        try:
            cat = db.get(KnowledgeCategory, a_id)
            cat.name = "冲突子A-手工改名"
            db.commit()
        finally:
            db.close()

        undo = client.post(
            f"/api/admin/agent/categories/operations/{op_id}/undo",
            cookies=support.auth_cookies(token),
        )
        self.assertEqual(undo.status_code, 409, undo.text)
        self.assertIn("拒绝撤销", undo.text)

        # 撤销被拒绝后：人工改名保留、整理仍为 applied、结构未被强制覆盖
        db = SessionLocal()
        try:
            cat = db.get(KnowledgeCategory, a_id)
            self.assertEqual(cat.name, "冲突子A-手工改名")
            self.assertEqual(cat.parent_id, p_id)
            op = db.get(CategoryOperation, op_id)
            self.assertEqual(op.status, "applied")
            # 清理：子分类与父级、镜像文件夹
            for cid in (a_id, b_id, p_id):
                for folder in db.query(LibraryFolder).filter(
                    LibraryFolder.category_id == cid
                ).all():
                    db.delete(folder)
                c = db.get(KnowledgeCategory, cid)
                if c is not None:
                    db.delete(c)
            db.commit()
        finally:
            db.close()


    def test_44_migration_backfills_primary_links_idempotently(self):
        from app.database import run_v180_migrations

        _f, did = _upload_and_process("迁移补齐测试：呼吸与循环的相互影响。")
        db = SessionLocal()
        try:
            link_cat = db.get(Document, did).category_id
            db.query(DocumentCategoryLink).filter(
                DocumentCategoryLink.document_id == did
            ).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()

        # 连续执行两次迁移：补齐主关联且可重复执行
        run_v180_migrations()
        run_v180_migrations()

        db = SessionLocal()
        try:
            primary = (
                db.query(DocumentCategoryLink)
                .filter(
                    DocumentCategoryLink.document_id == did,
                    DocumentCategoryLink.is_primary == True,  # noqa: E712
                )
                .all()
            )
            self.assertEqual(len(primary), 1, "迁移应补齐且只补一条主关联")
            self.assertEqual(primary[0].category_id, link_cat)
            self.assertEqual(primary[0].source, "backfill")
        finally:
            db.close()

    def test_45_mirror_adopts_existing_same_folder(self):
        db = SessionLocal()
        try:
            cat = KnowledgeCategory(
                name="收养测试分类" + uuid.uuid4().hex[:6], parent_id=None,
                created_by="manual",
            )
            db.add(cat)
            db.flush()
            folder = LibraryFolder(name=cat.name, parent_id=None, category_id=None)
            db.add(folder)
            db.commit()
            cat_id, folder_id = cat.id, folder.id

            mirrored = categories.mirror_folder(db, cat)
            db.commit()
            self.assertEqual(mirrored.id, folder_id, "应复用同名未关联文件夹")
            self.assertEqual(mirrored.category_id, cat_id)
            dup = db.query(LibraryFolder).filter(
                LibraryFolder.name == cat.name
            ).count()
            self.assertEqual(dup, 1, "不应再新建重复镜像文件夹")

            db.delete(mirrored)
            db.flush()
            db.delete(db.get(KnowledgeCategory, cat_id))
            db.commit()
        finally:
            db.close()

    def test_46_locked_descendant_blocks_auto_move_and_merge(self):
        """父级未锁定、但子分类锁定：自动移动 / 合并必须整体跳过。"""
        db = SessionLocal()
        try:
            target = KnowledgeCategory(
                name="锁保护目标" + uuid.uuid4().hex[:6], parent_id=None,
                created_by="manual",
            )
            parent = KnowledgeCategory(
                name="锁保护父" + uuid.uuid4().hex[:6], parent_id=None,
                created_by="manual",
            )
            db.add_all([target, parent])
            db.flush()
            child = KnowledgeCategory(
                name="锁保护子" + uuid.uuid4().hex[:6], parent_id=parent.id,
                created_by="manual", locked=True,
            )
            db.add(child)
            db.commit()
            target_id, parent_id, child_id = target.id, parent.id, child.id

            move_plan = category_optimizer.validate_plan(
                db,
                {
                    "operations": [
                        {"type": "move", "category_ids": [parent_id],
                         "target_parent_id": target_id, "reason": "测试"}
                    ]
                },
            )
            self.assertEqual(move_plan["operations"], [], "有锁定子分类时不应自动移动")
            self.assertTrue(
                any("锁定子分类" in (s.get("reason") or "") for s in move_plan["skipped"]),
                move_plan,
            )

            merge_plan = category_optimizer.validate_plan(
                db,
                {
                    "operations": [
                        {"type": "merge", "category_ids": [parent_id],
                         "target_id": target_id, "reason": "测试"}
                    ]
                },
            )
            self.assertEqual(merge_plan["operations"], [], "有锁定子分类时不应自动合并")
            self.assertTrue(
                any("锁定子分类" in (s.get("reason") or "") for s in merge_plan["skipped"]),
                merge_plan,
            )

            # 结构未被改动
            self.assertIsNone(db.get(KnowledgeCategory, parent_id).parent_id)
            self.assertEqual(db.get(KnowledgeCategory, child_id).parent_id, parent_id)
        finally:
            for cid in (child_id, parent_id, target_id):
                for folder in (
                    db.query(LibraryFolder).filter(LibraryFolder.category_id == cid).all()
                ):
                    db.delete(folder)
                c = db.get(KnowledgeCategory, cid)
                if c is not None:
                    db.delete(c)
            db.commit()
            db.close()

    def test_47_apply_revalidates_lock_after_preview(self):
        """预览生成后若分类被人工锁定，应用时必须重新校验并拒绝移动。"""
        db = SessionLocal()
        try:
            target = KnowledgeCategory(
                name="重校验目标" + uuid.uuid4().hex[:6], parent_id=None,
                created_by="manual",
            )
            a = KnowledgeCategory(
                name="重校验分类" + uuid.uuid4().hex[:6], parent_id=None,
                created_by="manual",
            )
            db.add_all([target, a])
            db.commit()
            target_id, a_id = target.id, a.id

            plan = category_optimizer.validate_plan(
                db,
                {
                    "operations": [
                        {"type": "move", "category_ids": [a_id],
                         "target_parent_id": target_id, "reason": "测试"}
                    ]
                },
            )
            self.assertEqual(len(plan["operations"]), 1, plan)

            # 预览之后人工锁定 → 应用时重新校验应跳过
            db.get(KnowledgeCategory, a_id).locked = True
            db.commit()

            record = category_optimizer.apply_plan(db, plan, kind="test_revalidate")
            self.assertIsNone(
                db.get(KnowledgeCategory, a_id).parent_id,
                "锁定后应用不应再移动分类",
            )
            self.assertTrue(
                any("锁定" in (s.get("reason") or "") for s in (record.skipped or [])),
                record.skipped,
            )
        finally:
            for cid in (a_id, target_id):
                for folder in (
                    db.query(LibraryFolder).filter(LibraryFolder.category_id == cid).all()
                ):
                    db.delete(folder)
                c = db.get(KnowledgeCategory, cid)
                if c is not None:
                    db.delete(c)
            db.commit()
            db.close()

    def test_48_category_move_and_merge_do_not_widen_ai_access(self):
        """移动 / 合并分类只改元数据，不改变文件 AI 排除与授权范围（隐私边界）。"""
        from app.services import access

        file_id, doc_id = _upload_and_process(
            "人体生理学 细胞膜离子通道与动作电位的内容。", "权限边界.md"
        )
        db = SessionLocal()
        try:
            doc = db.get(Document, doc_id)
            lib = db.get(LibraryFile, file_id)
            lib.ai_excluded = True  # 用户把该文件排除出 AI 处理
            root = self._root(db)
            root_id, root_name = root.id, root.name
            doc_cat = categories.resolve_category_path(db, [root_name, "权限文档分类"])
            move_parent = categories.resolve_category_path(db, [root_name, "权限父级"])
            merge_target = categories.resolve_category_path(db, [root_name, "合并目标"])
            db.commit()
            doc.category_id = doc_cat.id
            db.commit()
            doc_cat_id = doc_cat.id
            move_parent_id = move_parent.id
            merge_target_id = merge_target.id
            self.assertFalse(access.file_ai_allowed(db, file_id))
            self.assertFalse(access.document_ai_allowed(db, doc))
        finally:
            db.close()

        auth = support.auth_cookies(_admin_token())
        # 移动：把文档所在分类挂到父级下
        r = client.put(
            f"/api/admin/agent/categories/{doc_cat_id}/move",
            cookies=auth,
            json={"parent_id": move_parent_id},
        )
        self.assertEqual(r.status_code, 200, r.text)
        # 合并：把这些分类合并到目标分类（元数据层面）
        r2 = client.post(
            f"/api/admin/agent/categories/{merge_target_id}/merge",
            cookies=auth,
            json={"target_ids": [doc_cat_id]},
        )
        self.assertEqual(r2.status_code, 200, r2.text)

        # 移动 + 合并之后：文件 AI 排除标记仍为真，授权判定仍为否
        check = SessionLocal()
        try:
            lib2 = check.get(LibraryFile, file_id)
            self.assertTrue(lib2.ai_excluded, "分类移动 / 合并不得清除文件 AI 排除标记")
            doc2 = check.query(Document).filter(Document.library_file_id == file_id).first()
            self.assertIsNotNone(doc2)
            self.assertFalse(access.file_ai_allowed(check, file_id))
            self.assertFalse(access.document_ai_allowed(check, doc2))
            # 分类镜像文件夹也不得被自动禁用 AI
            for f in (
                check.query(LibraryFolder)
                .filter(LibraryFolder.category_id.in_([doc_cat_id, move_parent_id, merge_target_id]))
                .all()
            ):
                self.assertFalse(f.ai_disabled, "分类镜像文件夹不应被自动禁用 AI")
        finally:
            check.close()

        # 清理本次建立的分类子树与镜像文件夹（测试库最终丢弃，容忍孤儿关联）
        clean = SessionLocal()
        try:
            subtree = categories.descendants(clean, root_id)
            for c in subtree:
                for folder in clean.query(LibraryFolder).filter(
                    LibraryFolder.category_id == c.id
                ).all():
                    clean.delete(folder)
            for c in subtree:
                clean.delete(c)
            root2 = clean.get(KnowledgeCategory, root_id)
            if root2 is not None:
                clean.delete(root2)
            clean.commit()
        except Exception:
            clean.rollback()
        finally:
            clean.close()


def _count_categories() -> int:
    db = SessionLocal()
    try:
        return len(categories.flat_tree_entries(db))
    finally:
        db.close()


if __name__ == "__main__":
    unittest.main()
