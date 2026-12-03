"""v1.8.0 Agent 工具：定义 + 后端真实执行。

所有工具只在后端执行，参数逐个校验；模型只能决定「调用哪个工具、传什么参数」，
实际读写由这里决定，并对越权 / 非法参数直接拒绝。

只读工具：search_knowledge / search_documents / read_document_chunks /
          list_categories / generate_summary / extract_knowledge /
          find_related_documents / get_processing_status
写入工具：classify_document（只改分类元数据）/ create_knowledge_note（只新建，
          绝不覆盖人工笔记；默认私人）。

禁止：执行 Shell、读取任意服务器目录、读取密钥、执行任意 SQL、删除或公开资料。
"""
from __future__ import annotations

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models import KnowledgeNote, LibraryFile
from app.services import access, categories, ingest, retrieval
from app.kb_models import (
    AgentToolCall,
    Document,
    DocumentRelation,
    IngestJob,
    KnowledgeCategory,
    KnowledgePoint,
)


class ToolError(Exception):
    pass


def _require_doc(db: Session, document_id) -> Document:
    try:
        did = int(document_id)
    except (TypeError, ValueError):
        raise ToolError("document_id 必须是整数")
    doc = db.get(Document, did)
    if doc is None:
        raise ToolError(f"文档不存在：{did}")
    # 已禁用 AI 的文件 / 文件夹（或已删除）不允许读取，避免绕过授权
    if not access.document_ai_allowed(db, doc):
        raise ToolError("该资料已禁止 AI 访问")
    return doc


def _num(value, default, lo, hi):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


# ---------------------------------------------------------------------------
# 工具实现
# ---------------------------------------------------------------------------
def tool_search_knowledge(db: Session, args: dict) -> dict:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("query 不能为空")
    limit = _num(args.get("limit"), 6, 1, 12)
    hits = retrieval.search(db, query, limit=limit)
    return {
        "query": query,
        "count": len(hits),
        "results": [
            {
                "document_id": h["document_id"],
                "title": h["document_title"],
                "page": h.get("page_start"),
                "section": h.get("section"),
                "chunk_id": h["chunk_id"],
                "snippet": (h.get("text") or "")[:1200],
                "score": round(float(h.get("score") or 0.0), 4),
            }
            for h in hits
        ],
    }


def tool_search_documents(db: Session, args: dict) -> dict:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("query 不能为空")
    limit = _num(args.get("limit"), 6, 1, 12)
    docs = retrieval.search_documents(db, query, limit=limit)
    return {"query": query, "count": len(docs), "documents": docs}


def tool_read_document_chunks(db: Session, args: dict) -> dict:
    from app.kb_models import DocumentChunk

    doc = _require_doc(db, args.get("document_id"))
    limit = _num(args.get("limit"), 4, 1, 8)
    q = db.query(DocumentChunk).filter(DocumentChunk.document_id == doc.id)
    chunk_ids = args.get("chunk_ids")
    if isinstance(chunk_ids, list) and chunk_ids:
        try:
            ids = [int(c) for c in chunk_ids][:limit]
        except (TypeError, ValueError):
            raise ToolError("chunk_ids 必须是整数数组")
        rows = q.filter(DocumentChunk.id.in_(ids)).order_by(DocumentChunk.ord.asc()).all()
    else:
        start = _num(args.get("start"), 0, 0, 100000)
        rows = q.order_by(DocumentChunk.ord.asc()).offset(start).limit(limit).all()
    total_chars = 0
    out = []
    for row in rows:
        if total_chars >= settings.ai_max_tool_result_chars:
            break
        text = (row.text or "")[: settings.ai_max_tool_result_chars]
        total_chars += len(text)
        out.append(
            {
                "chunk_id": row.id,
                "page": row.page_start,
                "section": row.section,
                "text": text,
            }
        )
    return {
        "document_id": doc.id,
        "title": doc.title or doc.original_name,
        "parse_status": doc.parse_status,
        "chunks": out,
    }


def tool_list_categories(db: Session, args: dict) -> dict:
    entries = categories.flat_tree_entries(db)
    return {
        "count": len(entries),
        "categories": [
            {
                "id": e["id"],
                "name": e["name"],
                "parent_id": e["parent_id"],
                "path": e["path"],
                "depth": e["depth"],
                "aliases": e["aliases"],
                "locked": e["locked"],
                "created_by": e["created_by"],
                "document_count": e["document_count"],
            }
            for e in entries
        ],
    }


