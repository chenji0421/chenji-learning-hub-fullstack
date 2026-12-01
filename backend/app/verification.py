"""验证码挑战：发放、校验、一次性消费，以及发送频率 / 每日预算保护。

设计要点
--------
* 手机号统一归一成 ``+86XXXXXXXXXXX``，邮箱统一小写 —— 存储和比较都用同一种形式。
* 邮箱验证码由本站生成（6 位数字，密码学安全随机），数据库只存
  HMAC(key, token:target:code)，不存明文；HMAC 绑定挑战 token 与接收地址。
* 短信验证码由阿里云号码认证服务「短信认证」生成和核验（它负责验证码内容），
  这里只管理挑战的生命周期：有效期、尝试次数、一次性消费。
* 每条挑战绑定「用户 + 用途 + 渠道 + 接收地址」；重新发送会先作废同用户
  同用途同渠道的旧挑战，旧验证码随即失效。
* 限速与每日预算都是内存版（与登录限速同样的取舍）：单进程部署够用，
  多进程前需要换成 Redis 等共享存储。
"""
import hashlib
import hmac
import re
import secrets
import threading
import time
from datetime import date, timedelta

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.config import settings
from app.models import VerificationChallenge, utcnow
from app.security import LoginRateLimiter

# 用途：绑定 / 换绑确认 / 找回密码，彼此不能混用
PURPOSE_BIND_PHONE = "bind_phone"
PURPOSE_BIND_EMAIL = "bind_email"
PURPOSE_REBIND_CONFIRM = "rebind_confirm"
PURPOSE_RESET_PHONE = "reset_phone"
PURPOSE_RESET_EMAIL = "reset_email"

CHANNEL_SMS = "sms"
CHANNEL_EMAIL = "email"

# 只接受中国大陆手机号（11 位，1 开头且第二位 3-9）
_PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
# 标准邮箱格式校验（兼容 QQ 邮箱；不要求一定是 QQ 邮箱）
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


# ---------------- 归一化 / 脱敏 ----------------

def normalize_phone(raw: str | None) -> str | None:
    """把用户输入的手机号归一成 +86XXXXXXXXXXX；不合法返回 None。"""
    if not raw:
        return None
    digits = "".join(ch for ch in str(raw).strip() if ch.isdigit())
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    if not _PHONE_RE.match(digits):
        return None
    return "+86" + digits


def normalize_email(raw: str | None) -> str | None:
    """把邮箱归一成小写；不合法返回 None。"""
    if not raw:
        return None
    value = str(raw).strip().lower()
    if len(value) > 200 or not _EMAIL_RE.match(value):
        return None
    return value


def mask_phone(phone: str | None) -> str:
    """138****1234 形式的脱敏手机号。"""
    if not phone:
        return ""
    digits = phone.replace("+86", "")
    if len(digits) < 7:
        return "****"
    return f"{digits[:3]}****{digits[-4:]}"


def mask_email(email: str | None) -> str:
    """12****89@qq.com 形式的脱敏邮箱。"""
    if not email or "@" not in email:
        return ""
    local, domain = email.split("@", 1)
    if len(local) >= 4:
        return f"{local[:2]}****{local[-2:]}@{domain}"
    return f"****@{domain}"


# ---------------- 邮箱验证码 HMAC ----------------

def generate_email_code() -> str:
    """6 位数字验证码（secrets 密码学安全随机，不使用 random）。"""
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_email_code(token: str, target: str, code: str) -> str:
    """HMAC-SHA256(独立密钥, token:target:code)，数据库只存这个值。"""
    message = f"{token}:{target}:{code}".encode("utf-8")
    return hmac.new(settings.verify_code_key, message, hashlib.sha256).hexdigest()


def email_code_matches(token: str, target: str, code: str, expected: str | None) -> bool:
    if not expected or not code:
        return False
    try:
        return hmac.compare_digest(hash_email_code(token, target, code), expected)
    except (TypeError, UnicodeEncodeError):
        return False


# ---------------- 挑战生命周期 ----------------

def create_challenge(
    db: Session,
    *,
    user_id: int,
    purpose: str,
    channel: str,
    target: str,
    code_hash: str | None = None,
) -> VerificationChallenge:
    """作废旧挑战并创建一条新挑战（不提交，由调用方在发送成功后统一提交）。"""
    now = utcnow()
    db.execute(
        update(VerificationChallenge)
        .where(
            VerificationChallenge.user_id == user_id,
            VerificationChallenge.purpose == purpose,
            VerificationChallenge.channel == channel,
            VerificationChallenge.consumed_at.is_(None),
        )
        .values(consumed_at=now)
        .execution_options(synchronize_session=False)
    )
    challenge = VerificationChallenge(
        token=secrets.token_urlsafe(24),
        user_id=user_id,
        purpose=purpose,
        channel=channel,
        target=target,
        code_hash=code_hash,
        attempts=0,
        expires_at=now + timedelta(seconds=settings.verify_code_ttl_seconds),
    )
    db.add(challenge)
    db.flush()
    return challenge


def find_challenge(
    db: Session,
    *,
    token: str,
    purpose: str,
    channel: str,
    target: str | None = None,
) -> VerificationChallenge | None:
    """按 token（可选再按接收地址）查找挑战；不检查是否过期 / 已消费。"""
    query = db.query(VerificationChallenge).filter(
        VerificationChallenge.token == token,
        VerificationChallenge.purpose == purpose,
        VerificationChallenge.channel == channel,
    )
    if target is not None:
        query = query.filter(VerificationChallenge.target == target)
    return query.first()


