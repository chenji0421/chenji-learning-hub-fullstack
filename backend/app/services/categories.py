"""v1.9.0 多级知识分类体系。

本模块是知识分类树的唯一入口（复用 v1.8.0 的 knowledge_categories 表，
不另建第二套分类系统）：

* 分类路径解析与创建：同父级「同名 / 别名 / 近义」复用，防止近义重复；
* 顶层收敛 + 全树末节点匹配：模型若只给出一个平级名称，而树中已存在
  同名节点（如已挂在「人体生理学」下的「呼吸生理学」），直接复用该节点，
  不再新建平行顶层；
* 多对多关联：documents.category_id 保留主分类，document_category_links
  保存主分类与跨主题关联分类；
* 多级移动 / 合并，防环与深度限制；
* 分类树结构化输出（前端渲染真正的可展开树）；
* 资料库文件夹镜像（仅用于展示，跟随分类层级）。
"""
from __future__ import annotations

from collections import defaultdict

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.kb_models import (
    Document,
    DocumentCategoryLink,
    KnowledgeCategory,
)
from app.models import LibraryFile, LibraryFolder, utcnow

# 通用后缀词：做「近义」判断时不能只凭这些词就合并
_GENERIC_SUFFIXES = {"学", "系统", "科学", "调节", "机制", "研究", "方法", "技术", "基础"}

MAX_DEPTH = 4
_MAX_ALIASES = 8
_ALIAS_MAX_LEN = 60


def norm(name: str) -> str:
    return (name or "").strip().lower().replace(" ", "").replace("　", "")


def clean_name(name: str, limit: int = 120) -> str:
    return (name or "").strip()[:limit]


def get_aliases(cat: KnowledgeCategory) -> list[str]:
    raw = cat.aliases or []
    if isinstance(raw, str):
        return [raw]
    return [str(a) for a in raw if str(a).strip()]


def set_aliases(cat: KnowledgeCategory, aliases: list[str]) -> None:
    """并入别名（去重、限长），不删除已有别名。"""
    merged = list(get_aliases(cat))
    seen = {norm(a) for a in merged if norm(a)}
    for raw in aliases or []:
        name = clean_name(str(raw), _ALIAS_MAX_LEN)
        key = norm(name)
        if not key or key == norm(cat.name) or key in seen:
            continue
        seen.add(key)
        merged.append(name)
    cat.aliases = merged[:_MAX_ALIASES]


def active_categories(db: Session) -> list[KnowledgeCategory]:
    """未合并（展示中）的分类。"""
    return (
        db.query(KnowledgeCategory)
        .filter(KnowledgeCategory.merged_into_id == None)  # noqa: E711
        .order_by(KnowledgeCategory.id.asc())
        .all()
    )


def category_path_of(db: Session, category_id: int | None) -> list[str]:
    path: list[str] = []
    seen: set[int] = set()
    cur = db.get(KnowledgeCategory, category_id) if category_id else None
    while cur is not None and cur.id not in seen:
        seen.add(cur.id)
        path.append(cur.name)
        cur = db.get(KnowledgeCategory, cur.parent_id) if cur.parent_id else None
    return list(reversed(path))


def category_chain(db: Session, category_id: int | None) -> list[KnowledgeCategory]:
    chain: list[KnowledgeCategory] = []
    seen: set[int] = set()
    cur = db.get(KnowledgeCategory, category_id) if category_id else None
    while cur is not None and cur.id not in seen:
        seen.add(cur.id)
        chain.append(cur)
        cur = db.get(KnowledgeCategory, cur.parent_id) if cur.parent_id else None
    return list(reversed(chain))


def depth_of(db: Session, category_id: int | None) -> int:
    return len(category_chain(db, category_id))


def _names_of(cat: KnowledgeCategory) -> set[str]:
    names = {norm(cat.name)}
    names.update(norm(a) for a in get_aliases(cat))
    names.discard("")
    return names


