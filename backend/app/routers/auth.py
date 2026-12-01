"""认证接口。

本地登录（主要方式）：
    POST /api/auth/login           账号 + 密码登录，发 HttpOnly Cookie
    GET  /api/auth/me              当前登录用户
    POST /api/auth/logout          登出，吊销凭证并清 Cookie
    POST /api/auth/change-password 修改密码，需要当前密码
    POST /api/auth/set-password    首次设置本地密码（仅 password_hash 为 NULL 的账号）

账号安全 · 手机 / QQ 邮箱绑定（需登录 + 当前密码）：
    GET  /api/auth/security/availability        短信 / 邮件服务是否可用
    POST /api/auth/security/phone/send          发送绑定 / 换绑手机验证码
    POST /api/auth/security/phone/confirm       校验验证码，完成绑定 / 换绑
    POST /api/auth/security/email/send          发送绑定 / 换绑邮箱验证码
    POST /api/auth/security/email/confirm       校验验证码，完成绑定 / 换绑

忘记密码（未登录）：
    POST /api/auth/password-recovery/send       给「已绑定」的手机 / 邮箱发验证码
    POST /api/auth/password-recovery/confirm    验证码 + 新密码，重置并吊销旧会话

GitHub OAuth（迁移期保留，之后整体删除）：
    GET  /api/auth/github/start
    GET  /api/auth/github/callback
"""
import secrets
import time
from urllib.parse import urlparse

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auth as auth_service
from app import security, verification
from app.config import settings
from app.database import get_db
from app.models import User, utcnow
from app.schemas import (
    BindSendResponse,
    ChangePasswordRequest,
    EmailBindConfirmRequest,
    EmailBindSendRequest,
    LoginRequest,
    LoginResponse,
    LogoutResponse,
    PhoneBindConfirmRequest,
    PhoneBindSendRequest,
    RecoveryConfirmRequest,
    RecoverySendRequest,
    RecoverySendResponse,
    SecurityAvailability,
    SetPasswordRequest,
    UserRead,
)
from app.services import email as email_service
from app.services import sms as sms_service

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
        # 联系方式只给脱敏形式与是否已绑定，完整号码不出服务端
        phone_masked=verification.mask_phone(user.phone_number),
        phone_bound=bool(user.phone_verified_at and user.phone_number),
        recovery_email_masked=verification.mask_email(
            user.recovery_email if user.email_verified_at else None
        ),
        email_bound=bool(user.email_verified_at and user.recovery_email),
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
    # 会话代次 +1：所有旧 token（包括别处已登录的浏览器）立即失效。
    # 这个值在数据库里，进程重启后依然有效。
    user.session_epoch = int(user.session_epoch or 0) + 1
    # 改密后此前发出的绑定 / 找回验证码挑战一并作废，不能继续被使用
    verification.invalidate_user_challenges(db, user.id)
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
        .values(
            password_hash=security.hash_password(payload.new_password),
            session_epoch=User.session_epoch + 1,
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该账号已设置本地密码，请使用「修改密码」并输入当前密码",
        )
    # 设置密码同样让此前发出的验证码挑战失效
    verification.invalidate_user_challenges(db, user_id)
    db.commit()
    db.refresh(user)  # 拿到新的 session_epoch，新 token 才会被认可

    # 设置密码同样算换会话：吊销旧凭证、重发一个新的，
    # 顺带把 Cookie 里的身份信息刷新到最新状态。
    auth_service.revoke_session(request)
    auth_service.set_session_cookie(response, auth_service.create_access_token(user))
    return LogoutResponse(ok=True)


# ---------------- 账号安全 · 手机 / QQ 邮箱绑定 ----------------

SMS = verification.CHANNEL_SMS
EMAIL = verification.CHANNEL_EMAIL


def _verified_contact(user: User | None, channel: str) -> str | None:
    """该用户在这个渠道上「已验证」的联系方式；没有返回 None。

    只认 phone_verified_at / email_verified_at 都非空的绑定，绝不把
    GitHub 资料里的 email 当成已验证的恢复邮箱。
    """
    if user is None:
        return None
    if channel == SMS and user.phone_verified_at and user.phone_number:
        return user.phone_number
    if channel == EMAIL and user.email_verified_at and user.recovery_email:
        return user.recovery_email
    return None


