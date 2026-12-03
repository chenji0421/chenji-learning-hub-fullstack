"""v1.9.0 全库知识分类整理。

职责：
* 分析现有分类树，生成「整理方案」（合并近义、修正错误平级、建立上下级）；
* 预览模式展示调整前后的路径、涉及文件数与原因，等待用户一次性确认；
* 应用时在事务内执行，写入审计记录与撤销快照；可整体撤销；
* 只调整分类元数据、分类关联与展示文件夹，绝不移动 / 删除原始资料文件。

两种方案来源：
* local —— 本地启发式（不消耗 API）：同父级近义合并 + 顶层共同后缀收拢；
* ai    —— 复用 DeepSeek 理解学科结构（走跨进程预算，真实计费）；
          模型只给建议，所有 id / 移动合法性都在后端重新校验。
"""
from __future__ import annotations

import json
from collections import defaultdict

from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    KnowledgeNote,
    LibraryFile,
    LibraryFolder,
    utcnow,
)
from app.services import ai_client, budget, categories, ingest, llm
from app.kb_models import (
    CategoryOperation,
    Document,
    DocumentCategoryLink,
    KnowledgeCategory,
)

ALLOWED_TYPES = {"move", "merge", "rename", "create_parent"}


def _doc_count_map(db: Session) -> dict[int, int]:
    return categories.document_counts(db)


def _category_dict(db: Session, counts: dict[int, int]) -> list[dict]:
    return [
        {
            "id": e["id"],
            "name": e["name"],
            "parent_id": e["parent_id"],
            "path": e["path"],
            "aliases": e["aliases"],
            "locked": e["locked"],
            "document_count": counts.get(e["id"], 0),
        }
        for e in categories.flat_tree_entries(db)
    ]


# ---------------------------------------------------------------------------
# 本地启发式方案
# ---------------------------------------------------------------------------
def _common_suffix(names: list[str]) -> tuple[str, list[str]]:
    """找出被至少 3 个名称共享、最长的非通用公共后缀（仅供候选）。

    例：呼吸生理学 / 内分泌生理学 / 感觉器官生理学 / 人体生理学
    → ("生理学", 这 4 个名称)。「学」「系统」等通用词不参与。

    后缀长度下限为 3：像「理学」「化学」这类两字尾巴过于宽泛，
    很容易把不同学科错误归到同一个臆造父级下（如 病理学+药理学+生理学
    → 「理学」）。长度不足的公共后缀不产生建议。
    """
    normed = [categories.norm(n) for n in names if categories.norm(n)]
    if len(normed) < 3:
        return "", []
    candidates: set[str] = set()
    for n in normed:
        for size in range(3, min(8, len(n)) + 1):
            suffix = n[-size:]
            if suffix in categories._GENERIC_SUFFIXES:
                continue
            candidates.add(suffix)
    best = ("", [])
    for suffix in candidates:
        group = [n for n in normed if n.endswith(suffix)]
        if len(group) < 3:
            continue
        # 更长、覆盖更多优先；长度相同时取覆盖多者
        if (len(suffix), len(group)) > (len(best[0]), len(best[1])):
            best = (suffix, group)
    return best