def tool_classify_document(db: Session, args: dict) -> dict:
    doc = _require_doc(db, args.get("document_id"))
    path = args.get("path") or args.get("category_path")
    if not isinstance(path, list) or not path:
        raise ToolError("path 必须是分类名称数组，例如 [\"计算机\", \"Python\"]")
    path = [str(p).strip() for p in path if str(p).strip()][:4]
    if not path:
        raise ToolError("分类路径为空")
    if doc.category_id:
        current = db.get(KnowledgeCategory, doc.category_id)
        if current is not None and current.locked:
            raise ToolError("该资料分类已被人为锁定，不能自动修改")
    aliases = args.get("aliases")
    aliases = (
        [str(a).strip() for a in aliases if str(a).strip()][:8]
        if isinstance(aliases, list)
        else []
    )
    node = categories.resolve_category_path(db, path, created_by="ai", aliases=aliases)
    related_ids: list[int] = []
    raw_related = args.get("related_paths")
    if isinstance(raw_related, list):
        for item in raw_related[:2]:
            rel_path = item if isinstance(item, list) else [item]
            rel = categories.resolve_category_path(db, [str(p) for p in rel_path if str(p).strip()])
            if rel is not None and (node is None or rel.id != node.id):
                related_ids.append(rel.id)
    if node is not None:
        related_nodes = [
            c
            for c in (db.get(KnowledgeCategory, cid) for cid in related_ids)
            if c is not None
        ]
        categories.set_document_category(
            db,
            doc,
            node,
            related=related_nodes,
            reason=str(args.get("reason") or "")[:2000],
            source="ai",
        )
    if doc.library_file_id and node is not None:
        file = db.get(LibraryFile, doc.library_file_id)
        if file is not None and file.folder_id is None:
            folder = categories.mirror_folder(db, node)
            if folder is not None:
                file.folder_id = folder.id
    db.commit()
    return {
        "document_id": doc.id,
        "category_id": node.id if node else None,
        "path": categories.category_path_of(db, node.id) if node else path,
    }


def tool_generate_summary(db: Session, args: dict) -> dict:
    doc = _require_doc(db, args.get("document_id"))
    note = db.get(KnowledgeNote, doc.ai_note_id) if doc.ai_note_id else None
    if note is None and doc.library_file_id:
        note = (
            db.query(KnowledgeNote)
            .filter(
                KnowledgeNote.source == "ai_ingest",
                KnowledgeNote.library_file_id == doc.library_file_id,
            )
            .first()
        )
    if note is None:
        return {
            "document_id": doc.id,
            "available": False,
            "message": "该资料还没有生成摘要（可能尚未自动整理或解析失败），可先触发整理。",
            "parse_status": doc.parse_status,
            "parse_note": doc.parse_note,
        }
    return {
        "document_id": doc.id,
        "available": True,
        "title": note.title,
        "summary": note.summary,
        "tags": note.tags or [],
        "note_id": note.id,
    }


def tool_extract_knowledge(db: Session, args: dict) -> dict:
    doc = _require_doc(db, args.get("document_id"))
    rows = (
        db.query(KnowledgePoint)
        .filter(KnowledgePoint.document_id == doc.id)
        .order_by(KnowledgePoint.id.asc())
        .all()
    )
    return {
        "document_id": doc.id,
        "count": len(rows),
        "keypoints": [
            {"title": r.title, "content": r.content, "source_ref": r.source_ref}
            for r in rows
        ],
    }


def tool_find_related_documents(db: Session, args: dict) -> dict:
    doc = _require_doc(db, args.get("document_id"))
    rows = (
        db.query(DocumentRelation)
        .filter(DocumentRelation.src_document_id == doc.id)
        .order_by(DocumentRelation.score.desc())
        .limit(8)
        .all()
    )
    out = []
    for rel in rows:
        other = db.get(Document, rel.dst_document_id)
        if other is None or not access.document_ai_allowed(db, other):
            continue
        out.append(
            {
                "document_id": other.id,
                "title": other.title or other.original_name,
                "score": round(float(rel.score or 0.0), 4),
                "reason": rel.reason,
            }
        )
    return {"document_id": doc.id, "count": len(out), "related": out}


def tool_create_knowledge_note(db: Session, args: dict) -> dict:
    title = str(args.get("title") or "").strip()[:200]
    content = str(args.get("content") or "").strip()
    if not title:
        raise ToolError("title 不能为空")
    if not content:
        raise ToolError("content 不能为空")
    if len(content) > 200_000:
        raise ToolError("content 过长")
    library_file_id = None
    if args.get("document_id") is not None:
        doc = _require_doc(db, args.get("document_id"))
        library_file_id = doc.library_file_id
    tags = args.get("tags") if isinstance(args.get("tags"), list) else []
    note = KnowledgeNote(
        title=title,
        summary=str(args.get("summary") or "")[:500],
        content=content,
        folder=str(args.get("folder") or "AI 整理")[:200],
        tags=[str(t) for t in tags][:15],
        source="ai_agent",
        library_file_id=library_file_id,
        is_public=False,
    )
    db.add(note)
    db.commit()
    db.refresh(note)
    return {"note_id": note.id, "title": note.title, "is_public": False}


