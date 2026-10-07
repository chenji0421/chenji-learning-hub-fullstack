"""认证逻辑。

主要登录方式：**本站账号 + 密码**，流程是
1. 前端 POST /api/auth/login 提交 username 和 password
2. 后端查本站数据库的 users 表，用 Argon2id 校验 password_hash
3. 成功后签发 JWT，写进 HttpOnly Cookie（前端 JS 读不到，避免被 XSS 偷走）
4. 之后每个请求浏览器自动带上 Cookie，后端据此识别用户

整条链路不依赖 GitHub 或任何第三方身份服务：只要能打开本站，就能登录。

GitHub OAuth（/api/auth/github/start 与 /callback）作为迁移期保障保留，
回调同样改为写 Cookie，不再把 token 拼在跳转地址里。等本地登录验证稳定后，
第二阶段再整体删除。

角色判定：权限属于 User 本身（users.is_admin），不再按 GitHub 用户名推导。
"""
import uuid
from datetime import datetime, timedelta

import httpx
import jwt
from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import User

GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_URL = "https://api.github.com/user"

# 已登出的 JWT jti 黑名单（内存版，进程重启后清空）。
# 第一版单进程部署够用；以后多进程部署要换成 Redis 之类的共享存储。
_revoked_jti: set[str] = set()


def role_for_user(user: User) -> str:
    """角色直接取用户自身的 is_admin 标记。"""
    return "admin" if user.is_admin else "reader"


def create_access_token(user: User) -> str:
    """为登录用户签发 JWT，payload 带 role（前端展示用）和 jti（登出吊销用）。"""
    now = datetime.utcnow()
    payload = {
        "sub": str(user.id),
        "username": user.username,
        "role": role_for_user(user),
        "jti": uuid.uuid4().hex,
        "iat": now,
        "exp": now + timedelta(minutes=settings.auth_expire_minutes),
    }
    return jwt.encode(payload, settings.auth_secret, algorithm=settings.auth_algorithm)


# ---------------- 会话 Cookie ----------------

def set_session_cookie(response: Response, token: str) -> None:
    """把登录凭证写进 HttpOnly Cookie。

    SameSite=Lax：本站前后端同源，Lax 不影响正常使用，同时挡住跨站发起的
    表单 POST（CSRF 的主要途径）。
    Secure：线上是 https 自动开启，本地 http 开发自动关闭。
    """
    response.set_cookie(
        key=settings.cookie_name,
        value=token,
        max_age=settings.auth_expire_minutes * 60,
        httponly=True,
        secure=settings.use_secure_cookie,
        samesite=settings.cookie_same_site,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    """删除会话 Cookie（属性要和写入时一致，否则浏览器删不掉）。"""
    response.delete_cookie(
        key=settings.cookie_name,
        path="/",
        httponly=True,
        secure=settings.use_secure_cookie,
        samesite=settings.cookie_same_site,
    )


# ---------------- 请求身份解析 ----------------

def _decode_token(token: str) -> dict | None:
    """解出 JWT payload。签名不对 / 过期 / 已登出都返回 None。"""
    try:
        payload = jwt.decode(
            token, settings.auth_secret, algorithms=[settings.auth_algorithm]
        )
    except jwt.PyJWTError:
        return None
    if payload.get("jti") in _revoked_jti:
        return None
    return payload


def _user_from_request(request: Request, db: Session) -> User | None:
    """从请求 Cookie 里取出当前登录用户，没有或无效时返回 None。"""
    token = request.cookies.get(settings.cookie_name)
    if not token:
        return None
    payload = _decode_token(token)
    if payload is None:
        return None
    try:
        user_id = int(payload.get("sub", 0))
    except (TypeError, ValueError):
        return None
    return db.get(User, user_id)


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
) -> User:
    """返回当前登录用户，未登录 / 凭证失效时抛 401。"""
    token = request.cookies.get(settings.cookie_name)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录")
    payload = _decode_token(token)
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="登录已过期，请重新登录",
        )
    try:
        user_id = int(payload.get("sub", 0))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="登录已过期，请重新登录"
        )
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="用户不存在"
        )
    return user


def get_optional_user(
    request: Request,
    db: Session = Depends(get_db),
) -> User | None:
    """解析当前用户，但未登录 / 凭证无效时返回 None 而不是报错。

    用于「访客可访问、管理员有更多权限」的接口，例如文章详情——
    admin 登录后能看草稿，访客没登录也能看已发布文章。
    """
    return _user_from_request(request, db)


def require_admin(user: User = Depends(get_current_user)) -> User:
    """只有 users.is_admin 为真的用户可以管理内容。"""
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="只有管理员可以执行此操作",
        )
    return user


def revoke_session(request: Request) -> None:
    """把当前 Cookie 里 token 的 jti 加入吊销名单，该 token 立即失效。

    Cookie 缺失或无效时静默返回，保证登出是幂等的。
    """
    token = request.cookies.get(settings.cookie_name)
    if not token:
        return
    try:
        payload = jwt.decode(
            token, settings.auth_secret, algorithms=[settings.auth_algorithm]
        )
    except jwt.PyJWTError:
        return
    _revoked_jti.add(payload.get("jti", ""))


# ---------------- GitHub OAuth（迁移期保留） ----------------

def get_github_authorize_url() -> str:
    """拼出引导用户去 GitHub 授权的地址。"""
    return (
        f"{GITHUB_AUTHORIZE_URL}"
        f"?client_id={settings.github_client_id}"
        "&scope=read:user"
        f"&redirect_uri={settings.github_oauth_callback_url}"
    )


async def exchange_code_for_token(code: str) -> str:
    """用 GitHub 回调的 code 换取 access_token。"""
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            GITHUB_ACCESS_TOKEN_URL,
            headers={"Accept": "application/json"},
            data={
                "client_id": settings.github_client_id,
                "client_secret": settings.github_client_secret,
                "code": code,
                "redirect_uri": settings.github_oauth_callback_url,
            },
        )
        resp.raise_for_status()
        return resp.json().get("access_token", "")


async def get_github_user(access_token: str) -> dict:
    """用 access_token 拉取 GitHub 用户信息。"""
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            GITHUB_USER_URL,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        resp.raise_for_status()
        data = resp.json()
    return {
        "github_id": data.get("id"),
        "username": data.get("login"),
        "name": data.get("name") or "",
        "avatar_url": data.get("avatar_url") or "",
    }