def build_local_plan(db: Session) -> dict:
    counts = _doc_count_map(db)
    cats = categories.active_categories(db)
    ops: list[dict] = []
    skipped: list[dict] = []
    # 低置信度候选：后缀相近或需新建父级这类语义不确定的调整，只做建议，
    # 默认不并入自动方案，避免把不同学科（生理学/病理生理学）错误合并。
    review: list[dict] = []

    by_parent: dict[int | None, list[KnowledgeCategory]] = defaultdict(list)
    for c in cats:
        by_parent[c.parent_id].append(c)

    # 1) 同父级处理：只有「显式别名重合」才自动合并；
    #    仅后缀相近的只作为低置信度候选，交由人工判断同义 / 上下位 / 相关。
    merged_ids: set[int] = set()
    for parent, siblings in by_parent.items():
        checked: set[tuple[int, int]] = set()
        for i, a in enumerate(siblings):
            for b in siblings[i + 1 :]:
                pair = (a.id, b.id)
                if pair in checked:
                    continue
                checked.add(pair)
                if a.id in merged_ids or b.id in merged_ids:
                    continue
                na, nb = categories.norm(a.name), categories.norm(b.name)
                alias_overlap = (categories._names_of(a) & categories._names_of(b)) - {
                    ""
                }
                suffix_only = (
                    not alias_overlap
                    and categories._suffix_near(na, nb)
                )
                if not alias_overlap and not suffix_only:
                    continue
                if suffix_only:
                    # 后缀相近 ≠ 同义：生理学/病理生理学、神经系统/神经系统疾病、
                    # 人体生理学/呼吸生理学 都可能是上下位或相关关系，不能自动合并。
                    if not (a.locked or b.locked):
                        review.append(
                            {
                                "type": "merge_candidate",
                                "category_ids": [a.id, b.id],
                                "relation": "suffix",
                                "before_paths": [
                                    categories.category_path_of(db, a.id),
                                    categories.category_path_of(db, b.id),
                                ],
                                "reason": (
                                    f"「{a.name}」与「{b.name}」名称后缀相近，"
                                    "但可能是同义 / 上下位 / 相关等不同关系，"
                                    "请结合资料内容确认后再决定是否合并（未自动纳入方案）"
                                ),
                            }
                        )
                    continue
                if a.locked or b.locked:
                    skipped.append(
                        {
                            "type": "merge",
                            "category_ids": [a.id, b.id],
                            "reason": "存在锁定分类，跳过自动合并",
                        }
                    )
                    continue
                # 显式别名重合 → 同一分类的概率高，保留人工创建优先
                keep, drop = sorted(
                    (a, b),
                    key=lambda c: (
                        0 if c.created_by == "manual" else 1,
                        -counts.get(c.id, 0),
                        c.id,
                    ),
                )[0], None
                drop = b if keep is a else a
                merged_ids.add(drop.id)
                ops.append(
                    {
                        "type": "merge",
                        "category_ids": [drop.id],
                        "target_id": keep.id,
                        "reason": f"同一上级下的分类「{drop.name}」与「{keep.name}」共享别名，判定为重复，建议合并",
                    }
                )

    # 2) 顶层共同后缀收拢：仅当已存在同名父级时才自动挂靠；
    #    需要「新建父级」的只作为低置信度建议，避免臆造出「理学」这类宽泛父级。
    tops = [c for c in cats if c.parent_id is None and c.id not in merged_ids]
    if len(tops) >= 3:
        suffix, group_norm = _common_suffix([c.name for c in tops])
        if suffix:
            group = [
                c
                for c in tops
                if categories.norm(c.name).endswith(suffix)
                and categories.norm(c.name) != suffix
            ]
            if len(group) >= 3:
                locked = [c for c in group if c.locked]
                movable = [c for c in group if not c.locked]
                if locked:
                    skipped.append(
                        {
                            "type": "create_parent",
                            "category_ids": [c.id for c in locked],
                            "reason": "锁定分类不参与父级调整",
                        }
                    )
                existing_parent = next(
                    (
                        c
                        for c in cats
                        if categories.norm(c.name) == suffix
                        and c.id not in {m.id for m in movable}
                    ),
                    None,
                )
                if existing_parent is not None and len(movable) >= 1:
                    ops.append(
                        {
                            "type": "move",
                            "category_ids": [c.id for c in movable],
                            "target_parent_id": existing_parent.id,
                            "reason": (
                                f"这些顶层分类都围绕「{existing_parent.name}」，"
                                "应归入该已有分类之下"
                            ),
                        }
                    )
                elif len(movable) >= 3:
                    review.append(
                        {
                            "type": "create_parent_candidate",
                            "name": suffix,
                            "category_ids": [c.id for c in movable],
                            "before_paths": [
                                categories.category_path_of(db, c.id)
                                for c in movable
                            ],
                            "reason": (
                                f"多个顶层分类共享「{suffix}」主题，可考虑建立共同父级；"
                                "但仅凭后缀无法确认是否同一学科，未自动纳入方案，请人工判断"
                            ),
                        }
                    )

    return {
        "source": "local",
        "summary": f"本地分析发现 {len(ops)} 项可安全调整的分类结构"
        + (f"，另有 {len(review)} 项低置信度候选需人工判断" if review else "")
        + (f"，{len(skipped)} 项因锁定跳过" if skipped else ""),
        "operations": ops[: settings.category_optimize_max_ops],
        "review": review[: settings.category_optimize_max_ops],
        "skipped": skipped,
        "usage": {},
    }


# ---------------------------------------------------------------------------
# AI 方案（真实模型，预算受控）
# ---------------------------------------------------------------------------
def _doc_samples(db: Session, max_docs: int = 40, chars: int = 180) -> list[dict]:
    rows = (
        db.query(Document)
        .filter(Document.category_id != None)  # noqa: E711
        .order_by(Document.updated_at.desc())
        .limit(max_docs)
        .all()
    )
    out = []
    for doc in rows:
        summary = ""
        note = db.get(KnowledgeNote, doc.ai_note_id) if doc.ai_note_id else None
        if note is not None:
            summary = (note.summary or "")[:chars]
        if not summary:
            summary = (doc.full_text or "")[:chars]
        out.append(
            {
                "document_id": doc.id,
                "title": doc.title or doc.original_name,
                "category_id": doc.category_id,
                "summary": summary,
            }
        )
    return out