def _existing_contact_proof(
    user: User, new_channel: str, new_target: str
) -> tuple[str, str] | None:
    """换绑时还需要的「已有可信验证方式」：返回 (渠道, 旧联系方式)。

    账号已有另一个已验证联系方式时，必须先向它发一次验证码确认，
    防止有人只盗用了登录会话就悄悄换掉找回密码的渠道（首次绑定无需）。

    优先选**另一渠道**的已验证联系方式：这样即使旧同渠道号码已不可用，
    也还能通过邮箱（或手机）完成换绑；没有另一渠道时才回退到同渠道旧号码。
    """
    candidates: list[tuple[str, str]] = []
    if user.phone_verified_at and user.phone_number and user.phone_number != new_target:
        candidates.append((SMS, user.phone_number))
    if (
        user.email_verified_at
        and user.recovery_email
        and user.recovery_email != new_target
    ):
        candidates.append((EMAIL, user.recovery_email))
    for candidate in candidates:
        if candidate[0] != new_channel:
            return candidate
    return candidates[0] if candidates else None


def _require_current_password(user: User, password: str) -> None:
    if not user.password_hash:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="请先设置本地登录密码，再进行联系方式绑定",
        )
    if not security.verify_password(password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="当前密码不正确"
        )


def _ensure_channel_available(channel: str) -> None:
    """未配置对应发送服务时明确返回不可用，绝不假装发送成功。"""
    if channel == SMS and not sms_service.is_enabled():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="短信服务暂未开通，手机号验证暂不可用",
        )
    if channel == EMAIL and not email_service.is_enabled():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="邮件服务暂未配置，邮箱验证暂不可用",
        )


def _prepare_challenge(
    db: Session, user_id: int, purpose: str, channel: str, target: str
):
    """创建挑战；邮箱渠道顺便生成 6 位验证码，只把 HMAC 写进挑战。"""
    challenge = verification.create_challenge(
        db, user_id=user_id, purpose=purpose, channel=channel, target=target
    )
    code: str | None = None
    if channel == EMAIL:
        code = verification.generate_email_code()
        challenge.code_hash = verification.hash_email_code(
            challenge.token, target, code
        )
    return challenge, code


def _deliver(
    channel: str, target: str, code: str | None, out_id: str | None = None
) -> None:
    if channel == SMS:
        # out_id 让阿里云的「发送」与「核验」对应到同一个挑战
        sms_service.send_verify_code(target, out_id)
    else:
        email_service.send_code_email(target, code or "")


def _ensure_bind_send_allowed(
    request: Request, user: User, target: str
) -> list[tuple[security.LoginRateLimiter, str]]:
    """绑定类发送的限速：来源 IP、账号、接收地址分别计数，外加 60 秒冷却与每日上限。"""
    checks = [
        (verification.send_ip_limiter, f"ip:{_client_key(request)}"),
        (verification.send_user_limiter, f"user:{user.id}"),
        (verification.send_target_limiter, target),
    ]
    for limiter, key in checks:
        if limiter.is_blocked(key):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"验证码发送过于频繁，请 {limiter.seconds_until_free(key)} 秒后再试",
            )
    wait = verification.resend_wait_seconds(target)
    if wait > 0:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"验证码发送过于频繁，请 {wait} 秒后再试",
        )
    if not verification.send_budget.allow(target):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="今日验证码发送次数已达上限，请明天再试",
        )
    return checks


def _record_send(checks: list[tuple[security.LoginRateLimiter, str]], target: str) -> None:
    for limiter, key in checks:
        limiter.record_failure(key)  # 每个发送事件占一次额度
    verification.mark_sent(target)
    # 每日预算已在上方用 send_budget.reserve() 原子占用，这里不重复计数


def _check_attempt_limits(request: Request, user_key: str) -> None:
    keys = [
        (verification.check_ip_limiter, f"ip:{_client_key(request)}"),
        (verification.check_user_limiter, user_key),
    ]
    for limiter, key in keys:
        if limiter.is_blocked(key):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="验证尝试过于频繁，请稍后再试",
            )


