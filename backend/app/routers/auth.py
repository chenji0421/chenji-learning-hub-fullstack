"""认证接口。

本地登录（主要方式）：
    POST /api/auth/login           账号 + 密码登录，发 HttpOnly Cookie
    GET  /api/auth/me              当前登录用户
    POST /api/auth/logout          登出，吊销凭证并清 Cookie
    POST /api/auth/change-password 修改密码，需要当前密码

GitHub OAuth（迁移期保留，之后整体删除）：
    GET  /api/auth/github/start
    GET  /api/auth/github/callback
"""
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import auth as auth_service
from app import security
from app.config import settings
from app.database import get_db
from app.models import User
from app.schemas import (
    ChangePasswordRequest,
    LoginRequest,
    LoginResponse,
    LogoutResponse,
    UserRead,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])

# 登录失败限速：同一来源在窗口期内失败次数超限后暂时拒绝
login_limiter = security.LoginRateLimiter(
    max_attempts=settings.login_max_attempts,
    window_seconds=settings.login_window_seconds,
)


def _client_key(request: Request) -> str:
    """限速用的来源标识。

    线上请求先经过 Nginx，真实客户端 IP 在 X-Forwarded-For 的第一个；
    后端容器不对外暴露，所以这里信任该头。本地直连时退回 socket 地址。
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _user_read(user: User) -> UserRead:
    return UserRead(
        id=user.id,
        email=user.email,
        username=user.username,
        name=user.name,
        avatar_url=user.avatar_url,
        role=auth_service.role_for_user(user),
        is_admin=user.is_admin,
    )


@router.post("/login", response_model=UserRead)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    """账号 + 密码登录。成功后把 JWT 写进 HttpOnly Cookie。"""
    username = payload.username.strip()
    key = _client_key(request)

    if login_limiter.is_blocked(key):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"登录尝试过于频繁，请 {login_limiter.seconds_until_free(key)} 秒后再试",
        )

    # username 大小写不敏感匹配（沿用原本 GitHub 用户名的写法，
    # 库里存的是注册时的原始大小写，这里做 lower 比较）
    user = (
        db.query(User)
        .filter(func.lower(User.username) == username.lower())
        .first()
    )

    # 账号不存在 / 尚未设置本地密码 / 密码错误 → 一律同一句提示，
    # 不告诉对方是哪一种，避免被用来枚举本站有哪些账号。
    if user is None or not user.password_hash:
        security.waste_time_like_a_verify()  # 抹平与真实校验的时间差
        login_limiter.record_failure(key)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="账号或密码错误"
        )

    if not security.verify_password(payload.password, user.password_hash):
        login_limiter.record_failure(key)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="账号或密码错误"
        )

    # 哈希参数落后于当前配置时顺手升级（用户无感）
    if security.needs_rehash(user.password_hash):
        user.password_hash = security.hash_password(payload.password)
        db.commit()

    login_limiter.reset(key)
    auth_service.set_session_cookie(response, auth_service.create_access_token(user))
    return _user_read(user)


@router.get("/me", response_model=UserRead)
def me(user: User = Depends(auth_service.get_current_user)):
    """返回当前登录用户信息（含 is_admin，前端用来判断是否显示管理入口）。"""
    return _user_read(user)


@router.post("/logout", response_model=LogoutResponse)
def logout(request: Request, response: Response):
    """登出：把当前凭证的 jti 加入吊销名单，并清掉 Cookie。

    未登录时也返回成功（幂等）。
    """
    auth_service.revoke_session(request)
    auth_service.clear_session_cookie(response)
    return LogoutResponse(ok=True)


@router.post("/change-password", response_model=LogoutResponse)
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    response: Response,
    user: User = Depends(auth_service.get_current_user),
    db: Session = Depends(get_db),
):
    """修改密码。必须校验当前密码，改完旧密码立即失效。"""
    if not user.password_hash or not security.verify_password(
        payload.current_password, user.password_hash
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="当前密码不正确"
        )
    if payload.new_password != payload.confirm_new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="两次输入的新密码不一致"
        )
    if payload.new_password == payload.current_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="新密码不能与当前密码相同"
        )

    user.password_hash = security.hash_password(payload.new_password)
    db.commit()

    # 换密码等于换会话：旧 Cookie 里的凭证立即吊销，重新发一个新的，
    # 这样别处已经登录的旧会话也会失效。
    auth_service.revoke_session(request)
    auth_service.set_session_cookie(response, auth_service.create_access_token(user))
    return LogoutResponse(ok=True)


# ---------------- GitHub OAuth（迁移期保留） ----------------


@router.get("/github/start", response_model=LoginResponse)
def github_start():
    """返回 GitHub 授权地址，前端跳转过去开始 OAuth 流程。

    没配置 GitHub OAuth 时返回空字符串，前端的备用入口会自动隐藏，
    不会给用户一个点进去只会报错的坏链接。
    """
    if not settings.github_client_id:
        return LoginResponse(authorize_url="")
    return LoginResponse(authorize_url=auth_service.get_github_authorize_url())


@router.get("/github/callback")
async def github_callback(
    code: str, response: Response, db: Session = Depends(get_db)
):
    """GitHub 授权后回跳到这里：换 token、取用户、写 Cookie，再跳回前端。

    迁移期保障用。不再把 token 拼在跳转地址里，改为和本地登录一样写
    HttpOnly Cookie，前端不会经手登录凭证。
    """
    try:
        access_token = await auth_service.exchange_code_for_token(code)
        github_user = await auth_service.get_github_user(access_token)
    except Exception:
        raise HTTPException(status_code=400, detail="GitHub 登录失败，请重试")

    user = (
        db.query(User).filter(User.github_id == github_user["github_id"]).first()
    )
    if user is None:
        user = User(
            github_id=github_user["github_id"],
            username=github_user["username"],
            name=github_user["name"],
            avatar_url=github_user["avatar_url"],
        )
        db.add(user)
    else:
        # 每次登录更新一下资料，避免头像/昵称过期
        user.username = github_user["username"]
        user.name = github_user["name"]
        user.avatar_url = github_user["avatar_url"]
    db.commit()
    db.refresh(user)

    redirect = RedirectResponse(url=f"{settings.frontend_url}/#/login")
    auth_service.set_session_cookie(redirect, auth_service.create_access_token(user))
    return redirect
