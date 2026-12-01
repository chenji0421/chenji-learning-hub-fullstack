"""认证逻辑。

主要登录方式：**本站账号 + 密码**，流程是
1. 前端 POST /api/auth/login 提交 username 和 password
2. 后端查本站数据库的 users 表，用 Argon2id 校验 password_hash
3. 成功后签发 JWT，写进 HttpOnly Cookie（前端 JS 读不到，避免被 XSS 偷走）
4. 之后每个请求浏览器自动带上 Cookie，后端据此识别用户

整条链路不依赖 GitHub 或任何第三方身份服务：只要能打开本站，就能登录。
v1.6.2 起已移除 GitHub OAuth 登录，登录方式只有本站账号 + 密码；
历史 users.github_id 字段与数据保留，但不再参与任何认证或授权判断。

角色判定：权限属于 User 本身（users.is_admin），不再按用户名推导。
"""
import uuid
from datetime import datetime, timedelta

import jwt
from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import User

# 已登出的 JWT jti 黑名单（内存版，进程重启后清空）。
# 第一版单进程部署够用；以后多进程部署要换成 Redis 之类的共享存储。
_revoked_jti: set[str] = set()


def role_for_user(user: User) -> str:
    """角色直接取用户自身的 is_admin 标记。"""
    return "admin" if user.is_admin else "reader"


def create_access_token(user: User) -> str:
    """为登录用户签发 JWT，payload 带 role（前端展示用）和 jti（登出吊销用）。

    ep 是用户的会话代次（users.session_epoch）：重置 / 修改密码时数据库里的值 +1，
    旧 token 的 ep 对不上就会被拒绝。相比内存版 jti 黑名单，这个失效状态存在库里，
    服务重启后依然生效。
    """
    now = datetime.utcnow()
    payload = {
        "sub": str(user.id),
        "username": user.username,
        "role": role_for_user(user),
        "jti": uuid.uuid4().hex,
        "ep": int(user.session_epoch or 0),
        "iat": now,
        "exp": now + timedelta(minutes=settings.auth_expire_minutes),
    }
    return jwt.encode(payload, settings.auth_secret, algorithm=settings.auth_algorithm)


def _epoch_matches(payload: dict, user: User) -> bool:
    """token 里的会话代次是否仍与用户当前代次一致。"""
    try:
        return int(payload.get("ep", 0)) == int(user.session_epoch or 0)
    except (TypeError, ValueError):
        return False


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
    user = db.get(User, user_id)
    if user is None or not _epoch_matches(payload, user):
        return None
    return user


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
    if not _epoch_matches(payload, user):
        # 密码被重置 / 修改过：这个旧会话已经作废
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="登录已失效，请重新登录",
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