def build_ai_plan(db: Session) -> dict:
    """调用真实模型生成整理方案；失败时抛出可读异常，由路由降级到本地方案。"""
    if not llm.is_configured():
        raise llm.LLMNotConfigured("AI 未配置")
    counts = _doc_count_map(db)
    cat_rows = _category_dict(db, counts)
    samples = _doc_samples(db)
    system = (
        "你是知识体系架构师。根据现有分类树和资料摘要，找出：重复分类、近义分类、"
        "错误的平级关系（主题本应是某已有分类的子领域）、可合并类别、过度细分的目录。"
        "输出整理方案。硬性规则：\n"
        "1. 只能使用给定的分类 id，不得编造；\n"
        "2. 不得修改 locked=true 的分类；\n"
        "3. 合并时 target_id 必须是另一个已有分类；\n"
        "4. 不得制造循环父子关系，分类最多 4 级；\n"
        "5. 只调整分类结构，不要建议删除原始资料；\n"
        "6. 无法确定时宁可不调整；宁少勿多。\n"
        "7. 必须先区分四种关系，再决定操作：\n"
        "   - 同义：含义相同、仅措辞不同 → 可用 merge；\n"
        "   - 上下位：A 是 B 的下级领域（如 呼吸生理学 是 人体生理学 的子领域）"
        " → 用 move 挂到父级下，绝不能 merge；\n"
        "   - 相关：主题相关但范围不同（如 神经系统 与 神经系统疾病、"
        " 生理学 与 病理生理学）→ 不得 merge，可保留并建立关联；\n"
        "   - 独立：不同学科或同名异义（如 编程/Java 与 地区/爪哇）→ 不得合并。\n"
        "8. 名称后缀相近（如共享「生理学」）只能作为怀疑线索，"
        "必须结合资料摘要确认确属同一范围才可 merge，否则不要操作。\n"
        "只输出 JSON。"
    )
    user = (
        f"现有分类树（JSON）：\n{json.dumps(cat_rows, ensure_ascii=False)[:6000]}\n\n"
        f"资料摘要（最多 {len(samples)} 篇，JSON）：\n"
        f"{json.dumps(samples, ensure_ascii=False)[:9000]}\n\n"
        "返回 JSON：\n"
        '{"summary": "整体说明", "operations": [\n'
        '  {"type": "move", "category_ids": [3], "target_parent_id": 2, "reason": "..."},\n'
        '  {"type": "merge", "category_ids": [4], "target_id": 2, "reason": "..."},\n'
        '  {"type": "rename", "category_id": 5, "name": "新名称", "reason": "..."},\n'
        '  {"type": "create_parent", "name": "新父分类", "category_ids": [6, 7], "reason": "..."}\n'
        "]}"
    )
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    input_chars = sum(len(m["content"]) for m in messages)
    est_in = max(1, int(input_chars * 0.6))
    max_tokens = 1200
    rid, reason = budget.reserve(
        db,
        owner="category_optimize",
        tokens=est_in + max_tokens,
        cost=ai_client.estimate_cost_usd(est_in, max_tokens),
        max_active=max(1, settings.ai_max_concurrency),
        kind="background",
    )
    if not rid:
        raise ingest.BudgetPaused(reason or "今日 AI 预算已达上限，暂不能进行 AI 分析")
    usage_info = {}
    try:
        result = llm.complete_sync(
            messages, max_tokens=max_tokens, temperature=0.1
        )
    except Exception:
        budget.release(db, rid)
        raise
    total = ingest._record_usage(db, result.usage, "category_optimize")
    db.commit()
    budget.release(db, rid)
    usage_info = {
        "tokens": total,
        "estimated_cost": ai_client.estimate_cost_usd(
            int((result.usage or {}).get("prompt_tokens") or 0),
            int((result.usage or {}).get("completion_tokens") or 0),
            int((result.usage or {}).get("prompt_cache_hit_tokens") or 0),
        ),
    }
    data = llm.extract_json(result.content)
    if not isinstance(data, dict):
        raise ValueError("模型未返回可解析的整理方案")
    ops = data.get("operations") if isinstance(data.get("operations"), list) else []
    return {
        "source": "ai",
        "summary": str(data.get("summary") or "AI 分析完成")[:1000],
        "operations": ops[: settings.category_optimize_max_ops],
        "skipped": [],
        "usage": usage_info,
    }


# ---------------------------------------------------------------------------
# 方案校验 + 预览
# ---------------------------------------------------------------------------
def _cat(db: Session, cid) -> KnowledgeCategory | None:
    try:
        return db.get(KnowledgeCategory, int(cid))
    except (TypeError, ValueError):
        return None


def _path_after(db: Session, cat: KnowledgeCategory, parent_id: int | None) -> list[str]:
    if parent_id is None:
        return [cat.name]
    parent_path = categories.category_path_of(db, parent_id)
    return parent_path + [cat.name]