def _record_failed_check(request: Request, user_key: str) -> None:
    verification.check_ip_limiter.record_failure(f"ip:{_client_key(request)}")
    verification.check_user_limiter.record_failure(user_key)


def _check_code(db: Session, challenge, code: str) -> bool:
    """核对验证码；错误时累加该挑战的尝试次数（5 次后作废）。"""
    if challenge.channel == EMAIL:
        ok = verification.email_code_matches(
            challenge.token, challenge.target, code, challenge.code_hash
        )
        if ok:
            return True
        verification.record_failed_attempt(db, challenge)
        return False
    try:
        if sms_service.check_verify_code(challenge.target, code, challenge.token):
            return True
    except sms_service.SmsCheckError:
        return False
    verification.record_failed_attempt(db, challenge)
    return False


def _bind_send(
    request: Request,
    user: User,
    db: Session,
    *,
    channel: str,
    purpose: str,
    target: str,
    masked: str,
) -> BindSendResponse:
    """绑定 / 换绑的发送公共逻辑。"""
    _ensure_channel_available(channel)
    proof = _existing_contact_proof(user, channel, target)
    if proof:
        # 换绑需要旧联系方式配合：旧渠道也得能用，否则明确拒绝
        _ensure_channel_available(proof[0])

    checks = _ensure_bind_send_allowed(request, user, target)
    main_challenge, main_code = _prepare_challenge(
        db, user.id, purpose, channel, target
    )
    proof_challenge = None
    proof_code = None
    if proof:
        proof_challenge, proof_code = _prepare_challenge(
            db, user.id, verification.PURPOSE_REBIND_CONFIRM, proof[0], proof[1]
        )
    # 原子占用每日发送额度（并发下也不会一起突破上限）；占用失败就回滚挑战。
    if not verification.send_budget.reserve(target) or (
        proof is not None and not verification.send_budget.reserve(proof[1])
    ):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="今日验证码发送次数已达上限，请明天再试",
        )
    try:
        _deliver(channel, target, main_code, main_challenge.token)
        if proof_challenge is not None:
            _deliver(
                proof_challenge.channel,
                proof_challenge.target,
                proof_code,
                proof_challenge.token,
            )
    except (sms_service.SmsSendError, email_service.EmailSendError):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="验证码发送失败，请稍后再试",
        )
    db.commit()
    _record_send(checks, target)
    return BindSendResponse(
        challenge_token=main_challenge.token,
        masked_target=masked,
        requires_existing_code=proof_challenge is not None,
        existing_challenge_token=(
            proof_challenge.token if proof_challenge is not None else None
        ),
        existing_channel=proof[0] if proof else None,
        existing_masked=(
            verification.mask_phone(proof[1])
            if proof and proof[0] == SMS
            else verification.mask_email(proof[1]) if proof else None
        ),
        expires_in=settings.verify_code_ttl_seconds,
    )


