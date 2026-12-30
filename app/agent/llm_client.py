"""OpenAI 协议兼容异步大模型客户端（复用连接池 + 流式/非流式瞬时故障退避重试）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import get_settings
from app.infra.logging_conf import get_logger

logger = get_logger(__name__)

# 可安全重试的上游瞬时状态码（限流与网关抖动）
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 502, 503, 504})

_shared_http_client: httpx.AsyncClient | None = None


def get_llm_http_client() -> httpx.AsyncClient:
    """获取进程级复用的异步 HTTP 连接池，消除多轮 ReAct 与经验抽取的重复 TCP/TLS 握手。"""
    global _shared_http_client
    if _shared_http_client is None or _shared_http_client.is_closed:
        settings = get_settings()
        _shared_http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(float(settings.llm_timeout_seconds), connect=10.0),
            limits=httpx.Limits(
                max_connections=50,
                max_keepalive_connections=20,
                keepalive_expiry=30.0,
            ),
        )
    return _shared_http_client


async def close_llm_http_client() -> None:
    """关闭全局 LLM 异步 HTTP 连接池，供应用生命周期退出时安全释放资源。"""
    global _shared_http_client
    if _shared_http_client is not None and not _shared_http_client.is_closed:
        await _shared_http_client.aclose()
    _shared_http_client = None


def _is_retryable_llm_error(exc: BaseException) -> bool:
    """判断上游异常是否属于可退避重试的瞬时网络/限流/网关故障。"""
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _RETRYABLE_STATUS_CODES
    return False


@dataclass
class ToolCallSpec:
    """大模型单次返回的工具调用指令。"""

    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str


@dataclass
class LLMResponse:
    """大模型非流式推理统一返回结构（兼容 reasoning_content 与 tool_calls）。"""

    content: str = ""
    reasoning_content: str = ""
    tool_calls: list[ToolCallSpec] = field(default_factory=list)
    finish_reason: str = "stop"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


def _parse_tool_arguments(raw_args: str | dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    if isinstance(raw_args, dict):
        return raw_args, json.dumps(raw_args, ensure_ascii=False)
    text = (raw_args or "{}").strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed, text
        return {"value": parsed}, text
    except json.JSONDecodeError:
        return {}, text


class AsyncLLMClient:
    """基于复用 httpx.AsyncClient 连接池的全异步大模型客户端（严禁同步阻塞 I/O）。"""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        default_model: str | None = None,
        timeout_seconds: int | None = None,
        http_client: httpx.AsyncClient | None = None,
        max_retries: int = 2,
        retry_base_delay: float = 0.8,
    ) -> None:
        settings = get_settings()
        self._base_url = (base_url or settings.llm_base_url).rstrip("/")
        self._api_key = api_key if api_key is not None else settings.llm_api_key
        self._default_model = default_model or settings.llm_model
        self._timeout = float(timeout_seconds or settings.llm_timeout_seconds)
        self._injected_client = http_client
        self._max_retries = max(0, int(max_retries))
        self._retry_base_delay = max(0.0, float(retry_base_delay))

    def _get_client(self) -> httpx.AsyncClient:
        return self._injected_client if self._injected_client is not None else get_llm_http_client()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.2,
        max_tokens: int = 2048,
        response_format: dict[str, Any] | None = None,
        disable_thinking: bool = False,
    ) -> LLMResponse:
        """发起非流式对话/工具决策推理请求（复用连接池 + 429/5xx/网络异常指数退避重试）。"""
        payload: dict[str, Any] = {
            "model": model or self._default_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if response_format is not None:
            payload["response_format"] = response_format
        if disable_thinking:
            payload["thinking"] = {"type": "disabled"}

        client = self._get_client()
        data: dict[str, Any] = {}
        for attempt in range(self._max_retries + 1):
            try:
                resp = await client.post(
                    f"{self._base_url}/chat/completions",
                    headers=self._headers(),
                    json=payload,
                    timeout=self._timeout,
                )
                resp.raise_for_status()
                data = resp.json()
                break
            except Exception as exc:
                if attempt >= self._max_retries or not _is_retryable_llm_error(exc):
                    raise
                delay = min(self._retry_base_delay * (2**attempt), 6.0)
                logger.warning(
                    "上游 LLM 非流式请求出现瞬时异常，准备退避重试",
                    extra={
                        "extra_fields": {
                            "attempt": attempt + 1,
                            "delay_seconds": delay,
                            "error": str(exc),
                        }
                    },
                )
                await asyncio.sleep(delay)

        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        usage = data.get("usage") or {}

        parsed_calls: list[ToolCallSpec] = []
        for idx, tc in enumerate(message.get("tool_calls") or []):
            fn = tc.get("function") or {}
            args_dict, raw_args = _parse_tool_arguments(fn.get("arguments"))
            parsed_calls.append(
                ToolCallSpec(
                    id=str(tc.get("id") or f"call_{idx}"),
                    name=str(fn.get("name") or ""),
                    arguments=args_dict,
                    raw_arguments=raw_args,
                )
            )

        return LLMResponse(
            content=str(message.get("content") or ""),
            reasoning_content=str(message.get("reasoning_content") or ""),
            tool_calls=parsed_calls,
            finish_reason=str(choice.get("finish_reason") or "stop"),
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
        )

    async def stream_chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.2,
        max_tokens: int = 2048,
        disable_thinking: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """发起流式推理，按块产出 thinking / token / final（首包前支持瞬时故障退避重试）。"""
        payload: dict[str, Any] = {
            "model": model or self._default_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if disable_thinking:
            payload["thinking"] = {"type": "disabled"}

        client = self._get_client()

        for attempt in range(self._max_retries + 1):
            content_parts: list[str] = []
            reasoning_parts: list[str] = []
            tool_calls_acc: dict[int, dict[str, str]] = {}
            finish_reason = "stop"
            usage: dict[str, Any] = {}
            emitted_any = False

            try:
                async with client.stream(
                    "POST",
                    f"{self._base_url}/chat/completions",
                    headers=self._headers(),
                    json=payload,
                    timeout=self._timeout,
                ) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        stripped = line.strip()
                        if not stripped or not stripped.startswith("data:"):
                            continue
                        raw_data = stripped[5:].strip()
                        if raw_data == "[DONE]":
                            break
                        try:
                            chunk = json.loads(raw_data)
                        except json.JSONDecodeError:
                            continue

                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        if choices[0].get("finish_reason"):
                            finish_reason = str(choices[0]["finish_reason"])

                        reasoning_delta = delta.get("reasoning_content")
                        if reasoning_delta:
                            emitted_any = True
                            reasoning_parts.append(str(reasoning_delta))
                            yield {"type": "thinking", "delta": str(reasoning_delta)}

                        content_delta = delta.get("content")
                        if content_delta:
                            emitted_any = True
                            content_parts.append(str(content_delta))
                            yield {"type": "token", "delta": str(content_delta)}

                        for tc_delta in delta.get("tool_calls") or []:
                            idx = int(tc_delta.get("index", 0))
                            slot = tool_calls_acc.setdefault(
                                idx,
                                {"id": "", "name": "", "arguments": ""},
                            )
                            if tc_delta.get("id"):
                                slot["id"] = str(tc_delta["id"])
                            fn = tc_delta.get("function") or {}
                            if fn.get("name"):
                                slot["name"] += str(fn["name"])
                            if fn.get("arguments"):
                                slot["arguments"] += str(fn["arguments"])
            except Exception as exc:
                # 仅在尚未向调用方输出任何内容时安全重试，避免重复输出已推送片段
                if emitted_any or attempt >= self._max_retries or not _is_retryable_llm_error(exc):
                    raise
                delay = min(self._retry_base_delay * (2**attempt), 6.0)
                logger.warning(
                    "上游 LLM 流式建连出现瞬时异常，首包前准备退避重试",
                    extra={
                        "extra_fields": {
                            "attempt": attempt + 1,
                            "delay_seconds": delay,
                            "error": str(exc),
                        }
                    },
                )
                await asyncio.sleep(delay)
                continue

            parsed_calls: list[ToolCallSpec] = []
            for idx in sorted(tool_calls_acc.keys()):
                slot = tool_calls_acc[idx]
                args_dict, raw_args = _parse_tool_arguments(slot["arguments"])
                parsed_calls.append(
                    ToolCallSpec(
                        id=slot["id"] or f"call_{idx}",
                        name=slot["name"],
                        arguments=args_dict,
                        raw_arguments=raw_args,
                    )
                )

            yield {
                "type": "final",
                "response": LLMResponse(
                    content="".join(content_parts),
                    reasoning_content="".join(reasoning_parts),
                    tool_calls=parsed_calls,
                    finish_reason=finish_reason,
                    prompt_tokens=int(usage.get("prompt_tokens") or 0),
                    completion_tokens=int(usage.get("completion_tokens") or 0),
                    total_tokens=int(usage.get("total_tokens") or 0),
                ),
            }
            return