def validate_plan(db: Session, raw_plan: dict) -> dict:
    """校验并展开方案。非法项进入 skipped，不中断整个方案。"""
    counts = _doc_count_map(db)
    operations: list[dict] = []
    skipped: list[dict] = list(raw_plan.get("skipped") or [])
    for raw in raw_plan.get("operations") or []:
        if not isinstance(raw, dict):
            continue
        op_type = str(raw.get("type") or "").strip()
        if op_type not in ALLOWED_TYPES:
            skipped.append({"type": op_type or "unknown", "reason": "不支持的操作类型"})
            continue
        reason = str(raw.get("reason") or "")[:500]

        # 方案可能来自预览的展开结果（只有 items）或原始模型输出（category_ids）
        raw_ids = list(raw.get("category_ids") or [])
        if not raw_ids:
            raw_ids = [
                it.get("category_id")
                for it in (raw.get("items") or [])
                if isinstance(it, dict) and it.get("category_id") is not None
            ]

        if op_type == "move":
            target_parent = raw.get("target_parent_id")
            parent = _cat(db, target_parent) if target_parent is not None else None
            if target_parent is not None and parent is None:
                skipped.append({"type": "move", "reason": "目标父分类不存在"})
                continue
            moved: list[dict] = []
            bad: list[dict] = []
            for cid in raw_ids:
                cat = _cat(db, cid)
                if cat is None:
                    bad.append({"category_id": cid, "reason": "分类不存在"})
                    continue
                if cat.locked:
                    bad.append({"category_id": cat.id, "reason": "分类已锁定"})
                    continue
                if categories.has_locked_descendant(db, cat.id):
                    bad.append(
                        {
                            "category_id": cat.id,
                            "reason": "分类下有锁定子分类，跳过自动移动以保护锁定归属",
                        }
                    )
                    continue
                ok, why = categories.can_move(db, cat.id, parent.id if parent else None)
                if not ok:
                    bad.append({"category_id": cat.id, "reason": why})
                    continue
                before = categories.category_path_of(db, cat.id)
                after = _path_after(
                    db, cat, parent.id if parent else None
                )
                if before == after:
                    continue
                moved.append(
                    {
                        "category_id": cat.id,
                        "before_path": before,
                        "after_path": after,
                        "document_count": counts.get(cat.id, 0),
                    }
                )
            if moved:
                operations.append(
                    {
                        "type": "move",
                        "category_ids": [m["category_id"] for m in moved],
                        "target_parent_id": parent.id if parent else None,
                        "target_path": categories.category_path_of(db, parent.id)
                        if parent
                        else [],
                        "items": moved,
                        "document_count": sum(m["document_count"] for m in moved),
                        "reason": reason,
                    }
                )
            skipped.extend({"type": "move", **b} for b in bad)

        elif op_type == "merge":
            target = _cat(db, raw.get("target_id"))
            if target is None:
                skipped.append({"type": "merge", "reason": "合并目标不存在"})
                continue
            merged: list[dict] = []
            bad: list[dict] = []
            for cid in raw_ids:
                if str(cid) == str(target.id):
                    continue
                cat = _cat(db, cid)
                if cat is None:
                    bad.append({"category_id": cid, "reason": "分类不存在"})
                    continue
                if cat.locked or target.locked:
                    bad.append({"category_id": cat.id, "reason": "分类已锁定"})
                    continue
                if categories.has_locked_descendant(db, cat.id):
                    bad.append(
                        {
                            "category_id": cat.id,
                            "reason": "分类下有锁定子分类，跳过自动合并以保护锁定归属",
                        }
                    )
                    continue
                if target.id in {d.id for d in categories.descendants(db, cat.id)}:
                    bad.append(
                        {"category_id": cat.id, "reason": "不能合并到自己的子分类"}
                    )
                    continue
                before = categories.category_path_of(db, cat.id)
                relation = categories.relation_between(cat, target)
                merged.append(
                    {
                        "category_id": cat.id,
                        "before_path": before,
                        "after_path": categories.category_path_of(db, target.id),
                        "document_count": counts.get(cat.id, 0),
                        "relation": relation,
                        # 后缀相近但无显式别名重合：提示人工重点核对
                        "low_confidence": relation == "suffix",
                    }
                )
            if merged:
                operations.append(
                    {
                        "type": "merge",
                        "category_ids": [m["category_id"] for m in merged],
                        "target_id": target.id,
                        "target_path": categories.category_path_of(db, target.id),
                        "items": merged,
                        "document_count": sum(m["document_count"] for m in merged),
                        "reason": reason,
                    }
                )
            skipped.extend({"type": "merge", **b} for b in bad)

        elif op_type == "rename":
            cat = _cat(db, raw.get("category_id"))
            if cat is None:
                skipped.append({"type": "rename", "reason": "分类不存在"})
                continue
            if cat.locked:
                skipped.append(
                    {"type": "rename", "category_id": cat.id, "reason": "分类已锁定"}
                )
                continue
            if categories.has_locked_descendant(db, cat.id):
                skipped.append(
                    {
                        "type": "rename",
                        "category_id": cat.id,
                        "reason": "分类下有锁定子分类，跳过自动重命名以保护其路径",
                    }
                )
                continue
            new_name = categories.clean_name(str(raw.get("name") or ""))
            if not new_name or new_name == cat.name:
                continue
            before = categories.category_path_of(db, cat.id)
            after = before[:-1] + [new_name]
            operations.append(
                {
                    "type": "rename",
                    "category_id": cat.id,
                    "name": new_name,
                    "before_path": before,
                    "after_path": after,
                    "document_count": counts.get(cat.id, 0),
                    "reason": reason,
                }
            )

        elif op_type == "create_parent":
            name = categories.clean_name(str(raw.get("name") or ""))
            if not name:
                skipped.append({"type": "create_parent", "reason": "父分类名称为空"})
                continue
            children: list[dict] = []
            bad: list[dict] = []
            for cid in raw_ids:
                cat = _cat(db, cid)
                if cat is None:
                    bad.append({"category_id": cid, "reason": "分类不存在"})
                    continue
                if cat.locked:
                    bad.append({"category_id": cat.id, "reason": "分类已锁定"})
                    continue
                if categories.has_locked_descendant(db, cat.id):
                    bad.append(
                        {
                            "category_id": cat.id,
                            "reason": "分类下有锁定子分类，跳过自动建立父级以保护其路径",
                        }
                    )
                    continue
                if categories.depth_of(db, cat.id) + 1 > categories.MAX_DEPTH:
                    bad.append(
                        {"category_id": cat.id, "reason": "超过最大分类深度"}
                    )
                    continue
                children.append(
                    {
                        "category_id": cat.id,
                        "before_path": categories.category_path_of(db, cat.id),
                        "after_path": [name] + categories.category_path_of(db, cat.id),
                        "document_count": counts.get(cat.id, 0),
                    }
                )
            if len(children) < 2:
                skipped.append(
                    {"type": "create_parent", "reason": "可移动分类不足 2 个"}
                )
                continue
            operations.append(
                {
                    "type": "create_parent",
                    "name": name,
                    "items": children,
                    "document_count": sum(c["document_count"] for c in children),
                    "reason": reason,
                }
            )
            skipped.extend({"type": "create_parent", **b} for b in bad)

    return {
        "source": raw_plan.get("source") or "local",
        "summary": raw_plan.get("summary") or "",
        "operations": operations,
        "review": raw_plan.get("review") or [],
        "skipped": skipped,
        "usage": raw_plan.get("usage") or {},
        "can_apply": bool(operations),
    }


