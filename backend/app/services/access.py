"""v1.8.0 统一的 AI 访问范围校验。

文件或所在文件夹一旦被禁用 AI（ai_excluded / ai_disabled）或被删除，
其派生内容（文档、分块、向量、知识点、关联、AI 笔记）都不得再被检索、
读取或发送给外部模型。这里提供唯一入口，检索层和工具层都复用，避免
某个接口漏判导致私人资料被间接读取。
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import KnowledgeNote, LibraryFile, LibraryFolder


def file_ai_allowed(db: Session, library_file_id: int | None) -> bool:
    if library_file_id is None:
        return False
    file = db.get(LibraryFile, library_file_id)
    if file is None or file.is_deleted or file.ai_excluded:
        return False
    if file.folder_id is not None:
        folder = db.get(LibraryFolder, file.folder_id)
        if folder is not None and folder.ai_disabled:
            return False
    return True


def document_ai_allowed(db: Session, doc) -> bool:
    """文档是否仍可被 AI 访问。

    * 来源是资料库文件 → 走文件 / 文件夹授权校验；
    * 来源是知识笔记（无外部文件）→ 只有用户显式纳入索引的笔记才存在文档，
      允许访问；
    * 其他来源保守拒绝。
    """
    if doc is None:
        return False
    if doc.library_file_id is not None:
        return file_ai_allowed(db, doc.library_file_id)
    if doc.source_kind == "knowledge_note":
        # 人工笔记本身允许进入知识库；但若笔记关联了资料库文件，仍受文件 /
        # 文件夹授权约束，避免通过笔记绕过撤回。
        note = db.get(KnowledgeNote, doc.source_id) if doc.source_id else None
        if note is not None and note.library_file_id is not None:
            return file_ai_allowed(db, note.library_file_id)
        return True
    return False


def filter_allowed_hits(db: Session, hits: list[dict]) -> list[dict]:
    """过滤检索命中里已失去 AI 授权的文档，避免内容间接泄漏给模型。"""
    if not hits:
        return hits
    cache: dict[int, bool] = {}
    out = []
    for h in hits:
        did = h.get("document_id")
        if did not in cache:
            from app.kb_models import Document

            doc = db.get(Document, did) if did is not None else None
            cache[did] = document_ai_allowed(db, doc)
        if cache[did]:
            out.append(h)
    return out