def tool_get_processing_status(db: Session, args: dict) -> dict:
    counts = dict(
        db.query(IngestJob.status, func.count(IngestJob.id))
        .group_by(IngestJob.status)
        .all()
    )
    recent = (
        db.query(IngestJob)
        .order_by(IngestJob.updated_at.desc())
        .limit(8)
        .all()
    )
    return {
        "counts": counts,
        "recent": [
            {
                "job_id": j.id,
                "status": j.status,
                "stage": j.stage,
                "library_file_id": j.library_file_id,
                "attempts": j.attempts,
                "error": (j.error or "")[:300],
            }
            for j in recent
        ],
    }


TOOL_HANDLERS = {
    "search_knowledge": tool_search_knowledge,
    "search_documents": tool_search_documents,
    "read_document_chunks": tool_read_document_chunks,
    "list_categories": tool_list_categories,
    "classify_document": tool_classify_document,
    "generate_summary": tool_generate_summary,
    "extract_knowledge": tool_extract_knowledge,
    "find_related_documents": tool_find_related_documents,
    "create_knowledge_note": tool_create_knowledge_note,
    "get_processing_status": tool_get_processing_status,
}


def _schema(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


TOOL_SCHEMAS = [
    _schema(
        "search_knowledge",
        "在已授权的个人知识库全文/语义检索，返回带页码/章节来源的原文片段。",
        {
            "query": {"type": "string", "description": "检索问题或关键词"},
            "limit": {"type": "integer", "description": "返回条数 1-12"},
        },
        ["query"],
    ),
    _schema(
        "search_documents",
        "按内容查找相关资料，返回文档级列表（标题、最佳页码、片段）。",
        {"query": {"type": "string"}, "limit": {"type": "integer"}},
        ["query"],
    ),
    _schema(
        "read_document_chunks",
        "读取指定资料的原文分块，用于核对与引用。",
        {
            "document_id": {"type": "integer"},
            "chunk_ids": {"type": "array", "items": {"type": "integer"}},
            "start": {"type": "integer"},
            "limit": {"type": "integer"},
        },
        ["document_id"],
    ),
    _schema("list_categories", "查看现有知识分类树，分类时优先复用。", {}, []),
    _schema(
        "classify_document",
        "把某份资料归入多级分类路径（优先复用已有同名/别名/近义节点，",
        {
            "document_id": {"type": "integer"},
            "path": {"type": "array", "items": {"type": "string"}},
            "aliases": {"type": "array", "items": {"type": "string"}},
            "related_paths": {
                "type": "array",
                "items": {"type": "array", "items": {"type": "string"}},
            },
            "reason": {"type": "string"},
        },
        ["document_id", "path"],
    ),
    _schema(
        "generate_summary",
        "读取某份资料已生成的摘要 / 标签（不重新调用模型）。",
        {"document_id": {"type": "integer"}},
        ["document_id"],
    ),
    _schema(
        "extract_knowledge",
        "读取某份资料已提取的知识点。",
        {"document_id": {"type": "integer"}},
        ["document_id"],
    ),
    _schema(
        "find_related_documents",
        "查找与某份资料相关的其他资料。",
        {"document_id": {"type": "integer"}},
        ["document_id"],
    ),
    _schema(
        "create_knowledge_note",
        "把整理结果保存为新的私人知识笔记（只新建，不覆盖已有笔记）。",
        {
            "title": {"type": "string"},
            "content": {"type": "string", "description": "Markdown 正文"},
            "summary": {"type": "string"},
            "folder": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "document_id": {"type": "integer"},
        },
        ["title", "content"],
    ),
    _schema("get_processing_status", "查询后台自动整理任务的队列与状态。", {}, []),
]


def execute_tool(db: Session, name: str, args: dict) -> tuple[dict, bool]:
    """执行工具，返回 (结果, 是否成功)。异常转为结构化错误，不中断循环。"""
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        return {"error": f"未知工具：{name}"}, False
    try:
        result = handler(db, args if isinstance(args, dict) else {})
        return result, True
    except ToolError as exc:
        return {"error": str(exc)}, False
    except Exception as exc:  # 工具内部错误不泄漏堆栈给模型
        return {"error": f"工具执行失败：{type(exc).__name__}"}, False


def summarise_for_log(result: dict) -> str:
    import json

    try:
        text = json.dumps(result, ensure_ascii=False)
    except Exception:
        text = str(result)
    return text[:800]
