"""v1.8.0 DeepSeek LLM 调用层（非流式 + 工具调用）。

与 v1.7.0 的 ai_client（流式对话）互补：
* 自动整理流水线需要结构化输出（分类 / 摘要 / 知识点）；
* Agent 需要 OpenAI 兼容的 tool calls 循环。

API Key 只在服务端：本模块只从 settings 读取，不写日志、不回显、不入库。
测试通过 set_mock() 注入假的异步实现，不消耗真实额度。
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

import httpx

from app.config import settings

# 测试注入点：签名与 complete() 一致（async）
_mock_handler = None


def set_mock(handler) -> None:
    global _mock_handler
    _mock_handler = handler


def clear_mock() -> None:
    global _mock_handler
    _mock_handler = None


@dataclass
class LLMResult:
    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=dict)


class LLMError(Exception):
    status: int = 0


class LLMNotConfigured(LLMError):
    pass


class LLMAuthError(LLMError):
    status = 401


class LLMBudgetError(LLMError):
    status = 402


class LLMRateLimited(LLMError):
    status = 429


class LLMUpstreamError(LLMError):
    pass


def is_configured() -> bool:
    return bool(settings.ai_enabled and settings.deepseek_api_key)


async def complete(
    messages: list[dict],
    *,
    tools: list[dict] | None = None,
    max_tokens: int | None = None,
    timeout: int | None = None,
    thinking: bool = False,
    temperature: float = 0.3,
) -> LLMResult:
    if _mock_handler is not None:
        return await _mock_handler(
            messages,
            tools=tools,
            max_tokens=max_tokens,
            timeout=timeout,
            thinking=thinking,
            temperature=temperature,
        )
    if not is_configured():
        raise LLMNotConfigured("AI 未配置")

    url = settings.deepseek_base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.deepseek_api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": settings.deepseek_model,
        "messages": messages,
        "stream": False,
        "max_tokens": max_tokens or settings.ai_max_output_tokens,
        "thinking": {"type": "enabled" if thinking else "disabled"},
        "temperature": temperature,
    }
    if thinking:
        payload["reasoning_effort"] = settings.ai_reasoning_effort
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    try:
        async with httpx.AsyncClient(timeout=timeout or settings.ai_timeout_seconds) as client:
            resp = await client.post(url, headers=headers, json=payload)
    except httpx.TimeoutException as exc:
        raise LLMUpstreamError("DeepSeek 请求超时") from exc
    except httpx.HTTPError as exc:
        raise LLMUpstreamError("无法连接 DeepSeek 服务") from exc

    if resp.status_code == 401:
        raise LLMAuthError("DeepSeek API Key 无效或已过期")
    if resp.status_code == 402:
        raise LLMBudgetError("DeepSeek 账户余额不足")
    if resp.status_code == 429:
        raise LLMRateLimited("DeepSeek 触发限流，请稍后再试")
    if resp.status_code >= 400:
        raise LLMUpstreamError(f"DeepSeek 返回错误（{resp.status_code}）")

    try:
        data = resp.json()
    except Exception as exc:
        raise LLMUpstreamError("DeepSeek 返回内容无法解析") from exc
    choices = data.get("choices") or []
    message = (choices[0] or {}).get("message") or {} if choices else {}
    return LLMResult(
        content=message.get("content") or "",
        tool_calls=list(message.get("tool_calls") or []),
        usage=dict(data.get("usage") or {}),
    )


def complete_sync(messages: list[dict], **kwargs) -> LLMResult:
    """同步上下文（后台 Worker / Agent 工具内部）使用的封装。

    如果当前线程已经有正在运行的事件循环（例如 Agent 工具在 async 端点里
    被同步调用），直接在内部 asyncio.run 会抛错；此时改为在新线程里跑独立
    事件循环，保证查询扩展等同步调用在任何上下文都可用。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(complete(messages, **kwargs))

    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(lambda: asyncio.run(complete(messages, **kwargs)))
        return future.result()


def extract_json(text: str):
    """从模型输出中稳健地提取第一个 JSON 对象 / 数组。失败返回 None。"""
    if not text:
        return None
    raw = text.strip()
    # 去掉 ```json 围栏
    raw = re_fence(raw)
    try:
        return json.loads(raw)
    except Exception:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start = raw.find(opener)
        end = raw.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(raw[start : end + 1])
            except Exception:
                continue
    return None


def re_fence(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        if t.endswith("```"):
            t = t[:-3]
        # 去掉开头的语言标识（json）
        first_nl = t.find("\n")
        if first_nl != -1 and t[:first_nl].strip().islower() and len(t[:first_nl].strip()) <= 10:
            t = t[first_nl + 1 :]
    return t.strip()


def complete_json(messages: list[dict], **kwargs):
    """要求模型返回 JSON，并解析；解析失败返回 None。"""
    result = complete_sync(messages, **kwargs)
    return result, extract_json(result.content)
