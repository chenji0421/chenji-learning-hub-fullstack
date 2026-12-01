#!/usr/bin/env python
"""为已有账号设置本站登录密码（一次性初始化 / 之后重置都用这个）。

登录方式是**本站账号 + 密码**：账号就是 users.username（也就是原来 GitHub 登录
用的那个用户名，例如 chenji0421），密码用 Argon2id 存哈希。整条登录链路只查本站
数据库，不依赖 GitHub 或任何第三方身份服务。

用法（在 backend 目录下执行）：

    python scripts/set_local_password.py
    python scripts/set_local_password.py --email me@example.com   # 可选，顺手记个邮箱

线上 Docker 部署里执行：

    docker compose exec backend python scripts/set_local_password.py

设计要点：
- 只更新**已有**账号，绝不新建重复用户；原来的 User id、username、历史数据、
  管理员权限全部不变。只有数据库里一个账号都没有时（全新部署）才会创建新账号。
- 密码用 getpass 交互输入，不出现在命令行参数、shell 历史、日志或任何文件里。
- 明文密码不写库：库里只存 Argon2id 哈希。
- email 是**可选**资料：本地登录不需要它，直接回车就是 NULL，留给将来找回密码用。
- 刻意不做成 HTTP 接口——那种「设置管理员密码」的公开接口风险太高。
"""
import argparse
import getpass
import sys
from pathlib import Path

from sqlalchemy import func

# 让脚本能直接 import app.*（backend/scripts/xxx.py -> backend/）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402
from app.database import Base, SessionLocal, engine, run_migrations  # noqa: E402
from app.models import User  # noqa: E402
from app.security import hash_password  # noqa: E402

MIN_PASSWORD_LENGTH = 8


def describe(user: User) -> str:
    return (
        f"id={user.id}  username={user.username}  "
        f"is_admin={user.is_admin}  email={user.email or '（未设置）'}"
    )


def choose_from(users: list[User], title: str) -> User:
    """账号多于一个时，让操作者手动选。"""
    print(title)
    for index, user in enumerate(users, start=1):
        print(f"  [{index}] {describe(user)}")
    while True:
        raw = input(f"输入序号（1-{len(users)}）：").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(users):
            return users[int(raw) - 1]
        print("  输入无效，请重新输入。")


def find_target_user(db) -> User | None:
    """定位要设置密码的账号。

    优先级：唯一的管理员 → 多个管理员时让操作者选 → 配置里的老管理员用户名 →
    全库唯一的账号 → 多账号时让操作者选 → 一个都没有则返回 None（走新建流程）。
    """
    admins = db.query(User).filter(User.is_admin.is_(True)).order_by(User.id).all()
    if len(admins) == 1:
        return admins[0]
    if len(admins) > 1:
        return choose_from(admins, "检测到多个管理员账号，请选择要设置密码的账号：")

    named = (
        db.query(User).filter(User.username == settings.admin_github_login).first()
    )
    if named is not None:
        return named

    everyone = db.query(User).order_by(User.id).all()
    if len(everyone) == 1:
        return everyone[0]
    if len(everyone) > 1:
        return choose_from(everyone, "请选择要设置密码的账号：")
    return None


def ask_optional_email(default: str | None) -> str:
    """可选邮箱：直接回车 = 不设置。

    本地登录用账号（username），不看邮箱，所以这里不做强制；邮箱只作为
    将来「忘记密码」时的资料保留。
    """
    hint = f"（回车沿用 {default}）" if default else "（可留空，直接回车跳过）"
    while True:
        value = input(f"请输入邮箱{hint}：").strip().lower()
        if not value:
            return default or ""
        if "@" not in value or value.startswith("@") or value.endswith("@"):
            print("  邮箱格式看起来不对，请重新输入，或直接回车跳过。")
            continue
        return value


def ask_password() -> str:
    """交互输入新密码，两次确认，输入过程不回显。"""
    while True:
        password = getpass.getpass(f"请输入新密码（至少 {MIN_PASSWORD_LENGTH} 位，输入时不显示）：")
        if len(password) < MIN_PASSWORD_LENGTH:
            print(f"  密码太短，至少 {MIN_PASSWORD_LENGTH} 位。")
            continue
        confirm = getpass.getpass("请再输入一次确认：")
        if password != confirm:
            print("  两次输入不一致，请重新输入。")
            continue
        return password


def main() -> int:
    parser = argparse.ArgumentParser(
        description="为已有账号设置本站登录密码（只更新，不新建重复用户）"
    )
    parser.add_argument("--email", help="可选邮箱；不传则交互询问，可留空")
    args = parser.parse_args()

    # 确保表结构是最新的（正常由应用启动时执行，这里兜底，保证脚本可以独立运行）
    Base.metadata.create_all(bind=engine)
    run_migrations()

    db = SessionLocal()
    try:
        user = find_target_user(db)

        if user is None:
            print("数据库里还没有任何账号，将创建一个新的本地管理员账号。")
            while True:
                username = (
                    input("请输入登录账号（用户名，回车使用 admin）：").strip() or "admin"
                )
                clash = (
                    db.query(User)
                    .filter(func.lower(User.username) == username.lower())
                    .first()
                )
                if clash is None:
                    break
                print(f"  账号 {username} 已存在，请换一个。")
            user = User(username=username, name=username, is_admin=True)
            db.add(user)
            db.commit()
            db.refresh(user)
            print(f"已创建账号：{describe(user)}")

        print(f"\n目标账号：{describe(user)}")
        print(f"登录账号（username）就是：{user.username}")

        # email 可选：本地登录不依赖它
        email = args.email.strip().lower() if args.email else ask_optional_email(user.email)
        if email:
            # 邮箱若填写就必须全局唯一，否则将来找回密码无法定位账号
            clash = (
                db.query(User)
                .filter(func.lower(User.email) == email, User.id != user.id)
                .first()
            )
            if clash is not None:
                print(
                    f"邮箱 {email} 已被账号 id={clash.id}（{clash.username}）占用，请换一个。",
                    file=sys.stderr,
                )
                return 1

        password = ask_password()

        if email:
            user.email = email
        user.password_hash = hash_password(password)
        # CLI 重置同样是「换密码」：会话代次 +1，让旧 token 立即失效。
        # 该值存在数据库里，服务重启后依然有效。
        user.session_epoch = int(user.session_epoch or 0) + 1
        # 顺带作废该用户尚未消费的验证码挑战，避免旧验证码在重置后继续可用。
        from app import verification  # 延迟导入，避免脚本顶部无谓依赖

        verification.invalidate_user_challenges(db, user.id)

        if not user.is_admin:
            answer = input("该账号目前不是管理员，是否设为管理员？[y/N] ").strip().lower()
            if answer in ("y", "yes"):
                user.is_admin = True

        db.commit()
        db.refresh(user)

        print("\n设置完成：")
        print(f"  {describe(user)}")
        print(f"  密码哈希算法：{user.password_hash.split('$')[1] if user.password_hash else '-'}")
        print(f"\n现在可以用账号 {user.username} + 刚才的密码在网站上登录了。")
        print("登录不再需要 GitHub；邮箱只是可选资料。")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
