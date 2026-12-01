"""阿里云号码认证服务「短信认证」封装。

使用官方产品 Dypnsapi（版本 2017-05-25）的两个接口：
  * SendSmsVerifyCode  发送短信验证码（验证码由阿里云生成，TemplateParam 用 ##code##）
  * CheckSmsVerifyCode 核验验证码（必须看 Model.VerifyResult == "PASS"，不能只看 Code=OK）

调用方式是 RPC 风格 + AccessKey 签名，直接用标准库（hmac / hashlib / base64 /
urllib 编码）+ 项目已有的 httpx 发请求，不额外引入 SDK 依赖。

安全约束：
  * 所有凭证只从环境变量读取，代码里不写死任何 AccessKey / 签名 / 模板。
  * 未配置时 is_enabled() 返回 False，调用方据此明确返回「暂不可用」，
    绝不假装发送成功，也不使用固定验证码或万能验证码。
  * 不打印验证码、AccessKey Secret 或请求签名。
"""
import base64
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from app.config import settings

API_VERSION = "2017-05-25"


class SmsSendError(Exception):
    """发送失败（未配置 / 网络错误 / 供应商返回非 OK）。"""


class SmsCheckError(Exception):
    """核验失败（调用出错 / 供应商返回异常）。"""


def is_enabled() -> bool:
    """短信认证是否已正确配置。测试会替换本函数，生产只看真实配置。"""
    return bool(
        settings.sms_enabled
        and settings.aliyun_access_key_id
        and settings.aliyun_access_key_secret
        and settings.aliyun_sms_sign_name
        and settings.aliyun_sms_template_code
    )


def _national_number(phone: str) -> str:
    """阿里云接口要的是国内 11 位号码，把库里统一的 +86 前缀去掉。"""
    value = str(phone or "").strip()
    if value.startswith("+86"):
        return value[3:]
    if value.startswith("86") and len(value) == 13:
        return value[2:]
    return value


def _percent_encode(value) -> str:
    """阿里云 RPC 签名要求的 RFC3986 编码（空格 → %20，* → %2A，~ 不编码）。"""
    return quote(str(value), safe="~")


def _signed_params(action: str, params: dict) -> dict:
    """拼公共参数并按 HMAC-SHA1 生成 Signature。"""
    merged = {
        "Action": action,
        "Version": API_VERSION,
        "Format": "JSON",
        "AccessKeyId": settings.aliyun_access_key_id,
        "SignatureMethod": "HMAC-SHA1",
        "SignatureVersion": "1.0",
        "SignatureNonce": uuid.uuid4().hex,
        "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        **params,
    }
    canonical = "&".join(
        f"{_percent_encode(key)}={_percent_encode(merged[key])}"
        for key in sorted(merged)
    )
    string_to_sign = "POST&%2F&" + _percent_encode(canonical)
    digest = hmac.new(
        (settings.aliyun_access_key_secret + "&").encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha1,
    ).digest()
    merged["Signature"] = base64.b64encode(digest).decode("ascii")
    return merged


def _call(action: str, params: dict) -> dict:
    """发一次 RPC 请求，返回解析后的 JSON。网络 / 解析失败抛对应异常。"""
    body = _signed_params(action, params)
    try:
        resp = httpx.post(settings.aliyun_sms_endpoint, data=body, timeout=10.0)
        return resp.json()
    except Exception as exc:  # 不把异常详情（可能含请求信息）暴露给调用方
        raise SmsSendError("短信服务调用失败") from exc


def send_verify_code(phone: str, out_id: str | None = None) -> None:
    """给手机号发送一条由阿里云生成的 6 位数字验证码。

    TemplateParam 用 ``##code##`` 占位，表示验证码交给阿里云动态生成并在
    CheckSmsVerifyCode 中核验；不能直接传具体验证码，否则阿里云不负责核验。
    使用占位符时 ``CodeType=1``（纯数字）与 ``CodeLength`` 一并显式给出，
    避免依赖服务端默认值。``out_id`` 用于把「发送」与「核验」绑定到同一次挑战。
    """
    if not is_enabled():
        raise SmsSendError("短信服务未配置")
    params = {
        "PhoneNumber": _national_number(phone),
        "CountryCode": settings.aliyun_sms_country_code,
        "SignName": settings.aliyun_sms_sign_name,
        "TemplateCode": settings.aliyun_sms_template_code,
        "TemplateParam": json.dumps(
            {"code": "##code##", "min": str(settings.verify_code_ttl_seconds // 60)}
        ),
        # 占位符 ##code## 模式下 CodeType 必填：1 = 纯数字
        "CodeType": "1",
        "CodeLength": "6",
        "ValidTime": str(settings.verify_code_ttl_seconds),
        "Interval": str(settings.verify_send_interval_seconds),
    }
    if settings.aliyun_sms_scheme_name:
        params["SchemeName"] = settings.aliyun_sms_scheme_name
    if out_id:
        params["OutId"] = out_id
    data = _call("SendSmsVerifyCode", params)
    if data.get("Code") != "OK":
        raise SmsSendError(f"短信发送失败（{data.get('Code', 'Unknown')}）")


def check_verify_code(phone: str, code: str, out_id: str | None = None) -> bool:
    """核验手机号 + 验证码。

    注意：以返回的 ``Model.VerifyResult == "PASS"`` 判定通过，
    不能只看 ``Code=OK`` / ``Success=true``（核验失败时 VerifyResult 为
    ``UNKNOWN``，接口本身仍可能返回 Code=OK）。
    """
    if not is_enabled():
        raise SmsCheckError("短信服务未配置")
    params = {
        "PhoneNumber": _national_number(phone),
        "CountryCode": settings.aliyun_sms_country_code,
        "VerifyCode": code,
    }
    if settings.aliyun_sms_scheme_name:
        params["SchemeName"] = settings.aliyun_sms_scheme_name
    if out_id:
        params["OutId"] = out_id
    data = _call("CheckSmsVerifyCode", params)
    if data.get("Code") != "OK":
        raise SmsCheckError(f"短信核验失败（{data.get('Code', 'Unknown')}）")
    model = data.get("Model") or {}
    return str(model.get("VerifyResult", "")).upper() == "PASS"
