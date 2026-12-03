"""SQLite 数据库连接与会话管理。

第一版按需求使用 SQLite，不需要额外数据库服务。
后续要换 PostgreSQL 时，只需要改 settings.database_url 和 connect_args。
"""
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import declarative_base, sessionmaker

from app.config import PROJECT_ROOT, settings


def _sqlite_raw_path(url: str) -> str | None:
    """取出 sqlite URL 里的原始文件路径；非 sqlite 或内存库返回 None。"""
    if not url.startswith("sqlite"):
        return None
    raw = urlparse(url).path
    if not raw or raw == ":memory:":
        return None
    # Windows 上 sqlite:///F:/x.db 的 path 是 "/F:/x.db"，去掉前导斜杠
    if os.name == "nt" and len(raw) > 2 and raw[0] == "/" and raw[2] == ":":
        raw = raw[1:]
    return raw


def _sqlite_path(url: str) -> Path | None:
    """把 sqlite URL 解析成绝对路径；非 sqlite 或内存库返回 None。"""
    raw = _sqlite_raw_path(url)
    return Path(raw).resolve() if raw else None


def _is_test_context() -> bool:
    """是否处于测试上下文。

    * 显式设置 CHENJI_TEST_MODE=1；或
    * 入口脚本位于仓库外的 ``_mako_tests`` 目录（所有认证/迁移测试脚本）。

    后者让保护自动生效：即使某个测试脚本忘了设置环境变量，也不会误连真实库。
    生产（uvicorn）的入口不含该目录，因此完全不受影响。
    """
    if os.environ.get("CHENJI_TEST_MODE") == "1":
        return True
    argv0 = (sys.argv[0] or "").replace("\\", "/")
    return "_mako_tests" in argv0


def _guard_test_database() -> None:
    """测试模式保护：拒绝连接项目内的数据库。

    曾经的教训：某个测试脚本漏设 DATABASE_URL，run_migrations() 直接迁移了
    本地开发库。测试一律应连临时库，这里在引擎创建前就硬性拦下。

    规则：测试上下文中数据库必须是**绝对路径**且**位于项目目录之外**。
    相对路径（例如默认的 sqlite:///./chenji_hub.db）直接拒绝，避免依赖
    进程工作目录、误落到真实库。生产环境不进入测试上下文，故无感。
    """
    if not _is_test_context():
        return
    raw = _sqlite_raw_path(settings.database_url)
    if raw is None:
        raise RuntimeError(
            "测试模式只允许使用项目外的临时 SQLite 数据库：请设置 DATABASE_URL。"
        )
    path = Path(raw)
    if not path.is_absolute():
        raise RuntimeError(
            f"测试模式拒绝相对数据库路径：{raw}。请使用项目外的绝对临时路径。"
        )
    path = path.resolve()
    try:
        path.relative_to(PROJECT_ROOT)
    except ValueError:
        return  # 不在项目目录内 → 视为临时库，放行
    raise RuntimeError(
        f"测试模式拒绝使用项目内数据库：{path}。"
        "请把 DATABASE_URL 指向项目外的临时文件。"
    )


_guard_test_database()

# SQLite 需要 check_same_thread=False 才能在 FastAPI 的多线程环境使用
connect_args = (
    {"check_same_thread": False, "timeout": 30}
    if settings.database_url.startswith("sqlite")
    else {}
)

engine = create_engine(settings.database_url, connect_args=connect_args)