def _suffix_near(a: str, b: str) -> bool:
    """后缀相近（一方是另一方的后缀，如「生理学」/「人体生理学」）。

    ⚠️ 仅作为**候选筛选**，不能单独作为自动合并 / 自动复用的依据。

    同名后缀既可能是同义，也可能是上下位（人体生理学 ⊃ 呼吸生理学）或
    相关但范围不同（生理学 ≠ 病理生理学、神经系统 ≠ 神经系统疾病）。
    单独用后缀判断会把不同学科错误合并，因此自动归类只认「同名 / 显式别名」；
    后缀只在「优化知识分类」里作为低置信度建议交给人工确认。
    """
    if not a or not b or a == b:
        return False
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if short in _GENERIC_SUFFIXES or len(short) < 3:
        return False
    if len(long_) - len(short) > 8:
        return False
    return long_.endswith(short)


def relation_between(a: KnowledgeCategory, b: KnowledgeCategory) -> str:
    """两个分类的关系（仅供展示 / 建议，不直接用于自动合并）。

    返回：same（同名）/ alias（显式别名重合）/ suffix（后缀相近，需人工判断）/
    independent（无直接关系）。上下位与相关关系无法仅凭名称判定，统一归入
    suffix 或 independent，交由「优化知识分类」结合资料内容人工确认。
    """
    na, nb = norm(a.name), norm(b.name)
    if na and na == nb:
        return "same"
    if (_names_of(a) & _names_of(b)) - {""}:
        return "alias"
    if _suffix_near(na, nb) or any(
        _suffix_near(na, norm(alias)) for alias in get_aliases(b)
    ) or any(_suffix_near(nb, norm(alias)) for alias in get_aliases(a)):
        return "suffix"
    return "independent"


def _match_sibling(
    siblings: list[KnowledgeCategory],
    name: str,
    allow_suffix_candidate: bool = False,
) -> tuple[KnowledgeCategory | None, str]:
    """在同父级中匹配节点。返回 (节点, 命中方式)。

    自动归类只认同名（name）与显式别名（alias）；后缀相近（suffix）默认不匹配，
    除非调用方显式要求（例如人工确认的整理流程）。
    """
    key = norm(name)
    if not key:
        return None, ""
    for c in siblings:
        if norm(c.name) == key:
            return c, "name"
    for c in siblings:
        if key in _names_of(c):
            return c, "alias"
    if allow_suffix_candidate:
        for c in siblings:
            if _suffix_near(key, norm(c.name)) or any(
                _suffix_near(key, norm(a)) for a in get_aliases(c)
            ):
                return c, "suffix"
    return None, ""


def suffix_candidate_siblings(
    db: Session, parent_id: int | None, name: str
) -> list[KnowledgeCategory]:
    """同父级中与 name 后缀相近、但无显式同名/别名的候选（供整理建议）。"""
    key = norm(name)
    if not key:
        return []
    out: list[KnowledgeCategory] = []
    for c in (
        db.query(KnowledgeCategory)
        .filter(
            KnowledgeCategory.parent_id == parent_id,
            KnowledgeCategory.merged_into_id == None,  # noqa: E711
        )
        .all()
    ):
        if key in _names_of(c):
            continue  # 同名/别名已在自动归类中处理
        if _suffix_near(key, norm(c.name)):
            out.append(c)
    return out


def _path_overlap(proposed: list[str], cat: KnowledgeCategory, db: Session) -> int:
    """提议路径与候选分类完整路径的公共词数（归一化后）。"""
    pnorm = {norm(p) for p in proposed if norm(p)}
    cpath = [norm(p) for p in category_path_of(db, cat.id)]
    return sum(1 for p in cpath if p in pnorm)


