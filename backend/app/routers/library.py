"""个人资料库接口（v1.7.0）。

数据安全原则：
- 新建私人资料默认 is_public=False，只有管理员能读写；访客只能看公开且未删除的条目；
- 上传文件用随机内部标识存储，原始文件名只用于展示，绝不用于拼接路径；
- 下载 / 预览前把路径解析到存储目录内，拒绝路径穿越与符号链接逃逸；
- 不执行上传文件、不自动解压归档；仅在浏览器能安全渲染的格式提供在线预览。

接口：
公开：GET /api/library/folders  GET /api/library/files  GET /api/library/files/{id}/download|preview
管理：POST /api/admin/library/upload（multipart）  POST /api/admin/library/links
      PUT/DELETE 文件夹与文件  收藏 / 移动到回收站 / 恢复 / 彻底删除
"""
import mimetypes
import shutil
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from sqlalchemy import String, func, or_
from sqlalchemy.orm import Session

from app import auth as auth_service
from app.config import LIBRARY_UPLOAD_DIR, settings
from app.database import get_db
from app.models import LibraryFile, LibraryFolder, User
from app.schemas import (
    LibraryFileRead,
    LibraryFileUpdate,
    LibraryFolderCreate,
    LibraryFolderRead,
    LibraryFolderUpdate,
    LibraryLinkCreate,
    LibraryTextCreate,
)
from app.models import utcnow
from app.kb_models import KnowledgeCategory
from app.services import categories as category_service
from app.services import ingest as ingest_service

router = APIRouter(prefix="/api", tags=["library"])

# 允许上传的扩展名（小写）。归档只保存不自动解压，图片 / PDF / 文本可在线预览。
ALLOWED_EXT = {
    "pdf", "doc", "docx", "ppt", "pptx", "xls", "xlsx",
    "md", "markdown", "txt",
    "png", "jpg", "jpeg", "gif", "webp", "bmp", "svg",
    "epub", "zip", "rar", "7z", "tar", "gz", "tgz",
}
# 可在浏览器内安全内联预览的格式（svg 可能携带脚本，只允许下载，不内联）
PREVIEW_INLINE = {
    "pdf", "png", "jpg", "jpeg", "gif", "webp", "bmp", "md", "markdown", "txt",
}
TEXT_PREVIEW_EXT = {"md", "markdown", "txt"}
# 内联响应只按扩展名给出 MIME，绝不信任上传时客户端声明的 Content-Type，
# 防止「.png 实为 HTML」被浏览器当作网页执行（同源 XSS）。
SAFE_INLINE_MIME = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
}

# 上传内容嗅探：校验文件头与扩展名一致，拒绝伪装成图片 / PDF / 归档的主动内容
_IMAGE_MAGIC = {
    "png": lambda h: h.startswith(b"\x89PNG\r\n\x1a\n"),
    "jpg": lambda h: h.startswith(b"\xff\xd8\xff"),
    "jpeg": lambda h: h.startswith(b"\xff\xd8\xff"),
    "gif": lambda h: h[:6] in (b"GIF87a", b"GIF89a"),
    "webp": lambda h: h[:4] == b"RIFF" and h[8:12] == b"WEBP",
    "bmp": lambda h: h[:2] == b"BM",
}
_ARCHIVE_MAGIC = {
    "docx": lambda h: h[:4] == b"PK\x03\x04",
    "pptx": lambda h: h[:4] == b"PK\x03\x04",
    "xlsx": lambda h: h[:4] == b"PK\x03\x04",
    "epub": lambda h: h[:4] == b"PK\x03\x04",
    "zip": lambda h: h[:4] == b"PK\x03\x04",
    "7z": lambda h: h[:6] == b"7z\xbc\xaf\x27\x1c",
    "gz": lambda h: h[:2] == b"\x1f\x8b",
    "tgz": lambda h: h[:2] == b"\x1f\x8b",
}
# 这些格式只以 text/plain 或附件（octet-stream + attachment）返回，绝不内联执行，
# 因此不强制拒绝「看起来像 HTML/SVG」的内容；svg 归入此类（可下载、不内联）。
TEXT_LIKE_EXT = {"md", "markdown", "txt", "doc", "ppt", "xls", "rar", "tar", "svg"}