def _bind_confirm(
    request: Request,
    user: User,
    db: Session,
    *,
    channel: str,
    purpose: str,
    target: str,
    code: str,
    token: str,
    existing_code: str | None,
    existing_token: str | None,
    field: str,
) -> UserRead:
    """绑定 / 换绑的确认公共逻辑：校验 → 原子消费 → 写回用户。"""
    _ensure_channel_available(channel)
    user_key = f"user:{user.id}"
    _check_attempt_limits(request, user_key)

    challenge = verification.find_challenge(
        db, token=token, purpose=purpose, channel=channel, target=target
    )
    if not verification.is_usable(challenge):
        _record_failed_check(request, user_key)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="验证码已失效，请重新发送",
        )
    if not _check_code(db, challenge, code):
        _record_failed_check(request, user_key)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="验证码不正确或已失效",
        )

    proof = _existing_contact_proof(user, channel, target)
    proof_challenge = None
    if proof:
        if not existing_code or not existing_token:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="更换绑定前，需要先验证当前已绑定的联系方式",
            )
        proof_challenge = verification.find_challenge(
            db,
            token=existing_token,
            purpose=verification.PURPOSE_REBIND_CONFIRM,
            channel=proof[0],
            target=proof[1],
        )
        if not verification.is_usable(proof_challenge):
            _record_failed_check(request, user_key)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="原联系方式的验证已失效，请重新发送",
            )
        if not _check_code(db, proof_challenge, existing_code):
            _record_failed_check(request, user_key)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="原联系方式的验证码不正确或已失效",
            )

    # 发送后到这里之间，可能已被别的账号抢先绑定：写之前再查一次
    conflict = (
        db.query(User)
        .filter(getattr(User, field) == target, User.id != user.id)
        .first()
    )
    if conflict is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该联系方式已被其他账号绑定",
        )

    challenge_id = challenge.id
    proof_id = proof_challenge.id if proof_challenge is not None else None
    user_id = user.id
    # 释放 get_current_user / 上面的 SELECT 留下的只读事务，
    # 避免 SQLite 下「读锁升级写锁」与并发请求互锁。
    db.commit()

    if not verification.consume_challenge(db, challenge_id):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="验证码已失效，请重新发送",
        )
    if proof_id is not None and not verification.consume_challenge(db, proof_id):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="原联系方式的验证已失效，请重新发送",
        )

    values = {
        field: target,
        "phone_verified_at" if field == "phone_number" else "email_verified_at": utcnow(),
    }
    try:
        updated = db.execute(
            update(User)
            .where(User.id == user_id)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if updated.rowcount != 1:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="绑定失败，请稍后再试"
            )
        db.commit()
    except IntegrityError:
        # 数据库唯一约束兜底：并发争抢同一联系方式时只有一个成功
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该联系方式已被其他账号绑定",
        )

    db.refresh(user)
    security.waste_time_like_a_verify()  # 统一响应耗时，弱化「绑定是否成功」侧信道
    return _user_read(user)


@router.get("/security/availability", response_model=SecurityAvailability)
def security_availability():
    """给前端探测用：短信 / 邮件服务是否已配置（不泄露任何配置内容）。"""
    return SecurityAvailability(
        sms_enabled=sms_service.is_enabled(),
        email_enabled=email_service.is_enabled(),
    )


@router.post("/security/phone/send", response_model=BindSendResponse)
def send_phone_bind_code(
    payload: PhoneBindSendRequest,
    request: Request,
    user: User = Depends(auth_service.get_current_user),
    db: Session = Depends(get_db),
):
    """已登录用户绑定 / 更换手机号：先验证当前密码，再发送短信验证码。

    仅填写手机号不算绑定，必须输入收到的验证码才算完成。
    """
    _ensure_same_origin(request)
    _require_current_password(user, payload.current_password)
    target = verification.normalize_phone(payload.phone)
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="手机号格式不正确，请填写中国大陆 11 位手机号",
        )
    conflict = (
        db.query(User)
        .filter(User.phone_number == target, User.id != user.id)
        .first()
    )
    if conflict is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该手机号已被其他账号绑定",
        )
    return _bind_send(
        request,
        user,
        db,
        channel=SMS,
        purpose=verification.PURPOSE_BIND_PHONE,
        target=target,
        masked=verification.mask_phone(target),
    )


@router.post("/security/phone/confirm", response_model=UserRead)
def confirm_phone_bind(
    payload: PhoneBindConfirmRequest,
    request: Request,
    user: User = Depends(auth_service.get_current_user),
    db: Session = Depends(get_db),
):
    """校验短信验证码并完成手机号绑定 / 换绑。"""
    _ensure_same_origin(request)
    target = verification.normalize_phone(payload.phone)
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="手机号格式不正确"
        )
    return _bind_confirm(
        request,
        user,
        db,
        channel=SMS,
        purpose=verification.PURPOSE_BIND_PHONE,
        target=target,
        code=payload.code,
        token=payload.challenge_token,
        existing_code=payload.existing_code,
        existing_token=payload.existing_challenge_token,
        field="phone_number",
    )


