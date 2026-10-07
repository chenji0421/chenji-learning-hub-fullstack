"""本地账号的密码哈希与登录限速。

密码哈希用 Argon2id（argon2-cffi 的默认算法），数据库里只存哈希值，
任何地方都不保存、不打印、不记录明文密码。
"""
import time

from argon2 import PasswordHasher
from argon2.exceptions import (
    InvalidHashError,
    VerificationError,
    VerifyMismatchError,
)

# Argon2id 参数用库的默认值（当前为 time_cost=3, memory_cost=64MiB, parallelism=4）
_hasher = PasswordHasher()

# 账号不存在时用来消耗与真实校验相当的时间，避免通过响应快慢猜出哪些账号已注册
_DUMMY_HASH = _hasher.hash("dummy-password-only-used-to-equalize-timing")


def hash_password(password: str) -> str:
    """把明文密码转成 Argon2id 哈希。"""
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str | None) -> bool:
    """校验密码是否与哈希匹配。哈希为空或不合法时一律返回 False。"""
    if not password_hash:
        return False
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def waste_time_like_a_verify() -> None:
    """在「账号不存在」分支里跑一次等价耗时的校验，抹平时间差。"""
    verify_password("dummy-password-only-used-to-equalize-timing", _DUMMY_HASH)


def needs_rehash(password_hash: str) -> bool:
    """哈希参数是否已落后于当前配置（登录成功时顺手升级）。"""
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return False


class LoginRateLimiter:
    """登录失败限速：同一来源在时间窗口内失败次数超限后，暂时拒绝登录。

    内存实现，和 auth.py 里的 JWT 吊销名单一样，进程重启即清空。
    单进程部署够用；将来多进程部署要换成 Redis 之类的共享存储。
    """

    def __init__(self, max_attempts: int, window_seconds: int) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._failures: dict[str, list[float]] = {}

    def _prune(self, key: str, now: float) -> list[float]:
        """丢掉窗口外的旧记录，避免字典无限增长。"""
        recent = [
            ts for ts in self._failures.get(key, []) if now - ts < self.window_seconds
        ]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def is_blocked(self, key: str) -> bool:
        """该来源当前是否已被限速。"""
        return len(self._prune(key, time.monotonic())) >= self.max_attempts

    def seconds_until_free(self, key: str) -> int:
        """距离最早一次失败滑出窗口还有多少秒（用于提示用户稍后再试）。"""
        recent = self._prune(key, time.monotonic())
        if not recent:
            return 0
        return max(1, int(self.window_seconds - (time.monotonic() - min(recent))) + 1)

    def record_failure(self, key: str) -> None:
        """记一次失败。"""
        now = time.monotonic()
        self._failures.setdefault(key, []).append(now)
        self._prune(key, now)

    def reset(self, key: str) -> None:
        """登录成功后清空该来源的失败记录。"""
        self._failures.pop(key, None)