def is_usable(challenge: VerificationChallenge | None) -> bool:
    """挑战仍在有效期内、未被消费、尝试次数未用完。"""
    if challenge is None or challenge.consumed_at is not None:
        return False
    if challenge.expires_at is None or challenge.expires_at <= utcnow():
        return False
    return int(challenge.attempts or 0) < settings.verify_max_attempts


def record_failed_attempt(db: Session, challenge: VerificationChallenge) -> None:
    """验证失败时累加尝试次数（原子自增），次数用完挑战即作废。"""
    db.execute(
        update(VerificationChallenge)
        .where(VerificationChallenge.id == challenge.id)
        .values(attempts=VerificationChallenge.attempts + 1)
        .execution_options(synchronize_session=False)
    )
    db.commit()


def invalidate_user_challenges(db: Session, user_id: int) -> None:
    """作废该用户所有尚未消费的验证码挑战（不提交，由调用方统一 commit）。

    改密 / 重置密码 / CLI 重置后调用：即使有人此前已经发起了绑定或找回挑战，
    旧验证码也会立即失效，不能在新密码生效后继续被拿去用。
    """
    db.execute(
        update(VerificationChallenge)
        .where(
            VerificationChallenge.user_id == user_id,
            VerificationChallenge.consumed_at.is_(None),
        )
        .values(consumed_at=utcnow())
        .execution_options(synchronize_session=False)
    )


def consume_challenge(db: Session, challenge_id: int) -> bool:
    """原子消费：只有仍未被消费、未过期、尝试次数未用完的那一次能成功。

    返回 True 表示本次消费成功（调用方还需把业务写操作放在同一个事务里提交）。
    """
    result = db.execute(
        update(VerificationChallenge)
        .where(
            VerificationChallenge.id == challenge_id,
            VerificationChallenge.consumed_at.is_(None),
            VerificationChallenge.expires_at > utcnow(),
            VerificationChallenge.attempts < settings.verify_max_attempts,
        )
        .values(consumed_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


# ---------------- 限速 / 冷却 / 每日预算 ----------------

# 发送：按来源 IP、账号、接收地址分别计数（把「发送一次」当作一次占用）
send_ip_limiter = LoginRateLimiter(
    settings.verify_send_max_attempts, settings.verify_send_window_seconds
)
send_user_limiter = LoginRateLimiter(
    settings.verify_send_max_attempts, settings.verify_send_window_seconds
)
send_target_limiter = LoginRateLimiter(
    settings.verify_send_max_attempts, settings.verify_send_window_seconds
)
# 验证：按来源 IP、账号分别计数（叠加在「单挑战最多 5 次」之上）
check_ip_limiter = LoginRateLimiter(
    settings.verify_check_max_attempts, settings.verify_send_window_seconds
)
check_user_limiter = LoginRateLimiter(
    settings.verify_check_max_attempts, settings.verify_send_window_seconds
)

# 同一接收地址 60 秒内只能发一次（内存版）
_resend_last: dict[str, float] = {}


def resend_wait_seconds(target: str) -> int:
    last = _resend_last.get(target)
    if last is None:
        return 0
    remaining = settings.verify_send_interval_seconds - (time.monotonic() - last)
    return max(0, int(remaining) + 1) if remaining > 0 else 0


def mark_sent(target: str) -> None:
    _resend_last[target] = time.monotonic()


class DailySendBudget:
    """每日发送上限与全局费用保护（内存版，按 UTC 日期重置）。

    total_limit 防止有人刷接口导致短信费用失控；target_limit 限制单个
    接收地址一天内能被发多少次。

    并发保护：``reserve`` 在锁内同时「检查 + 计数」，多个并发请求不可能一起
    通过预算检查（单进程部署下 FastAPI 会在线程池里并发执行同步接口）。
    """

    def __init__(self, total_limit: int, target_limit: int) -> None:
        self.total_limit = total_limit
        self.target_limit = target_limit
        self._day: date | None = None
        self._total = 0
        self._per_target: dict[str, int] = {}
        self._lock = threading.Lock()

    def _roll(self) -> None:
        today = utcnow().date()
        if self._day != today:
            self._day = today
            self._total = 0
            self._per_target = {}

    def allow(self, target: str) -> bool:
        """只读预检查（不占用额度），用于尽早拒绝明显超预算的请求。"""
        with self._lock:
            self._roll()
            return (
                self._total < self.total_limit
                and self._per_target.get(target, 0) < self.target_limit
            )

    def reserve(self, target: str) -> bool:
        """原子地「检查并占用一次发送额度」；额度不足返回 False。"""
        with self._lock:
            self._roll()
            if (
                self._total >= self.total_limit
                or self._per_target.get(target, 0) >= self.target_limit
            ):
                return False
            self._total += 1
            self._per_target[target] = self._per_target.get(target, 0) + 1
            return True

    def record(self, target: str) -> None:
        with self._lock:
            self._roll()
            self._total += 1
            self._per_target[target] = self._per_target.get(target, 0) + 1


send_budget = DailySendBudget(
    settings.verify_daily_send_limit, settings.verify_daily_target_limit
)