def _looks_like_active_content(head: bytes) -> bool:
    low = head[:1024].lstrip().lower()
    return (
        low.startswith(b"<!doctype html")
        or low.startswith(b"<html")
        or low.startswith(b"<script")
        or low.startswith(b"<svg")
        or (low.startswith(b"<?xml") and b"<svg" in low[:1024])
    )


def _validate_uploaded_content(path: Path, ext: str) -> None:
    """按扩展名校验真实内容；不一致时拒绝（防伪造扩展名）。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(1024)
    except OSError:
        raise HTTPException(status_code=400, detail="文件读取失败")
    if ext == "pdf" and not head.startswith(b"%PDF-"):
        raise HTTPException(status_code=400, detail="文件内容不是有效的 PDF")
    if ext in _IMAGE_MAGIC and not _IMAGE_MAGIC[ext](head):
        raise HTTPException(status_code=400, detail="文件内容与图片格式不符")
    if ext in _ARCHIVE_MAGIC and not _ARCHIVE_MAGIC[ext](head):
        raise HTTPException(status_code=400, detail="文件内容与归档格式不符")
    if ext not in TEXT_LIKE_EXT and _looks_like_active_content(head):
        raise HTTPException(status_code=400, detail="拒绝上传可主动执行的内容（HTML/SVG/脚本）")


def _is_admin(user: User | None) -> bool:
    return user is not None and user.is_admin


def _ext_of(name: str) -> str:
    return Path(name or "").suffix.lower().lstrip(".")


def _safe_storage_path(file: LibraryFile) -> Path:
    """把数据库里的存储路径解析成真实路径，并确认仍在资料库目录内。

    防止数据库被污染（或被篡改）时借 file_path 读取任意服务器文件。
    """
    if not file.storage_path:
        raise HTTPException(status_code=404, detail="文件不存在")
    root = LIBRARY_UPLOAD_DIR.resolve()
    path = Path(file.storage_path).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=400, detail="非法文件路径")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return path


def _library_used_bytes(db: Session) -> int:
    total = (
        db.query(func.coalesce(func.sum(LibraryFile.size), 0))
        .filter(LibraryFile.is_deleted == False)  # noqa: E712
        .scalar()
    )
    return int(total or 0)


def _ensure_capacity(db: Session, incoming: int) -> None:
    """总容量与磁盘空间保护：空间不足直接拒绝，不写半个文件。"""
    limit = int(settings.library_total_limit_gb * 1024 * 1024 * 1024)
    if limit > 0 and _library_used_bytes(db) + incoming > limit:
        raise HTTPException(
            status_code=413,
            detail=f"资料库总容量已达上限（{settings.library_total_limit_gb} GB）",
        )
    LIBRARY_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    try:
        free = shutil.disk_usage(LIBRARY_UPLOAD_DIR).free
    except OSError:
        free = 0
    # 至少保留 256MB 余量，避免把磁盘写满影响数据库
    if free and free < incoming + 256 * 1024 * 1024:
        raise HTTPException(status_code=507, detail="服务器磁盘空间不足")


def _read_file_for(file: LibraryFile, user: User | None) -> Path:
    """校验可见性并返回可读路径。非公开文件只有管理员能读。"""
    if not file.is_public and not _is_admin(user):
        raise HTTPException(status_code=404, detail="文件不存在")
    if file.kind == "link":
        raise HTTPException(status_code=400, detail="链接类型没有本地文件")
    return _safe_storage_path(file)


# ==================== 文件夹 ====================
@router.get("/library/folders", response_model=list[LibraryFolderRead])
def list_folders(
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    """文件夹仅管理员可见（资料库是私人空间）。带多级 parent_id 与文件数。"""
    counts = dict(
        db.query(LibraryFile.folder_id, func.count(LibraryFile.id))
        .filter(
            LibraryFile.is_deleted == False,  # noqa: E712
            LibraryFile.folder_id != None,  # noqa: E711
        )
        .group_by(LibraryFile.folder_id)
        .all()
    )
    rows = (
        db.query(LibraryFolder)
        .order_by(LibraryFolder.sort_order.asc(), LibraryFolder.id.asc())
        .all()
    )
    return [
        {
            "id": f.id,
            "name": f.name,
            "parent_id": f.parent_id,
            "sort_order": f.sort_order,
            "ai_disabled": bool(f.ai_disabled),
            "category_id": f.category_id,
            "file_count": int(counts.get(f.id, 0)),
            "created_at": f.created_at,
            "updated_at": f.updated_at,
        }
        for f in rows
    ]


@router.post(
    "/admin/library/folders", response_model=LibraryFolderRead, status_code=201
)
def create_folder(
    payload: LibraryFolderCreate,
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    if payload.parent_id is not None and db.get(LibraryFolder, payload.parent_id) is None:
        raise HTTPException(status_code=400, detail="父文件夹不存在")
    folder = LibraryFolder(**payload.model_dump())
    db.add(folder)
    db.commit()
    db.refresh(folder)
    return folder


@router.put(
    "/admin/library/folders/{folder_id}", response_model=LibraryFolderRead
)
def update_folder(
    folder_id: int,
    payload: LibraryFolderUpdate,
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    folder = db.get(LibraryFolder, folder_id)
    if folder is None:
        raise HTTPException(status_code=404, detail="文件夹不存在")
    if payload.parent_id == folder_id:
        raise HTTPException(status_code=400, detail="文件夹不能作为自己的父级")
    data = payload.model_dump(exclude_unset=True)
    # 防环：不能移动到自己的后代文件夹下
    if "parent_id" in data and data["parent_id"] is not None:
        parent_folder = db.get(LibraryFolder, data["parent_id"])
        if parent_folder is None:
            raise HTTPException(status_code=400, detail="父文件夹不存在")
        seen: set[int] = set()
        cur = parent_folder
        while cur is not None and cur.id not in seen:
            if cur.id == folder_id:
                raise HTTPException(
                    status_code=400, detail="不能移动到自己的子文件夹下"
                )
            seen.add(cur.id)
            cur = db.get(LibraryFolder, cur.parent_id) if cur.parent_id else None
    # 镜像文件夹与知识分类保持同步（避免出现两套冲突的目录）
    if folder.category_id:
        cat = db.get(KnowledgeCategory, folder.category_id)
        if cat is not None:
            if data.get("name"):
                cat.name = str(data["name"]).strip()[:120] or cat.name
            if "parent_id" in data:
                parent_cat_id = None
                if data["parent_id"] is not None:
                    pf = db.get(LibraryFolder, data["parent_id"])
                    if pf is not None and pf.category_id:
                        parent_cat_id = pf.category_id
                ok, why = category_service.can_move(db, cat.id, parent_cat_id)
                if not ok:
                    raise HTTPException(status_code=400, detail=why)
                cat.parent_id = parent_cat_id
    became_disabled = data.get("ai_disabled") is True and not folder.ai_disabled
    for field, value in data.items():
        setattr(folder, field, value)
    db.commit()
    if became_disabled:
        # 文件夹禁止 AI：清理其中所有资料的派生索引（原始文件与人工笔记保留）
        for f in db.query(LibraryFile).filter(LibraryFile.folder_id == folder_id).all():
            ingest_service.purge_derived_for_file(db, f.id)
    db.refresh(folder)
    return folder


@router.delete("/admin/library/folders/{folder_id}", status_code=204)
def delete_folder(
    folder_id: int,
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    """删除文件夹：其中的文件移到收集箱，子文件夹提升一级；不删除任何文件。"""
    folder = db.get(LibraryFolder, folder_id)
    if folder is None:
        raise HTTPException(status_code=404, detail="文件夹不存在")
    db.query(LibraryFile).filter(LibraryFile.folder_id == folder_id).update(
        {LibraryFile.folder_id: None}
    )
    db.query(LibraryFolder).filter(LibraryFolder.parent_id == folder_id).update(
        {LibraryFolder.parent_id: folder.parent_id}
    )
    db.delete(folder)
    db.commit()


# ==================== 文件列表 ====================
@router.get("/library/files", response_model=list[LibraryFileRead])
def list_files(
    folder_id: int | None = None,
    inbox: bool = False,
    q: str | None = None,
    tag: str | None = None,
    favorite: bool = False,
    trash: bool = False,
    kind: str | None = None,
    db: Session = Depends(get_db),
    user: User | None = Depends(auth_service.get_optional_user),
):
    """文件列表。管理员看全部（可按回收站过滤），访客只看公开且未删除。"""
    admin = _is_admin(user)
    query = db.query(LibraryFile)
    if admin:
        query = query.filter(
            LibraryFile.is_deleted == (True if trash else False)
        )
    else:
        query = query.filter(
            LibraryFile.is_deleted == False,  # noqa: E712
            LibraryFile.is_public == True,  # noqa: E712
        )
        trash = False
    if inbox:
        query = query.filter(LibraryFile.folder_id.is_(None))
    elif folder_id is not None:
        query = query.filter(LibraryFile.folder_id == folder_id)
    if kind:
        query = query.filter(LibraryFile.kind == kind)
    if favorite:
        query = query.filter(LibraryFile.is_favorite == True)  # noqa: E712
    if tag:
        # 标签用 JSON 数组存，按 "tag" 字符串包含匹配（数据量小，够用）
        query = query.filter(func.cast(LibraryFile.tags, String).like(f'%"{tag}"%'))
    if q:
        like = f"%{q.strip()}%"
        query = query.filter(
            or_(
                LibraryFile.original_name.like(like),
                LibraryFile.note.like(like),
            )
        )
    return query.order_by(LibraryFile.updated_at.desc()).all()


@router.get("/library/files/{file_id}", response_model=LibraryFileRead)
def get_file(
    file_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(auth_service.get_optional_user),
):
    file = db.get(LibraryFile, file_id)
    if file is None or file.is_deleted:
        raise HTTPException(status_code=404, detail="文件不存在")
    if not file.is_public and not _is_admin(user):
        raise HTTPException(status_code=404, detail="文件不存在")
    return file


@router.get("/library/files/{file_id}/download")
def download_file(
    file_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(auth_service.get_optional_user),
):
    file = db.get(LibraryFile, file_id)
    if file is None or file.is_deleted:
        raise HTTPException(status_code=404, detail="文件不存在")
    path = _read_file_for(file, user)
    # 下载一律按附件处理；不信任上传时声明的 Content-Type，统一用 octet-stream，
    # 并用 nosniff 阻止浏览器猜类型后直接执行。
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=file.original_name or path.name,
        content_disposition_type="attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/library/files/{file_id}/preview")
def preview_file(
    file_id: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(auth_service.get_optional_user),
):
    """在线预览：PDF / 图片内联，文本 / Markdown 返回纯文本。其它格式请下载。"""
    file = db.get(LibraryFile, file_id)
    if file is None or file.is_deleted:
        raise HTTPException(status_code=404, detail="文件不存在")
    path = _read_file_for(file, user)
    ext = (file.ext or "").lower()

    if ext in TEXT_PREVIEW_EXT:
        # 只读前 512KB，避免超大文本拖垮响应
        with open(path, "rb") as fh:
            raw = fh.read(512 * 1024)
        return PlainTextResponse(raw.decode("utf-8", errors="replace"))

    if ext in PREVIEW_INLINE:
        # 只按扩展名白名单给出 MIME（pdf / 图片），不用上传时的 content_type
        media = SAFE_INLINE_MIME.get(ext)
        if media is None:
            raise HTTPException(status_code=415, detail="该格式暂不支持在线预览，请下载查看")
        return FileResponse(
            path,
            media_type=media,
            content_disposition_type="inline",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; frame-ancestors 'self'",
            },
        )

    raise HTTPException(status_code=415, detail="该格式暂不支持在线预览，请下载查看")


# ==================== 上传 / 链接 / 编辑 ====================
@router.post("/admin/library/upload", response_model=LibraryFileRead, status_code=201)
def upload_file(
    file: UploadFile = File(...),
    folder_id: int | None = Form(None),
    tags: str = Form(""),
    note: str = Form(""),
    is_public: bool = Form(False),
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    """上传单个资料文件（批量上传由前端多次调用本接口）。"""
    original = file.filename or "未命名"
    ext = _ext_of(original)
    if ext not in ALLOWED_EXT:
        raise HTTPException(status_code=400, detail=f"不支持的文件类型：.{ext or '无扩展名'}")
    if folder_id is not None and db.get(LibraryFolder, folder_id) is None:
        raise HTTPException(status_code=400, detail="目标文件夹不存在")

    max_bytes = settings.library_max_file_mb * 1024 * 1024
    LIBRARY_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    stored = f"{uuid4().hex}.{ext}" if ext else uuid4().hex
    dest = LIBRARY_UPLOAD_DIR / stored
    written = 0
    try:
        with open(dest, "wb") as out:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"单个文件不能超过 {settings.library_max_file_mb}MB",
                    )
                out.write(chunk)
        _validate_uploaded_content(dest, ext)
        _ensure_capacity(db, written)
    except (HTTPException, OSError):
        dest.unlink(missing_ok=True)
        raise
    if written == 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="不能上传空文件")

    mime = file.content_type or mimetypes.guess_type(original)[0] or "application/octet-stream"
    record = LibraryFile(
        kind="file",
        original_name=original[:255],
        stored_name=stored,
        storage_path=str(dest),
        mime_type=mime,
        ext=ext,
        size=written,
        folder_id=folder_id,
        tags=[t.strip() for t in tags.split(",") if t.strip()],
        note=note[:500],
        is_public=is_public,
        is_favorite=False,
        is_deleted=False,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    # v1.8.0：若已开启自动整理授权且文件 / 文件夹未被禁用，上传后自动入队。
    # 仅创建任务，实际处理由独立 Worker 完成（浏览器关闭不影响）。
    ingest_service.maybe_auto_enqueue(db, record)
    db.commit()
    db.refresh(record)
    return record


@router.post("/admin/library/links", response_model=LibraryFileRead, status_code=201)
def create_link(
    payload: LibraryLinkCreate,
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    """保存网络资源链接（不下载远端内容）。"""
    url = (payload.link_url or "").strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(status_code=400, detail="链接必须以 http:// 或 https:// 开头")
    if payload.folder_id is not None and db.get(LibraryFolder, payload.folder_id) is None:
        raise HTTPException(status_code=400, detail="目标文件夹不存在")
    record = LibraryFile(
        kind="link",
        original_name=(payload.original_name or url)[:255],
        link_url=url[:1000],
        tags=list(payload.tags or []),
        note=(payload.note or "")[:500],
        folder_id=payload.folder_id,
        is_public=payload.is_public,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


@router.post("/admin/library/text", response_model=LibraryFileRead, status_code=201)
def create_text(
    payload: LibraryTextCreate,
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    """直接粘贴文字到资料库。

    文本保存为一个真实的 .txt 文件（随机内部标识），从而复用既有的解析 / 索引 /
    自动整理 / 预览 / 下载 / 备份链路，不需要新的数据模型或解析分支。
    """
    content = payload.content or ""
    if not content.strip():
        raise HTTPException(status_code=400, detail="粘贴内容不能为空")
    if payload.folder_id is not None and db.get(LibraryFolder, payload.folder_id) is None:
        raise HTTPException(status_code=400, detail="目标文件夹不存在")

    data = content.encode("utf-8")
    max_bytes = int(settings.library_max_file_mb * 1024 * 1024)
    if len(data) > max_bytes:
        raise HTTPException(
            status_code=413, detail=f"粘贴内容不能超过 {settings.library_max_file_mb}MB"
        )
    _ensure_capacity(db, len(data))

    stored = f"{uuid4().hex}.txt"
    dest = LIBRARY_UPLOAD_DIR / stored
    LIBRARY_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    try:
        dest.write_bytes(data)
    except OSError:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="保存粘贴内容失败")

    title = (payload.title or "粘贴文本").strip()[:240] or "粘贴文本"
    record = LibraryFile(
        kind="file",
        original_name=f"{title}.txt"[:255],
        stored_name=stored,
        storage_path=str(dest),
        mime_type="text/plain; charset=utf-8",
        ext="txt",
        size=len(data),
        folder_id=payload.folder_id,
        tags=[str(t).strip() for t in (payload.tags or []) if str(t).strip()],
        note="",
        is_public=payload.is_public,
        is_favorite=False,
        is_deleted=False,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    ingest_service.maybe_auto_enqueue(db, record)
    db.commit()
    db.refresh(record)
    return record


@router.put("/admin/library/files/{file_id}", response_model=LibraryFileRead)
def update_file(
    file_id: int,
    payload: LibraryFileUpdate,
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    file = db.get(LibraryFile, file_id)
    if file is None:
        raise HTTPException(status_code=404, detail="文件不存在")
    data = payload.model_dump(exclude_unset=True)
    if "folder_id" in data and data["folder_id"] is not None:
        if db.get(LibraryFolder, data["folder_id"]) is None:
            raise HTTPException(status_code=400, detail="目标文件夹不存在")
    for field, value in data.items():
        if field == "original_name" and value is not None:
            value = value[:255]
        setattr(file, field, value)
    db.commit()
    # 禁止 AI / 移入禁止 AI 的文件夹 → 清理派生索引
    excluded_now = file.ai_excluded
    if file.folder_id is not None:
        folder = db.get(LibraryFolder, file.folder_id)
        if folder is not None and folder.ai_disabled:
            excluded_now = True
    if excluded_now:
        ingest_service.purge_derived_for_file(db, file.id)
    else:
        # 重新允许 AI 且已开启自动整理 → 重新入队
        ingest_service.maybe_auto_enqueue(db, file)
    db.commit()
    db.refresh(file)
    return file


@router.delete("/admin/library/files/{file_id}", status_code=204)
def trash_file(
    file_id: int,
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    """移入回收站（软删除），不立即删除物理文件。"""
    file = db.get(LibraryFile, file_id)
    if file is None:
        raise HTTPException(status_code=404, detail="文件不存在")
    file.is_deleted = True
    file.deleted_at = utcnow()
    db.commit()
    # 删除资料时同步更新知识索引（派生数据），人工笔记内容保留
    ingest_service.purge_derived_for_file(db, file.id)


@router.post("/admin/library/files/{file_id}/restore", response_model=LibraryFileRead)
def restore_file(
    file_id: int,
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    file = db.get(LibraryFile, file_id)
    if file is None:
        raise HTTPException(status_code=404, detail="文件不存在")
    file.is_deleted = False
    file.deleted_at = None
    db.commit()
    # 恢复后按授权范围重新整理（此前删除时已清理派生索引）
    ingest_service.maybe_auto_enqueue(db, file)
    db.commit()
    db.refresh(file)
    return file


@router.delete("/admin/library/files/{file_id}/permanent", status_code=204)
def delete_file_permanently(
    file_id: int,
    db: Session = Depends(get_db),
    _admin=Depends(auth_service.require_admin),
):
    """从回收站彻底删除：删除物理文件并移除数据库记录。"""
    file = db.get(LibraryFile, file_id)
    if file is None:
        raise HTTPException(status_code=404, detail="文件不存在")
    if file.storage_path:
        # 只允许删除资料库目录内的文件：即便数据库被污染也不能借此删系统文件
        root = LIBRARY_UPLOAD_DIR.resolve()
        try:
            target = Path(file.storage_path).resolve()
            target.relative_to(root)
        except ValueError:
            target = None
        if target is not None:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
    ingest_service.purge_derived_for_file(db, file.id)
    db.delete(file)
    db.commit()
