"""SQLite 数据库连接与会话管理。

第一版按需求使用 SQLite，不需要额外数据库服务。
后续要换 PostgreSQL 时，只需要改 settings.database_url 和 connect_args。
"""
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import declarative_base, sessionmaker

from app.config import settings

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
    与 GitHub 用户名无关。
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
    ]
    with engine.begin() as conn:
        for name, ddl in additions:
            if name not in columns:
                conn.execute(text(f"ALTER TABLE users ADD COLUMN {name} {ddl}"))
                migrated = True
        conn.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_email ON users (email)")
        )

    # 3) 首次升级时，把老管理员提升为 is_admin
    if migrated:
        _seed_admin_flag()