def _find_leaf_in_tree(
    db: Session, path: list[str], allow_suffix_candidate: bool = False
) -> KnowledgeCategory | None:
    """全树查找末节点同名/别名分类，避免模型给出平级路径时重复建树。

    默认只认同名 / 显式别名（安全）；后缀相近只有 allow_suffix_candidate=True
    时才作为候选。仅当候选唯一且路径有词重叠时命中；多个候选时取重叠最多者，
    重叠相同则不猜，返回 None。
    """
    if not path:
        return None
    leaf_key = norm(path[-1])
    if not leaf_key:
        return None
    candidates: list[KnowledgeCategory] = []
    for c in active_categories(db):
        names = _names_of(c)
        if leaf_key in names:
            candidates.append(c)
        elif allow_suffix_candidate and any(_suffix_near(leaf_key, n) for n in names):
            candidates.append(c)
    if not candidates:
        return None
    scored = sorted(
        ((_path_overlap(path, c, db), c) for c in candidates),
        key=lambda pair: (pair[0], depth_of(db, pair[1].id)),
        reverse=True,
    )
    best_score, best = scored[0]
    if best_score <= 0:
        return None
    if len(scored) > 1 and scored[1][0] == best_score and scored[1][1].id != best.id:
        # 候选同样匹配 → 不擅自选择（交给上层新建或人工处理）
        return None
    return best


def resolve_category_path(
    db: Session,
    path: list[str],
    created_by: str = "ai",
    aliases: list[str] | None = None,
    allow_suffix_candidate: bool = False,
) -> KnowledgeCategory | None:
    """按路径解析 / 创建分类，返回最深节点。

    规则（从宽到严，依次尝试）：
    1. 逐级同父级匹配：同名 → 显式别名；
       （后缀相近默认不匹配，避免「生理学/病理生理学」这类误合并；
       仅当 allow_suffix_candidate=True 时才作为候选，供人工确认的流程使用。）
    2. 顶层不匹配、但全树存在末节点同名/别名 → 复用该节点（自动挂到正确父级）；
    3. 均未命中 → 在最后匹配到的父级下新建，最多 MAX_DEPTH 级。
    """
    cleaned = [clean_name(str(p)) for p in (path or []) if str(p).strip()]
    cleaned = cleaned[:MAX_DEPTH]
    if not cleaned:
        return None

    parent_id: int | None = None
    node: KnowledgeCategory | None = None
    for idx, name in enumerate(cleaned):
        siblings = (
            db.query(KnowledgeCategory)
            .filter(
                KnowledgeCategory.parent_id == parent_id,
                KnowledgeCategory.merged_into_id == None,  # noqa: E711
            )
            .all()
        )
        match, _how = _match_sibling(
            siblings, name, allow_suffix_candidate=allow_suffix_candidate
        )
        if idx == 0 and match is None:
            # 顶层不匹配 → 尝试全树末节点复用，避免平级重复
            existing = _find_leaf_in_tree(
                db, cleaned, allow_suffix_candidate=allow_suffix_candidate
            )
            if existing is not None:
                if aliases:
                    set_aliases(existing, aliases + cleaned[: idx + 1])
                return existing
        if match is not None:
            node = match
            parent_id = match.id
            continue
        node = KnowledgeCategory(
            name=name, parent_id=parent_id, created_by=created_by
        )
        db.add(node)
        db.flush()
        parent_id = node.id

    if node is not None and aliases:
        # 末节点别名：把路径中的近义写法一并记录，便于以后复用
        set_aliases(node, aliases + cleaned[:1])
    return node


def mirror_folder(
    db: Session,
    category: KnowledgeCategory | None,
    created_ids: list[int] | None = None,
) -> LibraryFolder | None:
    """把分类节点镜像为资料库展示文件夹（跟随父级，建立 category_id 关联）。

    只创建 / 修正带 category_id 的镜像文件夹，不移动用户手动创建的文件夹。
    若传入 created_ids，则把本次新建文件夹的 id 追加进去（供撤销精确回滚）。
    """
    if category is None:
        return None
    chain = category_chain(db, category.id)
    parent_folder_id: int | None = None
    folder: LibraryFolder | None = None
    for cat in chain:
        folder = (
            db.query(LibraryFolder)
            .filter(LibraryFolder.category_id == cat.id)
            .first()
        )
        if folder is None:
            # 优先复用「同名、同父层、尚未关联分类」的既有文件夹（含用户历史
            # 创建的资料库文件夹），避免分类树与资料库形成两套重复目录。
            # 仅在唯一匹配时复用；多个同名候选不猜，照常新建镜像。
            adoptable = (
                db.query(LibraryFolder)
                .filter(
                    LibraryFolder.category_id == None,  # noqa: E711
                    LibraryFolder.name == cat.name,
                    LibraryFolder.parent_id == parent_folder_id,
                )
                .all()
            )
            if len(adoptable) == 1:
                folder = adoptable[0]
                folder.category_id = cat.id
                db.flush()
            else:
                folder = LibraryFolder(
                    name=cat.name, parent_id=parent_folder_id, category_id=cat.id
                )
                db.add(folder)
                db.flush()
                if created_ids is not None:
                    created_ids.append(folder.id)
        else:
            # 分类重命名 / 移动后，镜像文件夹同步
            changed = False
            if folder.parent_id != parent_folder_id:
                folder.parent_id = parent_folder_id
                changed = True
            if folder.name != cat.name:
                folder.name = cat.name
                changed = True
            if changed:
                db.flush()
        parent_folder_id = folder.id
    return folder


