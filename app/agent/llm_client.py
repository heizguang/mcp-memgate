"""OpenAI 协议兼容异步大模型客户端（支持 AutoDL / DeepSeek / 通义千问等 + tenacity 重试）。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.config import get_settings
from app.infra.logging_conf import get_logger

logger = get_logger(__name__)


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
    """基于 httpx.AsyncClient 的全异步大模型客户端（严禁同步阻塞 I/O）。"""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        default_model: str | None = None,
        timeout_seconds: int | None = None,
    ) -> None:
        settings = get_settings()
        self._base_url = (base_url or settings.llm_base_url).rstrip("/")
        self._api_key = api_key if api_key is not None else settings.llm_api_key
        self._default_model = default_model or settings.llm_model
        self._timeout = float(timeout_seconds or settings.llm_timeout_seconds)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.8, min=0.8, max=6.0),
        retry=retry_if_exception_type((httpx.TimeoutException, httpx.NetworkError)),
        reraise=True,
    )
    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.2,
        max_tokens: int = 2048,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        """发起非流式对话/工具决策推理请求。"""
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

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                f"{self._base_url}/chat/completions",
                headers=self._headers(),
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()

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
    ) -> AsyncIterator[dict[str, Any]]:
        """发起流式推理，按块产出 thinking / token / done（聚合完整 tool_calls 与 usage）。"""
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

        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls_acc: dict[int, dict[str, str]] = {}
        finish_reason = "stop"
        usage: dict[str, Any] = {}

        async with (
            httpx.AsyncClient(timeout=self._timeout) as client,
            client.stream(
                "POST",
                f"{self._base_url}/chat/completions",
                headers=self._headers(),
                json=payload,
            ) as resp,
        ):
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
                    reasoning_parts.append(str(reasoning_delta))
                    yield {"type": "thinking", "delta": str(reasoning_delta)}

                content_delta = delta.get("content")
                if content_delta:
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
