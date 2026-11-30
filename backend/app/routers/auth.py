"""认证接口。

本地登录（主要方式）：
    POST /api/auth/login           账号 + 密码登录，发 HttpOnly Cookie
    GET  /api/auth/me              当前登录用户
    POST /api/auth/logout          登出，吊销凭证并清 Cookie
    POST /api/auth/change-password 修改密码，需要当前密码
    POST /api/auth/set-password    首次设置本地密码（仅 password_hash 为 NULL 的账号）

GitHub OAuth（迁移期保留，之后整体删除）：
    GET  /api/auth/github/start
    GET  /api/auth/github/callback
"""
import time
from urllib.parse import urlparse

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy import func, update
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
    SetPasswordRequest,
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


# 首次设置本地密码允许的最大会话年龄：只接受近期登录拿到的会话。
# 设置密码相当于发放一份长期登录凭证，陈旧会话不应有这种能力。
SET_PASSWORD_MAX_SESSION_AGE_SECONDS = 60 * 60


def _origin_of(value: str) -> str:
    """把 URL / Origin / Referer 归一成 scheme://host[:port]，方便比较。"""
    if not value:
        return ""
    parsed = urlparse(value)
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}".lower()


def _allowed_origins() -> set[str]:
    """允许的站点来源：前端地址 + CORS 白名单（本地开发两种写法）。"""
    allowed = {_origin_of(origin) for origin in settings.cors_origins}
    allowed.add(_origin_of(settings.frontend_url))
    allowed.discard("")
    return allowed


def _ensure_same_origin(request: Request) -> None:
    """Cookie 认证下写操作的 CSRF 防护：严格校验请求确实来自本站页面。

    只放行能「明确证明来自本站」的请求，规则从紧：

      1. 带了 Origin 头 → 就以 Origin 为准，必须精确等于允许来源；
         不合法立即拒绝，**绝不回退去看 Referer**（否则可用合法 Referer 绕过）。
      2. Origin 为字面量 "null"（沙箱 iframe / 跨源重定向常发这个）→ 拒绝。
      3. Origin 缺失 → 才退而看 Referer，其 origin 必须精确等于允许来源。
      4. Origin 与 Referer 都缺失 → 拒绝（无法证明来源，宁可不放行）。

    Open 比较统一按 scheme://host[:port] 精确匹配（见 _origin_of）：
    区分 http/https、区分端口、对比完整主机名，不做 startswith / 子串匹配，
    所以 a.example.com 不会被 evil-a.example.com 之类的相似域名骗过。
    """
    raw_origin = request.headers.get("origin")
    if raw_origin is not None:
        # 只要带了 Origin 就以它为准；即便带了合法 Referer 也不能抵消坏 Origin。
        if raw_origin.strip().lower() == "null" or (
            _origin_of(raw_origin) not in _allowed_origins()
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="跨站请求已被拒绝"
            )
        return

    raw_referer = request.headers.get("referer", "")
    if raw_referer and _origin_of(raw_referer) in _allowed_origins():
        return

    # 两个头都没有（或 Referer 不合法）：无法证明来源，一律拒绝。
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN, detail="跨站请求已被拒绝"
    )


def _require_fresh_session(request: Request) -> None:
    """首次设置密码要求会话足够新（默认 60 分钟内登录），拒绝陈旧会话提权。"""
    token = request.cookies.get(settings.cookie_name)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录")
    try:
        payload = jwt.decode(
            token, settings.auth_secret, algorithms=[settings.auth_algorithm]
        )
    except jwt.PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="登录已过期，请重新登录"
        )
    issued_at = payload.get("iat")
    if not isinstance(issued_at, (int, float)):
        # 无法确认登录时间的旧 token 一律按不安全处理
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="登录状态无法确认，请重新登录后再设置本地密码",
        )
    if time.time() - float(issued_at) > SET_PASSWORD_MAX_SESSION_AGE_SECONDS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="登录已超过 60 分钟，出于安全考虑请重新登录后再设置本地密码",
        )