def set_document_category(
    db: Session,
    doc: Document,
    node: KnowledgeCategory | None,
    related: list[KnowledgeCategory] | None = None,
    reason: str = "",
    source: str = "ai",
) -> None:
    """写入主分类 + 关联分类，并记录分类依据。"""
    if node is not None:
        doc.category_id = node.id
        _upsert_link(db, doc.id, node.id, True, source, reason)
    if reason:
        doc.category_reason = reason[:2000]
    for rel in related or []:
        if node is not None and rel.id == node.id:
            continue
        _upsert_link(db, doc.id, rel.id, False, source, reason)
    doc.updated_at = utcnow()


def _upsert_link(
    db: Session, doc_id: int, cat_id: int, primary: bool, source: str, reason: str
) -> DocumentCategoryLink:
    link = (
        db.query(DocumentCategoryLink)
        .filter(
            DocumentCategoryLink.document_id == doc_id,
            DocumentCategoryLink.category_id == cat_id,
        )
        .first()
    )
    if link is None:
        link = DocumentCategoryLink(
            document_id=doc_id,
            category_id=cat_id,
            is_primary=primary,
            source=source,
            reason=(reason or "")[:500],
        )
        db.add(link)
        db.flush()
    else:
        link.is_primary = primary or link.is_primary
        if reason:
            link.reason = reason[:500]
    return link


def related_categories(db: Session, doc_id: int) -> list[KnowledgeCategory]:
    links = (
        db.query(DocumentCategoryLink)
        .filter(
            DocumentCategoryLink.document_id == doc_id,
            DocumentCategoryLink.is_primary == False,  # noqa: E712
        )
        .all()
    )
    out = []
    for link in links:
        cat = db.get(KnowledgeCategory, link.category_id)
        if cat is not None and cat.merged_into_id is None:
            out.append(cat)
    return out


def document_counts(db: Session) -> dict[int, int]:
    rows = (
        db.query(Document.category_id, func.count(Document.id))
        .filter(Document.category_id != None)  # noqa: E711
        .group_by(Document.category_id)
        .all()
    )
    return {int(cid): int(n) for cid, n in rows if cid is not None}


def tree(db: Session) -> list[dict]:
    """返回可展开的嵌套分类树（含直接文档数、累计文档数、别名）。"""
    cats = active_categories(db)
    counts = document_counts(db)
    by_parent: dict[int | None, list[KnowledgeCategory]] = defaultdict(list)
    for c in cats:
        by_parent[c.parent_id].append(c)

    def build(parent: int | None, seen: set[int]) -> list[dict]:
        nodes = []
        for c in by_parent.get(parent, []):
            if c.id in seen:
                continue
            seen.add(c.id)
            children = build(c.id, seen)
            own = counts.get(c.id, 0)
            nodes.append(
                {
                    "id": c.id,
                    "name": c.name,
                    "parent_id": c.parent_id,
                    "path": category_path_of(db, c.id),
                    "aliases": get_aliases(c),
                    "description": c.description or "",
                    "locked": bool(c.locked),
                    "created_by": c.created_by,
                    "document_count": own,
                    "total_document_count": own
                    + sum(child["total_document_count"] for child in children),
                    "children": children,
                }
            )
        return nodes

    return build(None, set())


