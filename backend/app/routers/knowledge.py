"""统一知识笔记接口（v1.7.0）。

合并旧「文章」与「学习笔记」为知识笔记：Markdown 正文、标签、文件夹、公开 / 私人。
旧 articles / note_items 表仍完整保留（归档），本模块新建 knowledge_notes 记录；
旧内容迁移由 database.run_v170_migrations() 幂等完成。

可见性：新笔记默认私人（is_public=False）；访客只能读公开笔记。
"""
import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from sqlalchemy import String, cast, or_
from sqlalchemy.orm import Session

from app import auth as auth_service
from app.config import DATA_DIR
from app.database import get_db
from app.models import KnowledgeNote, LibraryFile, User
from app.schemas import (
    KnowledgeNoteCreate,
    KnowledgeNoteRead,
    KnowledgeNoteUpdate,
)

router = APIRouter(prefix="/api", tags=["knowledge"])


def _is_admin(user: User | None) -> bool:
    return user is not None and user.is_admin


def _visible_note(note_id: int, db: Session, user: User | None) -> KnowledgeNote:
    note = db.get(KnowledgeNote, note_id)
    if note is None or (not note.is_public and not _is_admin(user)):
        raise HTTPException(status_code=404, detail="笔记不存在")
    return note


def _sync_file_from_library(note: KnowledgeNote, db: Session) -> None:
    """把关联资料库文件的展示信息同步到笔记上（不改库文件本身）。"""
    if note.library_file_id is None:
        return
    lib = db.get(LibraryFile, note.library_file_id)
    if lib is None:
        raise HTTPException(status_code=400, detail="关联的资料文件不存在")
    note.file_name = lib.original_name
    note.file_size = lib.size
    note.file_type = lib.ext or ""


# ==================== 公开接口 ====================
@router.get("/knowledge", response_model=list[KnowledgeNoteRead])
def list_notes(
    q: str | None = None,
    folder: str | None = None,
    tag: str | None = None,
    db: Session = Depends(get_db),
    user: User | None = Depends(auth_service.get_optional_user),
):
    """笔记列表：管理员看全部，访客只看公开。支持关键字 / 文件夹 / 标签过滤。"""
    query = db.query(KnowledgeNote)
    if not _is_admin(user):
        query = query.filter(KnowledgeNote.is_public == True)  # noqa: E712
    if folder:
        query = query.filter(KnowledgeNote.folder == folder)
    if tag:
        query = query.filter(cast(KnowledgeNote.tags, String).like(f'%"{tag}"%'))
    if q and q.strip():
        like = f"%{q.strip()}%"
        query = query.filter(
            or_(
                KnowledgeNote.title.like(like),
                KnowledgeNote.summary.like(like),
                KnowledgeNote.content.like(like),
            )
        )
    return query.order_by(KnowledgeNote.updated_at.desc()).all()


@router.get("/knowledge/{note_id}", response_model=KnowledgeNoteRead)
def get_note(
    note_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(auth_service.get_optional_user),
):
    return _visible_note(note_id, db, user)


@router.get("/knowledge/{note_id}/file")
def get_note_file(
    note_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(auth_service.get_optional_user),
):
    """旧 PDF 笔记 / 关联文件的访问入口（可见性同笔记）。"""
    note = _visible_note(note_id, db, user)
    if note.library_file_id is not None:
        lib = db.get(LibraryFile, note.library_file_id)
        # 关联的资料文件可能有自己的可见性：公开笔记不得借此泄漏私人资料
        if (
            lib is not None
            and not lib.is_deleted
            and lib.storage_path
            and (lib.is_public or _is_admin(user))
        ):
            try:
                path = Path(lib.storage_path).resolve()
                path.relative_to(DATA_DIR.resolve())
            except ValueError:
                path = None
            if path is not None and path.is_file():
                return FileResponse(
                    path,
                    media_type="application/octet-stream",
                    filename=lib.original_name or path.name,
                    content_disposition_type="attachment",
                    headers={"X-Content-Type-Options": "nosniff"},
                )
    if note.file_path:
        path = Path(note.file_path).resolve()
        # 只允许读取 uploads 目录内的文件（不含数据库本身），
        # 避免被污染的 file_path 读到服务器数据库或任意文件。
        try:
            path.relative_to((DATA_DIR / "uploads").resolve())
        except ValueError:
            raise HTTPException(status_code=404, detail="文件不存在")
        if path.is_file():
            return FileResponse(
                path,
                media_type="application/pdf" if note.file_type == "pdf" else "application/octet-stream",
                filename=note.file_name or path.name,
                headers={"X-Content-Type-Options": "nosniff"},
            )
    raise HTTPException(status_code=404, detail="文件不存在")


@router.get("/knowledge/{note_id}/export")
def export_note(
    note_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(auth_service.get_optional_user),
):
    """导出为 Markdown 文件下载。"""
    note = _visible_note(note_id, db, user)
    body = f"# {note.title}\n\n"
    if note.summary:
        body += f"> {note.summary}\n\n"
    body += note.content or ""
    safe = re.sub(r"[\\/:*?\"<>|\r\n]+", "_", note.title or "note")[:50]
    # 头字段只能是 latin-1；中文文件名用 RFC 5987 的 filename* 编码
    from urllib.parse import quote

    quoted = quote(f"{safe}.md")
    return PlainTextResponse(
        body,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"note.md\"; filename*=UTF-8''{quoted}"
            )
        },
    )


# ==================== 管理接口 ====================
@router.post("/admin/knowledge", response_model=KnowledgeNoteRead, status_code=201)
def create_note(
    payload: KnowledgeNoteCreate,
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    data = payload.model_dump()
    note = KnowledgeNote(**data, source="manual")
    if note.library_file_id is not None:
        _sync_file_from_library(note, db)
    db.add(note)
    db.commit()
    db.refresh(note)
    return note


@router.put("/admin/knowledge/{note_id}", response_model=KnowledgeNoteRead)
def update_note(
    note_id: int,
    payload: KnowledgeNoteUpdate,
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    note = db.get(KnowledgeNote, note_id)
    if note is None:
        raise HTTPException(status_code=404, detail="笔记不存在")
    data = payload.model_dump(exclude_unset=True)
    for field, value in data.items():
        setattr(note, field, value)
    if "library_file_id" in data:
        _sync_file_from_library(note, db)
    db.commit()
    db.refresh(note)
    return note


@router.delete("/admin/knowledge/{note_id}", status_code=204)
def delete_note(
    note_id: int,
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    """删除知识笔记记录。原始资料文件（资料库 / 旧 PDF）不受影响。"""
    note = db.get(KnowledgeNote, note_id)
    if note is None:
        raise HTTPException(status_code=404, detail="笔记不存在")
    db.delete(note)
    db.commit()