def _user_read(user: User) -> UserRead:
    return UserRead(
        id=user.id,
        email=user.email,
        username=user.username,
        name=user.name,
        avatar_url=user.avatar_url,
        role=auth_service.role_for_user(user),
        is_admin=user.is_admin,
        # 只把「有没有本地密码」这个布尔值给前端，password_hash 不出服务端
        has_password=bool(user.password_hash),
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
    _ensure_same_origin(request)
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


@router.post("/set-password", response_model=LogoutResponse)
def set_password(
    payload: SetPasswordRequest,
    request: Request,
    response: Response,
    user: User = Depends(auth_service.get_current_user),
    db: Session = Depends(get_db),
):
    """首次设置本地密码：给还没有本地密码的账号补一份。

    典型场景是老的 GitHub OAuth 账号——它已经能靠 GitHub 登录进来，但
    password_hash 一直是 NULL，没法用本站账号 + 密码登录。走一次这个接口
    补上密码，之后就能彻底不依赖 GitHub。

    安全边界（全部由服务端强制，不信任前端）：
      * 必须是当前 session 已认证的用户（Depends(get_current_user)）
      * 该 User 的 password_hash 必须仍为 NULL，否则一律拒绝——
        已有密码的账号不能从这里跳过当前密码校验
      * 目标用户永远是当前 session 对应的那个，请求体里没有 user_id，
        因此既不能指定别人、也不能顺手改 username / is_admin
      * 只写 password_hash 一个字段，不新建 User
    """
    _ensure_same_origin(request)
    _require_fresh_session(request)

    if user.password_hash:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该账号已设置本地密码，请使用「修改密码」并输入当前密码",
        )
    if payload.new_password != payload.confirm_new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="两次输入的新密码不一致"
        )

    # get_current_user 的 SELECT 会留下一个只读事务；先结束它，避免两个并发
    # 请求各自「读锁升级写锁」时在 SQLite 上互锁。条件更新本身仍是原子的。
    user_id = user.id
    db.commit()

    # 条件更新（原子的 password_hash IS NULL 判断）：两个请求并发时，
    # 只有一个能写进去，后到的 rowcount=0 被拒绝，不会互相覆盖密码。
    result = db.execute(
        update(User)
        .where(User.id == user_id, User.password_hash.is_(None))
        .values(password_hash=security.hash_password(payload.new_password))
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该账号已设置本地密码，请使用「修改密码」并输入当前密码",
        )
    db.commit()

    # 设置密码同样算换会话：吊销旧凭证、重发一个新的，
    # 顺带把 Cookie 里的身份信息刷新到最新状态。
    auth_service.revoke_session(request)
    auth_service.set_session_cookie(response, auth_service.create_access_token(user))
    return LogoutResponse(ok=True)


# ---------------- GitHub OAuth（迁移期保留） ----------------


@router.get("/github/status")
def github_status():
    """给前端探测用：只回答「GitHub 备用入口是否可用」，不生成 state。

    页面加载 / React 重渲染只调这个接口；真正开始 OAuth 要等用户点击，
    这样就不会因为反复渲染而不断生成并覆盖正在进行的 state。
    """
    enabled = bool(settings.github_client_id and settings.github_client_secret)
    return {"enabled": enabled}


@router.get("/github/start", response_model=LoginResponse)
def github_start(response: Response):
    """用户主动发起 GitHub 登录：生成一次性 state + PKCE，返回授权地址。

    state 同时写进短期 HttpOnly Cookie 以绑定当前浏览器。没配置 GitHub OAuth
    时返回空字符串，前端备用入口不会展示坏链接。
    """
    if not (settings.github_client_id and settings.github_client_secret):
        return LoginResponse(authorize_url="")
    state, code_verifier = auth_service.begin_github_oauth()
    auth_service.set_oauth_state_cookie(response, state)
    return LoginResponse(
        authorize_url=auth_service.get_github_authorize_url(state, code_verifier)
    )


@router.get("/github/callback")
async def github_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    db: Session = Depends(get_db),
):
    """GitHub 授权后回跳：**先校验 state**，再换 token / 建用户 / 签 Cookie。

    state 校验必须在交换 token、创建/更新用户、签发登录 Cookie 之前完成：
      * state 缺失 / 与浏览器 Cookie 不一致 / 服务端不存在 / 已过期 / 已用过 → 拒绝
      * 校验通过后 state 立即作废（服务端一次性消费），无法重放

    迁移期保障用。不再把 token 拼在跳转地址里，改为和本地登录一样写
    HttpOnly Cookie，前端不会经手登录凭证。
    """
    cookie_state = request.cookies.get(auth_service.OAUTH_STATE_COOKIE, "")

    if error:
        # 用户在 GitHub 上取消授权 / GitHub 返回错误：清掉 state，平静地回登录页
        auth_service.discard_github_state(state, cookie_state)
        redirect = RedirectResponse(url=f"{settings.frontend_url}/#/login")
        auth_service.clear_oauth_state_cookie(redirect)
        return redirect

    code_verifier = auth_service.consume_github_state(state, cookie_state)
    if code_verifier is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="登录状态校验失败，请重新登录",
        )
    if not code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="GitHub 未返回授权码，请重试"
        )

    try:
        access_token = await auth_service.exchange_code_for_token(code, code_verifier)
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
    auth_service.clear_oauth_state_cookie(redirect)
    return redirect