# v1.8.0：API 进程与后台 Worker 共用同一个 SQLite 文件。
# WAL 允许读写并发，busy_timeout 让短时写锁冲突自动等待而不是立刻报错。
if settings.database_url.startswith("sqlite"):
    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):  # pragma: no cover - 连接级设置
        try:
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA busy_timeout=15000")
            cur.close()
        except Exception:
            pass
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    """FastAPI 依赖：每个请求一个数据库会话，用完关闭。"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _rebuild_users_table(existing: dict) -> None:
    """按新结构重建 users 表，保留 id 与全部已有数据（SQLite 专用）。

    SQLite 不支持直接去掉 NOT NULL 约束，只能重建整张表。users 只存登录账号，
    行数极少，重建代价可以忽略。整段放在一个事务里，失败会整体回滚，
    不会留下半张表。
    """
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE users_new (
                    id INTEGER NOT NULL PRIMARY KEY,
                    email VARCHAR(200),
                    password_hash VARCHAR(255),
                    is_admin BOOLEAN NOT NULL DEFAULT FALSE,
                    github_id INTEGER,
                    username VARCHAR(100) NOT NULL,
                    name VARCHAR(200),
                    avatar_url VARCHAR(500),
                    created_at DATETIME
                )
                """
            )
        )
        # 只搬原表里真实存在的列，缺失的新列走建表默认值（is_admin = FALSE）
        carried = [
            name
            for name in (
                "email",
                "password_hash",
                "github_id",
                "username",
                "name",
                "avatar_url",
                "created_at",
            )
            if name in existing
        ]
        columns = ", ".join(["id", *carried])
        conn.execute(
            text(f"INSERT INTO users_new ({columns}) SELECT {columns} FROM users")
        )
        conn.execute(text("DROP TABLE users"))
        conn.execute(text("ALTER TABLE users_new RENAME TO users"))
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_email ON users (email)"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_github_id ON users (github_id)"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_username ON users (username)"
            )
        )


def _seed_admin_flag() -> None:
    """把配置里老管理员用户名对应的账号标记为 is_admin。

    迁移期只做一次：原来「用户名等于 ADMIN_GITHUB_LOGIN 才算管理员」的规则，
    现在把权限落到 User 自己身上。之后管理员身份只由 users.is_admin 决定，
    与用户名或任何第三方账号无关。
    """
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE users SET is_admin = TRUE "
                "WHERE username = :username AND is_admin = FALSE"
            ),
            {"username": settings.admin_github_login},
        )


def run_migrations() -> None:
    """轻量幂等迁移：给 users 表补上本地账号登录所需的结构。

    项目第一版没有引入 Alembic，这里只用「加列 / 放开非空约束」这类
    向后兼容的操作：不改任何已有数据，不改主键 id，不重建业务表。
    全新数据库由 create_all 直接按新结构建表，本函数自动跳过。
    """
    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return

    columns = {c["name"]: c for c in inspector.get_columns("users")}

    # 1) 老结构里 github_id 是 NOT NULL，纯本地账号没有 GitHub id，需要允许为空
    migrated = False
    if columns.get("github_id") is not None and not columns["github_id"]["nullable"]:
        if engine.dialect.name == "sqlite":
            _rebuild_users_table(columns)
        else:
            with engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE users ALTER COLUMN github_id DROP NOT NULL")
                )
        migrated = True
        columns = {c["name"]: c for c in inspect(engine).get_columns("users")}

    # 2) 补齐本地登录字段（幂等：已存在的列不动）
    additions = [
        ("email", "VARCHAR(200)"),
        ("password_hash", "VARCHAR(255)"),
        ("is_admin", "BOOLEAN NOT NULL DEFAULT FALSE"),
        # 会话代次：重置密码时自增，旧 token 立即失效且重启后仍然失效
        ("session_epoch", "INTEGER NOT NULL DEFAULT 0"),
        # 已验证的联系方式：忘记密码时只把验证码发到这里
        ("phone_number", "VARCHAR(20)"),
        ("phone_verified_at", "DATETIME"),
        ("recovery_email", "VARCHAR(200)"),
        ("email_verified_at", "DATETIME"),
    ]
    with engine.begin() as conn:
        for name, ddl in additions:
            if name not in columns:
                conn.execute(text(f"ALTER TABLE users ADD COLUMN {name} {ddl}"))
                migrated = True
        conn.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_email ON users (email)")
        )
        # 手机号 / 恢复邮箱的唯一性由数据库约束保证：
        # 多个账号不能绑定同一个联系方式（SQLite 唯一索引允许多个 NULL）。
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_phone_number "
                "ON users (phone_number)"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_recovery_email "
                "ON users (recovery_email)"
            )
        )

    # 3) 首次升级时，把老管理员提升为 is_admin
    #    新增的 verification_challenges 表由 main.py 的 create_all 补建（幂等）
    if migrated:
        _seed_admin_flag()


