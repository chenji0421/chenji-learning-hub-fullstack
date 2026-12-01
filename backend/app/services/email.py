"""QQ 邮箱 SMTP 邮件服务（标准库 smtplib + email，不引入额外依赖）。

只用环境变量配置，代码里不写死任何邮箱账号或授权码。
``SMTP_PASSWORD`` 是邮箱的 SMTP 授权码（在 QQ 邮箱设置里单独生成），
不是 QQ 登录密码。未启用时明确抛错，调用方据此返回「暂不可用」，
绝不假装发送成功。日志与异常里都不包含验证码。
"""
import smtplib
from email.message import EmailMessage
from email.utils import formataddr

from app.config import settings


class EmailSendError(Exception):
    """邮件发送失败（未配置 / 连接失败 / 认证失败）。"""


def is_enabled() -> bool:
    """邮件服务是否已正确配置。测试会替换本函数，生产只看真实配置。"""
    return bool(settings.smtp_enabled and settings.smtp_user and settings.smtp_password)


def _build_message(to_addr: str, code: str) -> EmailMessage:
    minutes = max(1, settings.verify_code_ttl_seconds // 60)
    msg = EmailMessage()
    msg["Subject"] = "沉积 Learning Hub · 验证码"
    msg["From"] = formataddr((settings.smtp_from_name, settings.smtp_user))
    msg["To"] = to_addr
    msg.set_content(
        "你好：\n\n"
        f"你的验证码是：{code}\n"
        f"{minutes} 分钟内有效，只能使用一次。\n\n"
        "如果这不是你本人的操作，请忽略本邮件，不要把这个验证码告诉任何人。\n\n"
        "—— 沉积 Learning Hub（自动发送，请勿直接回复）\n"
    )
    return msg


def send_code_email(to_addr: str, code: str) -> None:
    """把验证码发到指定邮箱。任何失败都转成 EmailSendError（不泄露内部细节）。"""
    if not is_enabled():
        raise EmailSendError("邮件服务未配置")
    message = _build_message(to_addr, code)
    try:
        if settings.smtp_ssl:
            with smtplib.SMTP_SSL(
                settings.smtp_host, settings.smtp_port, timeout=15
            ) as server:
                server.login(settings.smtp_user, settings.smtp_password)
                server.send_message(message)
        else:
            with smtplib.SMTP(
                settings.smtp_host, settings.smtp_port, timeout=15
            ) as server:
                server.ehlo()
                server.starttls()
                server.login(settings.smtp_user, settings.smtp_password)
                server.send_message(message)
    except Exception as exc:
        raise EmailSendError("邮件发送失败") from exc