# ---------------------------------------------------------------------------
# 应用 / 撤销
# ---------------------------------------------------------------------------
def _snapshot(db: Session) -> dict:
    cats = (
        db.query(KnowledgeCategory)
        .with_entities(
            KnowledgeCategory.id,
            KnowledgeCategory.name,
            KnowledgeCategory.parent_id,
            KnowledgeCategory.aliases,
            KnowledgeCategory.merged_into_id,
        )
        .all()
    )
    docs = (
        db.query(Document)
        .with_entities(Document.id, Document.category_id)
        .all()
    )
    links = (
        db.query(DocumentCategoryLink)
        .with_entities(
            DocumentCategoryLink.id,
            DocumentCategoryLink.document_id,
            DocumentCategoryLink.category_id,
            DocumentCategoryLink.is_primary,
            DocumentCategoryLink.source,
            DocumentCategoryLink.reason,
        )
        .all()
    )
    folders = (
        db.query(LibraryFolder)
        .with_entities(
            LibraryFolder.id,
            LibraryFolder.name,
            LibraryFolder.parent_id,
            LibraryFolder.category_id,
        )
        .all()
    )
    files = (
        db.query(LibraryFile)
        .with_entities(LibraryFile.id, LibraryFile.folder_id)
        .all()
    )
    return {
        "categories": [
            {
                "id": r.id,
                "name": r.name,
                "parent_id": r.parent_id,
                "aliases": r.aliases or [],
                "merged_into_id": r.merged_into_id,
            }
            for r in cats
        ],
        "documents": [{"id": r.id, "category_id": r.category_id} for r in docs],
        "links": [
            {
                "id": r.id,
                "document_id": r.document_id,
                "category_id": r.category_id,
                "is_primary": bool(r.is_primary),
                "source": r.source,
                "reason": r.reason,
            }
            for r in links
        ],
        "folders": [
            {
                "id": r.id,
                "name": r.name,
                "parent_id": r.parent_id,
                "category_id": r.category_id,
            }
            for r in folders
        ],
        "files": [{"id": r.id, "folder_id": r.folder_id} for r in files],
    }


def _capture_state(
    db: Session,
    snapshot: dict,
    created_category_ids: list[int],
    created_folder_ids: list[int],
) -> dict:
    """记录应用后的相关实体状态，供撤销时检测「之后是否被改动」。

    覆盖撤销会触碰的全部实体：快照内分类/文档/链接/文件夹/文件，
    以及本次新建的分类与镜像文件夹。撤销前若任一实体与这里不一致，
    说明期间有新的上传或人工调整，应拒绝撤销而不是强制覆盖。
    """
    cat_ids = {r["id"] for r in snapshot.get("categories", [])} | set(
        created_category_ids
    )
    folder_ids = {r["id"] for r in snapshot.get("folders", [])} | set(
        created_folder_ids
    )
    doc_ids = {r["id"] for r in snapshot.get("documents", [])}
    link_ids = {r["id"] for r in snapshot.get("links", [])}
    file_ids = {r["id"] for r in snapshot.get("files", [])}

    # 直接用 in_ 查询，避免全表扫描
    categories_rows = [
        {
            "id": r.id,
            "name": r.name,
            "parent_id": r.parent_id,
            "aliases": r.aliases or [],
            "merged_into_id": r.merged_into_id,
        }
        for r in db.query(KnowledgeCategory)
        .with_entities(
            KnowledgeCategory.id,
            KnowledgeCategory.name,
            KnowledgeCategory.parent_id,
            KnowledgeCategory.aliases,
            KnowledgeCategory.merged_into_id,
        )
        .filter(KnowledgeCategory.id.in_(cat_ids))
        .all()
    ] if cat_ids else []
    documents_rows = [
        {"id": r.id, "category_id": r.category_id}
        for r in db.query(Document)
        .with_entities(Document.id, Document.category_id)
        .filter(Document.id.in_(doc_ids))
        .all()
    ] if doc_ids else []
    links_rows = [
        {
            "id": r.id,
            "document_id": r.document_id,
            "category_id": r.category_id,
            "is_primary": bool(r.is_primary),
        }
        for r in db.query(DocumentCategoryLink)
        .with_entities(
            DocumentCategoryLink.id,
            DocumentCategoryLink.document_id,
            DocumentCategoryLink.category_id,
            DocumentCategoryLink.is_primary,
        )
        .filter(DocumentCategoryLink.id.in_(link_ids))
        .all()
    ] if link_ids else []
    folders_rows = [
        {
            "id": r.id,
            "name": r.name,
            "parent_id": r.parent_id,
            "category_id": r.category_id,
        }
        for r in db.query(LibraryFolder)
        .with_entities(
            LibraryFolder.id,
            LibraryFolder.name,
            LibraryFolder.parent_id,
            LibraryFolder.category_id,
        )
        .filter(LibraryFolder.id.in_(folder_ids))
        .all()
    ] if folder_ids else []
    files_rows = [
        {"id": r.id, "folder_id": r.folder_id}
        for r in db.query(LibraryFile)
        .with_entities(LibraryFile.id, LibraryFile.folder_id)
        .filter(LibraryFile.id.in_(file_ids))
        .all()
    ] if file_ids else []
    return {
        "categories": sorted(categories_rows, key=lambda r: r["id"]),
        "documents": sorted(documents_rows, key=lambda r: r["id"]),
        "links": sorted(links_rows, key=lambda r: r["id"]),
        "folders": sorted(folders_rows, key=lambda r: r["id"]),
        "files": sorted(files_rows, key=lambda r: r["id"]),
    }