@router.post("/security/email/send", response_model=BindSendResponse)
def send_email_bind_code(
    payload: EmailBindSendRequest,
    request: Request,
    user: User = Depends(auth_service.get_current_user),
    db: Session = Depends(get_db),
):
    """已登录用户绑定 / 更换 QQ 邮箱：先验证当前密码，再发送邮箱验证码。"""
    _ensure_same_origin(request)
    _require_current_password(user, payload.current_password)
    target = verification.normalize_email(payload.email)
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="邮箱地址格式不正确"
        )
    conflict = (
        db.query(User)
        .filter(User.recovery_email == target, User.id != user.id)
        .first()
    )
    if conflict is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该邮箱已被其他账号绑定",
        )
    return _bind_send(
        request,
        user,
        db,
        channel=EMAIL,
        purpose=verification.PURPOSE_BIND_EMAIL,
        target=target,
        masked=verification.mask_email(target),
    )


@router.post("/security/email/confirm", response_model=UserRead)
def confirm_email_bind(
    payload: EmailBindConfirmRequest,
    request: Request,
    user: User = Depends(auth_service.get_current_user),
    db: Session = Depends(get_db),
):
    """校验邮箱验证码并完成邮箱绑定 / 换绑。"""
    _ensure_same_origin(request)
    target = verification.normalize_email(payload.email)
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="邮箱地址格式不正确"
        )
    return _bind_confirm(
        request,
        user,
        db,
        channel=EMAIL,
        purpose=verification.PURPOSE_BIND_EMAIL,
        target=target,
        code=payload.code,
        token=payload.challenge_token,
        existing_code=payload.existing_code,
        existing_token=payload.existing_challenge_token,
        field="recovery_email",
    )


# ---------------- 忘记密码（短信 / 邮箱验证码） ----------------


def _recovery_error() -> HTTPException:
    """账号不存在 / 联系方式不匹配 / 验证码错误 → 统一提示，避免枚举与试探。"""
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST, detail="账号或验证码无效"
    )


def _find_user_by_username(db: Session, username: str) -> User | None:
    return (
        db.query(User)
        .filter(func.lower(User.username) == username.strip().lower())
        .first()
    )


@router.post("/password-recovery/send", response_model=RecoverySendResponse)
def send_password_recovery_code(
    payload: RecoverySendRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """忘记密码第一步：把验证码发到「该账号已验证绑定的」手机 / 邮箱。

    未登录接口。安全边界：
      * 接收地址永远取自数据库里已验证的绑定，绝不采用请求里临时指定的地址
      * 账号不存在时返回与「已发送」完全相同的响应，避免枚举账号
      * 限速按来源 IP + 账号名；同一地址 60 秒冷却、每日上限静默生效
    """
    _ensure_channel_available(payload.channel)
    username = payload.username.strip()
    user_key = f"user:{username.lower()}"
    ip_key = f"ip:{_client_key(request)}"
    for limiter, key in (
        (verification.send_ip_limiter, ip_key),
        (verification.send_user_limiter, user_key),
    ):
        if limiter.is_blocked(key):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"发送过于频繁，请 {limiter.seconds_until_free(key)} 秒后再试",
            )
    verification.send_ip_limiter.record_failure(ip_key)
    verification.send_user_limiter.record_failure(user_key)

    user = _find_user_by_username(db, username)
    target = _verified_contact(user, payload.channel)

    # 账号不存在 / 未绑定 / 处于冷却或超预算：一律返回同样的「已受理」形态，
    # 生成一个不会命中任何挑战的随机 token，校验阶段统一失败。
    if not target:
        return RecoverySendResponse(challenge_token=secrets.token_urlsafe(24))
    if verification.resend_wait_seconds(target) > 0:
        return RecoverySendResponse(challenge_token=secrets.token_urlsafe(24))
    # 原子占用每日发送额度；并发请求不会一起突破上限
    if not verification.send_budget.reserve(target):
        return RecoverySendResponse(challenge_token=secrets.token_urlsafe(24))

    purpose = (
        verification.PURPOSE_RESET_PHONE
        if payload.channel == SMS
        else verification.PURPOSE_RESET_EMAIL
    )
    challenge, code = _prepare_challenge(
        db, user.id, purpose, payload.channel, target
    )
    try:
        _deliver(payload.channel, target, code, challenge.token)
    except (sms_service.SmsSendError, email_service.EmailSendError):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="验证码发送失败，请稍后再试",
        )
    db.commit()
    verification.mark_sent(target)
    return RecoverySendResponse(challenge_token=challenge.token)


