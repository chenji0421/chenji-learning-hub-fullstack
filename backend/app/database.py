"""SQLite 数据库连接与会话管理。

第一版按需求使用 SQLite，不需要额外数据库服务。
后续要换 PostgreSQL 时，只需要改 settings.database_url 和 connect_args。
"""
import os
import sys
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
    {"check_same_thread": False}
    if settings.database_url.startswith("sqlite")
    else {}
)

engine = create_engine(settings.database_url, connect_args=connect_args)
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