def apply_plan(db: Session, plan: dict, kind: str = "optimize_apply") -> CategoryOperation:
    """应用已校验方案；返回审计记录。任何非法操作再次跳过，不中断。"""
    snapshot = _snapshot(db)
    created_ids: list[int] = []
    created_folder_ids: list[int] = []
    skipped = list(plan.get("skipped") or [])
    applied = 0

    for op in plan.get("operations") or []:
        op_type = op.get("type")
        if op_type == "create_parent":
            name = categories.clean_name(op.get("name") or "")
            items = op.get("items") or []
            if not name or len(items) < 2:
                skipped.append({"type": op_type, "reason": "无效的建父操作"})
                continue
            parent = KnowledgeCategory(name=name, parent_id=None, created_by="ai")
            db.add(parent)
            db.flush()
            created_ids.append(parent.id)
            for item in items:
                cat = db.get(KnowledgeCategory, item["category_id"])
                if cat is None or cat.locked:
                    skipped.append(
                        {"type": "move", "category_id": item.get("category_id"),
                         "reason": "分类不存在或已锁定"}
                    )
                    continue
                if categories.has_locked_descendant(db, cat.id):
                    skipped.append(
                        {"type": "move", "category_id": cat.id,
                         "reason": "分类下有锁定子分类，跳过自动移动"}
                    )
                    continue
                ok, why = categories.can_move(db, cat.id, parent.id)
                if not ok:
                    skipped.append({"type": "move", "category_id": cat.id, "reason": why})
                    continue
                cat.parent_id = parent.id
                categories.mirror_folder(db, cat, created_folder_ids)
                applied += 1
            db.flush()

        elif op_type == "move":
            target_parent_id = op.get("target_parent_id")
            for item in op.get("items") or []:
                cat = db.get(KnowledgeCategory, item.get("category_id"))
                if cat is None or cat.locked:
                    skipped.append(
                        {"type": "move", "category_id": item.get("category_id"),
                         "reason": "分类不存在或已锁定"}
                    )
                    continue
                if categories.has_locked_descendant(db, cat.id):
                    skipped.append(
                        {"type": "move", "category_id": cat.id,
                         "reason": "分类下有锁定子分类，跳过自动移动"}
                    )
                    continue
                ok, why = categories.can_move(db, cat.id, target_parent_id)
                if not ok:
                    skipped.append({"type": "move", "category_id": cat.id, "reason": why})
                    continue
                cat.parent_id = target_parent_id
                categories.mirror_folder(db, cat, created_folder_ids)
                applied += 1
            db.flush()

        elif op_type == "rename":
            cat = db.get(KnowledgeCategory, op.get("category_id"))
            new_name = categories.clean_name(op.get("name") or "")
            if cat is None or cat.locked or not new_name:
                skipped.append(
                    {"type": "rename", "category_id": op.get("category_id"),
                     "reason": "分类不存在、已锁定或名称为空"}
                )
                continue
            if categories.has_locked_descendant(db, cat.id):
                skipped.append(
                    {"type": "rename", "category_id": cat.id,
                     "reason": "分类下有锁定子分类，跳过自动重命名"}
                )
                continue
            cat.name = new_name
            categories.mirror_folder(db, cat)
            applied += 1
            db.flush()

        elif op_type == "merge":
            target = db.get(KnowledgeCategory, op.get("target_id"))
            if target is None or target.locked:
                skipped.append({"type": "merge", "reason": "合并目标不存在或已锁定"})
                continue
            for item in op.get("items") or []:
                src = db.get(KnowledgeCategory, item.get("category_id"))
                if src is None or src.locked:
                    skipped.append(
                        {"type": "merge", "category_id": item.get("category_id"),
                         "reason": "源分类不存在或已锁定"}
                    )
                    continue
                if categories.has_locked_descendant(db, src.id):
                    skipped.append(
                        {"type": "merge", "category_id": src.id,
                         "reason": "源分类下有锁定子分类，跳过自动合并"}
                    )
                    continue
                if src.id == target.id:
                    continue
                # 文档主分类改到目标
                db.query(Document).filter(Document.category_id == src.id).update(
                    {Document.category_id: target.id}
                )
                # 分类链接改到目标；与目标已有链接冲突时删除源链接
                for link in (
                    db.query(DocumentCategoryLink)
                    .filter(DocumentCategoryLink.category_id == src.id)
                    .all()
                ):
                    exists = (
                        db.query(DocumentCategoryLink)
                        .filter(
                            DocumentCategoryLink.document_id == link.document_id,
                            DocumentCategoryLink.category_id == target.id,
                        )
                        .first()
                    )
                    if exists is not None:
                        db.delete(link)
                    else:
                        link.category_id = target.id
                # 子分类挂到目标下；若深度不允许，则挂到目标的父级/顶层，
                # 避免子分类跟着被合并的源节点一起从树中消失。
                for child in (
                    db.query(KnowledgeCategory)
                    .filter(
                        KnowledgeCategory.parent_id == src.id,
                        KnowledgeCategory.merged_into_id == None,  # noqa: E711
                    )
                    .all()
                ):
                    ok, _why = categories.can_move(db, child.id, target.id)
                    if ok:
                        child.parent_id = target.id
                        continue
                    fallback = target.parent_id
                    ok2, why2 = categories.can_move(db, child.id, fallback)
                    if ok2:
                        child.parent_id = fallback
                    else:
                        child.parent_id = None
                    skipped.append(
                        {
                            "type": "merge",
                            "category_id": child.id,
                            "reason": f"子分类无法挂到合并目标（{why2 or '深度限制'}），已提升到上一层",
                        }
                    )
                # 别名并入目标
                categories.set_aliases(target, categories.get_aliases(src) + [src.name])
                src.merged_into_id = target.id
                # 镜像：源文件夹中的文件改到目标镜像文件夹
                target_folder = categories.mirror_folder(
                    db, target, created_folder_ids
                )
                for folder in (
                    db.query(LibraryFolder)
                    .filter(LibraryFolder.category_id == src.id)
                    .all()
                ):
                    if target_folder is not None:
                        db.query(LibraryFile).filter(
                            LibraryFile.folder_id == folder.id
                        ).update({LibraryFile.folder_id: target_folder.id})
                    db.delete(folder)
                applied += 1
            db.flush()

    db.flush()
    after_state = _capture_state(db, snapshot, created_ids, created_folder_ids)
    op_record = CategoryOperation(
        kind=kind,
        status="applied",
        summary=plan.get("summary") or f"应用 {applied} 项分类调整",
        plan={
            "operations": plan.get("operations") or [],
            "created_category_ids": created_ids,
            "created_folder_ids": created_folder_ids,
            "after_state": after_state,
            "source": plan.get("source"),
        },
        snapshot=snapshot,
        skipped=skipped,
        created_at=utcnow(),
    )
    db.add(op_record)
    db.commit()
    db.refresh(op_record)
    return op_record