@router.post("/password-recovery/confirm", response_model=LogoutResponse)
def confirm_password_recovery(
    payload: RecoveryConfirmRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    """忘记密码第二步：账号 + 已绑定联系方式 + 验证码 + 新密码 → 重置密码。

    安全边界：
      * 只按 username 找已存在的用户；不创建用户、不接受 user_id
      * 联系方式必须等于数据库里「当前已验证绑定」的值（防止被换绑 / 解绑后仍可用旧码）
      * 验证码一次性：原子消费成功后同一个码无法重放，并发只有一个成功
      * 成功后写新的 Argon2id 哈希并把 session_epoch +1：所有旧会话立即失效，
        且该状态存在数据库里，服务重启后仍然失效
      * 不修改 username / is_admin / github_id / User ID，也不碰业务数据
      * 账号不存在与验证码错误返回同一条提示，并有按 IP + 账号的限速
    """
    username = payload.username.strip()
    user_key = f"user:{username.lower()}"
    _check_attempt_limits(request, user_key)

    if payload.new_password != payload.confirm_new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="两次输入的新密码不一致"
        )

    user = _find_user_by_username(db, username)
    target = _verified_contact(user, payload.channel)
    contact = (
        verification.normalize_phone(payload.contact)
        if payload.channel == SMS
        else verification.normalize_email(payload.contact)
    )
    if user is None or not target or not contact or contact != target:
        security.waste_time_like_a_verify()
        _record_failed_check(request, user_key)
        raise _recovery_error()

    purpose = (
        verification.PURPOSE_RESET_PHONE
        if payload.channel == SMS
        else verification.PURPOSE_RESET_EMAIL
    )
    challenge = verification.find_challenge(
        db,
        token=payload.challenge_token,
        purpose=purpose,
        channel=payload.channel,
        target=target,
    )
    if not verification.is_usable(challenge):
        security.waste_time_like_a_verify()
        _record_failed_check(request, user_key)
        raise _recovery_error()
    if not _check_code(db, challenge, payload.code):
        _record_failed_check(request, user_key)
        raise _recovery_error()

    # 先算好新密码哈希（Argon2 较慢），再进写事务
    new_hash = security.hash_password(payload.new_password)
    challenge_id = challenge.id
    user_id = user.id
    # 释放只读事务，避免 SQLite 读锁升级写锁互锁；条件更新本身仍是原子的
    db.commit()

    if not verification.consume_challenge(db, challenge_id):
        db.rollback()
        _record_failed_check(request, user_key)
        raise _recovery_error()

    # 只更新密码哈希和会话代次，其他字段一个都不碰。
    # 条件里再次确认该联系方式此刻仍属于这个用户且未被解绑：
    # 若在读码到写库之间被换绑/解绑，rowcount=0，统一按失败处理。
    condition = update(User).where(User.id == user_id)
    if payload.channel == SMS:
        condition = condition.where(
            User.phone_number == target, User.phone_verified_at.is_not(None)
        )
    else:
        condition = condition.where(
            User.recovery_email == target, User.email_verified_at.is_not(None)
        )
    updated = db.execute(
        condition.values(
            password_hash=new_hash, session_epoch=User.session_epoch + 1
        ).execution_options(synchronize_session=False)
    )
    if updated.rowcount != 1:
        db.rollback()
        raise _recovery_error()
    # 重置成功后，该用户所有尚未消费的验证码挑战一并作废
    verification.invalidate_user_challenges(db, user_id)
    db.commit()

    verification.check_ip_limiter.reset(f"ip:{_client_key(request)}")
    verification.check_user_limiter.reset(user_key)

    # 不给找回流程发登录凭证：用户拿新密码重新登录；顺手清掉浏览器里的旧会话
    auth_service.clear_session_cookie(response)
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