def _utcnow_str() -> str:
    """迁移标记用的 UTC 时间字符串（与 ORM 的 naive UTC 存储一致）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")


def run_v170_migrations() -> None:
    """v1.7.0 幂等迁移：首页可编辑字段 + 旧内容安全迁移为统一知识笔记。

    * 只给 about_profiles 追加列，不改任何已有数据；
    * 旧 articles（published 保持公开、draft 保持私人）与旧 note_items（PDF 笔记）
      复制为 knowledge_notes，原始表与数据完整保留（归档），不做删除；
    * 迁移按 source + legacy_id 幂等，重复执行不会产生重复笔记。
    """
    from app.models import Article, KnowledgeNote, NoteItem

    inspector = inspect(engine)

    # 1) 关于我 / 首页可编辑字段（追加列，幂等）
    if "about_profiles" in inspector.get_table_names():
        existing = {c["name"] for c in inspector.get_columns("about_profiles")}
        additions = [
            ("site_title", "VARCHAR(200) DEFAULT '沉积 Learning Hub'"),
            ("site_subtitle", "VARCHAR(300) DEFAULT ''"),
            ("avatar_url", "VARCHAR(500) DEFAULT ''"),
            ("cover_url", "VARCHAR(500) DEFAULT ''"),
            ("home_markdown", "TEXT DEFAULT ''"),
            ("links", "JSON"),
            ("quick_links", "JSON"),
            ("home_modules", "JSON"),
        ]
        with engine.begin() as conn:
            for name, ddl in additions:
                if name not in existing:
                    conn.execute(
                        text(f"ALTER TABLE about_profiles ADD COLUMN {name} {ddl}")
                    )
            # 旧行的 JSON 列补成空数组，避免前端拿到 NULL
            for col in ("links", "quick_links", "home_modules"):
                conn.execute(
                    text(f"UPDATE about_profiles SET {col} = '[]' WHERE {col} IS NULL")
                )

    # 1b) AI 用量记录补列（v1.7.0 早期结构 → 增加 usage_estimated）
    if "ai_usage_logs" in inspect(engine).get_table_names():
        cols = {c["name"] for c in inspect(engine).get_columns("ai_usage_logs")}
        if "usage_estimated" not in cols:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "ALTER TABLE ai_usage_logs "
                        "ADD COLUMN usage_estimated BOOLEAN NOT NULL DEFAULT FALSE"
                    )
                )

    # 2) 旧文章 / 旧 PDF 笔记迁移为统一知识笔记（幂等，不删除旧数据）
    if "knowledge_notes" not in inspect(engine).get_table_names():
        return
    session = SessionLocal()
    try:
        # 迁移标记表：记录「这个旧条目已迁移过」。用户之后删除迁移出来的笔记，
        # 也不会在下次启动时被重新生成（避免“复活已删除内容”）。
        session.execute(
            text(
                "CREATE TABLE IF NOT EXISTS legacy_migration_marks ("
                "id INTEGER PRIMARY KEY, "
                "source VARCHAR(20) NOT NULL, "
                "legacy_id INTEGER NOT NULL, "
                "note_id INTEGER, "
                "created_at DATETIME, "
                "UNIQUE (source, legacy_id))"
            )
        )
        marks = {
            (row[0], row[1])
            for row in session.execute(
                text("SELECT source, legacy_id FROM legacy_migration_marks")
            ).all()
        }

        migrated_articles = {
            row[0]
            for row in session.query(KnowledgeNote.legacy_id)
            .filter(KnowledgeNote.source == "article")
            .all()
        }
        # 旧数据升级时已有迁移笔记但还没标记：补记标记，保持幂等
        for legacy_id in migrated_articles:
            if ("article", legacy_id) not in marks:
                session.execute(
                    text(
                        "INSERT OR IGNORE INTO legacy_migration_marks "
                        "(source, legacy_id, created_at) VALUES ('article', :lid, :ts)"
                    ),
                    {"lid": legacy_id, "ts": _utcnow_str()},
                )
                marks.add(("article", legacy_id))
        for art in session.query(Article).all():
            if ("article", art.id) in marks:
                continue
            note = KnowledgeNote(
                title=art.title or "无标题",
                summary=art.summary or "",
                content=art.content or "",
                folder=art.category or "",
                tags=list(art.tags or []),
                source="article",
                legacy_id=art.id,
                is_public=(art.status == "published"),
                created_at=art.created_at,
                updated_at=art.updated_at,
            )
            session.add(note)
            session.flush()
            session.execute(
                text(
                    "INSERT OR IGNORE INTO legacy_migration_marks "
                    "(source, legacy_id, note_id, created_at) "
                    "VALUES ('article', :lid, :nid, :ts)"
                ),
                {"lid": art.id, "nid": note.id, "ts": _utcnow_str()},
            )
        migrated_notes = {
            row[0]
            for row in session.query(KnowledgeNote.legacy_id)
            .filter(KnowledgeNote.source == "note_item")
            .all()
        }
        for lid in migrated_notes:
            if ("note_item", lid) not in marks:
                session.execute(
                    text(
                        "INSERT OR IGNORE INTO legacy_migration_marks "
                        "(source, legacy_id, created_at) "
                        "VALUES ('note_item', :lid, :ts)"
                    ),
                    {"lid": lid, "ts": _utcnow_str()},
                )
                marks.add(("note_item", lid))
        for item in session.query(NoteItem).all():
            if ("note_item", item.id) in marks:
                continue
            note = KnowledgeNote(
                title=item.title or "无标题",
                summary=item.description or "",
                content=item.description or "",
                folder="PDF 资料",
                tags=list(item.tags or []),
                source="note_item",
                legacy_id=item.id,
                file_name=item.file_name or "",
                file_path=item.file_path or "",
                file_size=item.file_size or 0,
                file_type=item.file_type or "pdf",
                is_public=bool(item.is_public),
                created_at=item.created_at,
                updated_at=item.updated_at,
            )
            session.add(note)
            session.flush()
            session.execute(
                text(
                    "INSERT OR IGNORE INTO legacy_migration_marks "
                    "(source, legacy_id, note_id, created_at) "
                    "VALUES ('note_item', :lid, :nid, :ts)"
                ),
                {"lid": item.id, "nid": note.id, "ts": _utcnow_str()},
            )
        session.commit()
    finally:
        session.close()


def run_v180_migrations() -> None:
    """v1.8.0 幂等迁移：AI 授权标记列 + FTS 索引表 + 默认设置。

    * 只给已有表追加列（不删不改旧数据）；
    * FTS5 虚拟表由索引层创建，缺失时检索自动回退 LIKE；
    * 新表由 create_all 建表（main / worker 启动时执行）。
    """
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    with engine.begin() as conn:
        if "library_files" in tables:
            cols = {c["name"] for c in inspector.get_columns("library_files")}
            if "ai_excluded" not in cols:
                conn.execute(
                    text(
                        "ALTER TABLE library_files "
                        "ADD COLUMN ai_excluded BOOLEAN NOT NULL DEFAULT FALSE"
                    )
                )
        if "library_folders" in tables:
            cols = {c["name"] for c in inspector.get_columns("library_folders")}
            if "ai_disabled" not in cols:
                conn.execute(
                    text(
                        "ALTER TABLE library_folders "
                        "ADD COLUMN ai_disabled BOOLEAN NOT NULL DEFAULT FALSE"
                    )
                )
        if "documents" in tables:
            cols = {c["name"] for c in inspector.get_columns("documents")}
            if "source_id" not in cols:
                conn.execute(text("ALTER TABLE documents ADD COLUMN source_id INTEGER"))
            if "index_version" not in cols:
                conn.execute(
                    text("ALTER TABLE documents ADD COLUMN index_version VARCHAR(80) DEFAULT ''")
                )
        if "ingest_jobs" in tables:
            cols = {c["name"] for c in inspector.get_columns("ingest_jobs")}
            if "classify_cache" not in cols:
                conn.execute(text("ALTER TABLE ingest_jobs ADD COLUMN classify_cache TEXT"))
            if "summarize_cache" not in cols:
                conn.execute(text("ALTER TABLE ingest_jobs ADD COLUMN summarize_cache TEXT"))
            if "heartbeat_at" not in cols:
                conn.execute(text("ALTER TABLE ingest_jobs ADD COLUMN heartbeat_at DATETIME"))
        if "agent_runs" in tables:
            cols = {c["name"] for c in inspector.get_columns("agent_runs")}
            if "citations" not in cols:
                conn.execute(text("ALTER TABLE agent_runs ADD COLUMN citations JSON"))
        # ---------------- v1.9.0 多级知识体系（仅追加列） ----------------
        if "knowledge_categories" in tables:
            cols = {c["name"] for c in inspector.get_columns("knowledge_categories")}
            if "aliases" not in cols:
                conn.execute(
                    text("ALTER TABLE knowledge_categories ADD COLUMN aliases JSON")
                )
            if "merged_into_id" not in cols:
                conn.execute(
                    text(
                        "ALTER TABLE knowledge_categories "
                        "ADD COLUMN merged_into_id INTEGER"
                    )
                )
        if "documents" in tables:
            cols = {c["name"] for c in inspector.get_columns("documents")}
            if "category_reason" not in cols:
                conn.execute(
                    text("ALTER TABLE documents ADD COLUMN category_reason TEXT")
                )
        if "library_folders" in tables:
            cols = {c["name"] for c in inspector.get_columns("library_folders")}
            if "category_id" not in cols:
                conn.execute(
                    text("ALTER TABLE library_folders ADD COLUMN category_id INTEGER")
                )
        if "app_settings" in tables:
            conn.execute(
                text(
                    "INSERT OR IGNORE INTO app_settings (key, value, updated_at) "
                    "VALUES ('auto_ingest_enabled', 'false', :ts)"
                ),
                {"ts": _utcnow_str()},
            )

    try:
        from app.services import indexing

        indexing.ensure_fts_schema(engine)
    except Exception:
        pass

    _backfill_primary_category_links()


def _backfill_primary_category_links() -> None:
    """为已有 documents.category_id 补齐主分类关联行（v1.9.0 迁移，幂等）。

    只新增缺失的 (document, category) 主关联，不修改、不删除任何旧数据；
    分类已被删除或文档无分类的跳过。可重复执行。
    """
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if not {"documents", "document_category_links", "knowledge_categories"} <= tables:
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO document_category_links "
                "(document_id, category_id, is_primary, source, reason, created_at) "
                "SELECT d.id, d.category_id, 1, 'backfill', "
                "'v1.9.0 迁移补齐历史主分类', :ts "
                "FROM documents d "
                "JOIN knowledge_categories k ON k.id = d.category_id "
                "WHERE d.category_id IS NOT NULL "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM document_category_links l "
                "  WHERE l.document_id = d.id AND l.category_id = d.category_id"
                ")"
            ),
            {"ts": _utcnow_str()},
        )