def flat_tree_entries(db: Session) -> list[dict]:
    """扁平化分类（带 path / depth / counts），供旧接口与工具复用。"""
    counts = document_counts(db)
    out = []
    for c in active_categories(db):
        out.append(
            {
                "id": c.id,
                "name": c.name,
                "parent_id": c.parent_id,
                "path": category_path_of(db, c.id),
                "depth": depth_of(db, c.id),
                "aliases": get_aliases(c),
                "locked": bool(c.locked),
                "created_by": c.created_by,
                "document_count": counts.get(c.id, 0),
            }
        )
    return out


def can_move(db: Session, category_id: int, new_parent_id: int | None) -> tuple[bool, str]:
    """校验移动：目标存在、非自身、非自身后代（防环）、不超最大深度。"""
    cat = db.get(KnowledgeCategory, category_id)
    if cat is None:
        return False, "分类不存在"
    if new_parent_id is not None:
        parent = db.get(KnowledgeCategory, new_parent_id)
        if parent is None or parent.merged_into_id is not None:
            return False, "目标父分类不存在"
        if parent.id == category_id:
            return False, "不能移动到自身"
        # 父链中若出现自身 → 形成环
        seen: set[int] = set()
        cur: KnowledgeCategory | None = parent
        while cur is not None and cur.id not in seen:
            if cur.id == category_id:
                return False, "不能移动到自己的子分类下"
            seen.add(cur.id)
            cur = db.get(KnowledgeCategory, cur.parent_id) if cur.parent_id else None
        parent_depth = depth_of(db, parent.id)
        subtree_depth = _subtree_depth(db, category_id)
        if parent_depth + subtree_depth > MAX_DEPTH:
            return False, f"超过最大分类深度 {MAX_DEPTH} 级"
    else:
        if _subtree_depth(db, category_id) > MAX_DEPTH:
            return False, f"超过最大分类深度 {MAX_DEPTH} 级"
    return True, ""


def _subtree_depth(db: Session, category_id: int) -> int:
    children = (
        db.query(KnowledgeCategory)
        .filter(
            KnowledgeCategory.parent_id == category_id,
            KnowledgeCategory.merged_into_id == None,  # noqa: E711
        )
        .all()
    )
    if not children:
        return 1
    return 1 + max(_subtree_depth(db, c.id) for c in children)


def descendants(db: Session, category_id: int) -> list[KnowledgeCategory]:
    out: list[KnowledgeCategory] = []
    stack = [category_id]
    seen: set[int] = set()
    while stack:
        cid = stack.pop()
        if cid in seen:
            continue
        seen.add(cid)
        for c in (
            db.query(KnowledgeCategory)
            .filter(
                KnowledgeCategory.parent_id == cid,
                KnowledgeCategory.merged_into_id == None,  # noqa: E711
            )
            .all()
        ):
            out.append(c)
            stack.append(c.id)
    return out


def has_locked_descendant(db: Session, category_id: int) -> bool:
    """分类的后代中是否存在已锁定节点。

    锁定语义保护的是「该分类的归属不被 AI 改动」。移动 / 合并 / 重命名一个
    父分类会连带改变其所有后代的路径，因此只要子树里存在锁定节点，自动整理
    就应整体跳过该父级，把决定权交还人工，而不是间接改动锁定节点。
    """
    return any(c.locked for c in descendants(db, category_id))


def llm_context(db: Session, max_chars: int = 6000) -> str:
    """给模型的现有分类树文本（带路径、别名、资料数）。"""
    lines: list[str] = []
    for entry in flat_tree_entries(db):
        indent = "  " * (entry["depth"] - 1)
        alias = f"（别名：{'、'.join(entry['aliases'])}）" if entry["aliases"] else ""
        lines.append(
            f"{indent}- {entry['name']}{alias} · {entry['document_count']} 篇"
        )
    text = "\n".join(lines) if lines else "（暂无分类）"
    return text[:max_chars]


def top_level_count(db: Session) -> int:
    return (
        db.query(KnowledgeCategory)
        .filter(
            KnowledgeCategory.parent_id == None,  # noqa: E711
            KnowledgeCategory.merged_into_id == None,  # noqa: E711
        )
        .count()
    )
