# -*- coding: utf-8 -*-
"""真实 DeepSeek 分类能力探针（虚拟资料 + 隔离临时库，不碰生产数据）。

    docker exec chenji_hub_backend python scripts/ops_classify_probe.py

* 在临时 SQLite 中构造与真实场景类似的「平级生理学分类 + 虚拟摘要」；
* 调用真实的 AI 整理方案（build_ai_plan），让模型判断哪些应形成父子层级；
* 结果再经过正式校验（validate_plan）生成预览，不写回任何生产数据；
* 调用前按官方单价估算，超过 $0.01 直接停止，不重复调用。
"""
import json
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="chl_classify_")
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/t.db"
os.environ["DATA_DIR"] = TMP

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)
if os.getcwd() not in sys.path:
    sys.path.insert(0, os.getcwd())

from app.database import Base, SessionLocal, engine  # noqa: E402
import app.kb_models as kb  # noqa: E402
from app.services import ai_client, category_optimizer, llm  # noqa: E402

COST_CAP_USD = 0.01

# 虚拟资料：刻意给成「平级」状态，观察真实模型能否识别上下位关系。
SEED = [
    ("生物学", "研究生命现象、生命活动规律，以及生物体结构与功能的学科总称。"),
    ("人体生理学", "研究正常人体的功能活动及其机制，是生理学的核心分支。"),
    ("体液与电解质调节", "研究人体内水与钠钾钙等电解质平衡及肾脏调节机制。"),
    ("感觉器官生理学", "研究视觉、听觉、前庭与躯体感觉等感受器的换能与编码。"),
    ("呼吸生理学", "研究肺通气、气体交换、氧和二氧化碳运输与呼吸调节。"),
    ("内分泌生理学", "研究激素分泌、作用机制以及下丘脑—垂体—靶腺轴调节。"),
    ("能量代谢与体温调节", "研究机体能量代谢、产热散热与体温调定点调节。"),
    ("神经系统生理学", "研究神经元兴奋、突触传递、感觉运动整合与自主神经功能。"),
]


def main() -> int:
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        for name, summary in SEED:
            cat = kb.KnowledgeCategory(name=name, created_by="manual", locked=False)
            db.add(cat)
            db.flush()
            db.add(
                kb.Document(
                    title=name,
                    original_name=f"{name}.md",
                    ext="md",
                    parse_status="ok",
                    category_id=cat.id,
                    full_text=summary,
                    char_count=len(summary),
                )
            )
        db.commit()

        if not llm.is_configured():
            print(json.dumps({"ok": False, "reason": "AI 未配置"}, ensure_ascii=False))
            return 2

        # 预检：按「输入上限 + 最大输出」估算，超过 $0.01 不调用。
        est_in = 9000
        est_cost = ai_client.estimate_cost_usd(est_in, 1200)
        if est_cost > COST_CAP_USD:
            print(json.dumps({
                "ok": False,
                "reason": f"预估费用 ${est_cost:.4f} 超过上限 ${COST_CAP_USD}",
            }, ensure_ascii=False))
            return 4

        plan = category_optimizer.build_ai_plan(db)
        preview = category_optimizer.validate_plan(db, plan)
        usage = plan.get("usage") or {}
        out = {
            "ok": True,
            "probe_db": TMP,
            "model": llm.model_name() if hasattr(llm, "model_name") else "",
            "summary": plan.get("summary", ""),
            "raw_operations": plan.get("operations", []),
            "preview_operations": preview.get("operations", []),
            "preview_skipped": preview.get("skipped", []),
            "usage": usage,
            "cost_cap_usd": COST_CAP_USD,
        }
        print(json.dumps(out, ensure_ascii=False))
        real_cost = float(usage.get("estimated_cost") or 0.0)
        return 0 if real_cost <= COST_CAP_USD else 5
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