def _norm_aliases(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    return sorted(str(v) for v in (value or []))


def _state_diff(current: dict, expected: dict) -> list[str]:
    """比较当前状态与「应用后状态」，返回人类可读的差异列表（空=一致）。"""
    diffs: list[str] = []
    checks = {
        "categories": (
            "分类",
            lambda r: (
                r.get("name"),
                r.get("parent_id"),
                r.get("merged_into_id"),
                _norm_aliases(r.get("aliases")),
            ),
        ),
        "documents": ("文档", lambda r: r.get("category_id")),
        "links": (
            "分类关联",
            lambda r: (r.get("document_id"), r.get("category_id"), bool(r.get("is_primary"))),
        ),
        "folders": (
            "文件夹",
            lambda r: (r.get("name"), r.get("parent_id"), r.get("category_id")),
        ),
        "files": ("文件", lambda r: r.get("folder_id")),
    }
    for group, (label, key) in checks.items():
        cur = {r["id"]: r for r in current.get(group, [])}
        exp = {r["id"]: r for r in expected.get(group, [])}
        missing = [rid for rid in exp if rid not in cur]
        changed = [
            rid
            for rid, er in exp.items()
            if rid in cur and key(cur[rid]) != key(er)
        ]
        if missing or changed:
            diffs.append(f"{label} {len(missing)} 项已不存在、{len(changed)} 项已变化")
    return diffs


def undo_operation(db: Session, operation_id: int) -> dict:
    record = db.get(CategoryOperation, operation_id)
    if record is None:
        raise LookupError("整理记录不存在")
    if record.status == "reverted":
        raise ValueError("该整理已撤销")
    snapshot = record.snapshot or {}
    plan_meta = record.plan or {}
    created_cat_ids = set(plan_meta.get("created_category_ids") or [])
    created_folder_ids = set(plan_meta.get("created_folder_ids") or [])

    # 0) 冲突检测：若应用后相关实体被新的上传/人工修改改过，拒绝撤销而不是覆盖。
    after_state = plan_meta.get("after_state")
    if after_state:
        current = _capture_state(
            db, snapshot, list(created_cat_ids), list(created_folder_ids)
        )
        diffs = _state_diff(current, after_state)
        if diffs:
            raise ValueError(
                "自应用整理以来分类或资料状态已发生变化（"
                + "；".join(diffs)
                + "），为避免覆盖新改动，已拒绝撤销。请重新生成整理方案或手动调整。"
            )

    # 本次新建的父分类若被后来挂上了快照之外的子分类，删除会丢失归属 → 冲突。
    for cid in created_cat_ids:
        for child in (
            db.query(KnowledgeCategory)
            .filter(KnowledgeCategory.parent_id == cid)
            .all()
        ):
            if child.id not in {r["id"] for r in snapshot.get("categories", [])} and (
                child.id not in created_cat_ids
            ):
                raise ValueError(
                    "新建的父分类下已有后来新增的子分类，撤销会破坏其归属，已拒绝撤销。"
                    "请手动调整或保留本次整理。"
                )

    # 1) 恢复分类字段（只还原快照内分类，不碰后来新增的分类）
    for row in snapshot.get("categories", []):
        cat = db.get(KnowledgeCategory, row["id"])
        if cat is None:
            continue
        cat.name = row.get("name") or cat.name
        cat.parent_id = row.get("parent_id")
        cat.aliases = row.get("aliases") or []
        cat.merged_into_id = row.get("merged_into_id")

    # 2) 删除本次新建的父分类（快照里不存在）；先把快照内子分类归位
    if created_cat_ids:
        for child in (
            db.query(KnowledgeCategory)
            .filter(KnowledgeCategory.parent_id.in_(created_cat_ids))
            .all()
        ):
            snap_row = next(
                (r for r in snapshot.get("categories", []) if r.get("id") == child.id),
                None,
            )
            if snap_row is not None:
                child.parent_id = snap_row.get("parent_id")
        db.flush()
        for cid in created_cat_ids:
            cat = db.get(KnowledgeCategory, cid)
            if cat is None:
                continue
            if (
                db.query(KnowledgeCategory)
                .filter(KnowledgeCategory.parent_id == cid)
                .count()
                == 0
            ):
                db.delete(cat)
        db.flush()

    # 3) 恢复文档主分类（只还原快照内文档）
    for row in snapshot.get("documents", []):
        doc = db.get(Document, row["id"])
        if doc is not None:
            doc.category_id = row.get("category_id")

    # 4) 恢复分类链接：按快照 id 还原；不删除快照之外的新链接。
    by_pair = {
        (link.document_id, link.category_id): link
        for link in db.query(DocumentCategoryLink).all()
    }
    for row in snapshot.get("links", []):
        link = db.get(DocumentCategoryLink, row["id"])
        if link is None:
            pair = (row["document_id"], row["category_id"])
            existing = by_pair.get(pair)
            if existing is not None:
                # 已存在同 (文档,分类) 关联（可能是后来重建）→ 还原其字段
                existing.is_primary = row.get("is_primary", False)
                existing.source = row.get("source") or existing.source
                existing.reason = row.get("reason") or ""
            else:
                created = DocumentCategoryLink(
                    id=row["id"],
                    document_id=row["document_id"],
                    category_id=row["category_id"],
                    is_primary=row.get("is_primary", False),
                    source=row.get("source") or "ai",
                    reason=row.get("reason") or "",
                )
                db.add(created)
                by_pair[pair] = created
        else:
            link.document_id = row["document_id"]
            link.category_id = row["category_id"]
            link.is_primary = row.get("is_primary", False)
            link.source = row.get("source") or link.source
            link.reason = row.get("reason") or ""
    db.flush()

    # 5) 恢复文件夹与文件归属（只还原快照内文件夹；只删本次新建的镜像文件夹）
    for row in snapshot.get("folders", []):
        folder = db.get(LibraryFolder, row["id"])
        if folder is None:
            db.add(
                LibraryFolder(
                    id=row["id"],
                    name=row.get("name") or "",
                    parent_id=row.get("parent_id"),
                    category_id=row.get("category_id"),
                )
            )
        else:
            folder.name = row.get("name") or folder.name
            folder.parent_id = row.get("parent_id")
            folder.category_id = row.get("category_id")
    db.flush()
    for row in snapshot.get("files", []):
        f = db.get(LibraryFile, row["id"])
        if f is not None:
            f.folder_id = row.get("folder_id")
    db.flush()
    # 删除本次新建、且已无文件的镜像文件夹（有文件说明被后来使用，保留以免丢失归属）
    for fid in created_folder_ids:
        folder = db.get(LibraryFolder, fid)
        if folder is None:
            continue
        if (
            db.query(LibraryFile)
            .filter(LibraryFile.folder_id == fid)
            .count()
            == 0
        ):
            db.delete(folder)

    record.status = "reverted"
    record.reverted_at = utcnow()
    db.commit()
    return {"id": record.id, "status": "reverted", "reverted_at": record.reverted_at.isoformat()}
