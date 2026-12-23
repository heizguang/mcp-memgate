"""连接 FastMCP Streamable HTTP 权限网关的异步客户端封装。

特点：
1. 强制透传经签名的 Bearer JWT 与全链路追踪头（X-Trace-Id / X-Session-Id / X-Turn-Index / X-Idempotency-Key）；
2. 针对本地/内网网关地址自动禁用系统代理（trust_env=False），避免 Windows 本机代理拦截 127.0.0.1；
3. 自动将 FastMCP 工具列表转换为 OpenAI Chat Completions 兼容的 `tools` Schema。
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse

import httpx2
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from app.config import get_settings


def build_mcp_httpx_client_factory(url: str):
    """构造 httpx2.AsyncClient 工厂：本地回环地址关闭 trust_env 防止走系统代理。"""
    hostname = (urlparse(url).hostname or "").lower()
    is_local = hostname in {"127.0.0.1", "localhost", "::1"}

    def _factory(**kwargs: Any) -> httpx2.AsyncClient:
        kwargs.setdefault("timeout", httpx2.Timeout(30.0, read=None))
        if is_local:
            kwargs["trust_env"] = False
        return httpx2.AsyncClient(**kwargs)

    return _factory


def parse_mcp_tool_result(call_result: Any) -> dict[str, Any]:
    """从 FastMCP Client.call_tool 返回结果中统一提取结构化字典。"""
    structured = getattr(call_result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    data = getattr(call_result, "data", None)
    if isinstance(data, dict):
        return data
    content = getattr(call_result, "content", None) or []
    for block in content:
        text = getattr(block, "text", None)
        if text:
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
                return {"result": parsed}
            except json.JSONDecodeError:
                return {"text": text}
    return {"raw": str(call_result)}


class MCPGatewayClient:
    """面向 Agent Loop 的 FastMCP Streamable HTTP 异步调用客户端。"""

    def __init__(
        self,
        *,
        access_token: str,
        trace_id: str,
        session_id: str,
        mcp_url: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        settings = get_settings()
        self._url = mcp_url or settings.mcp_server_url
        self._access_token = access_token
        self._trace_id = trace_id
        self._session_id = session_id
        self._extra_headers = dict(extra_headers or {})

    def _make_transport(
        self,
        *,
        turn_index: int = 0,
        idempotency_key: str | None = None,
    ) -> StreamableHttpTransport:
        headers: dict[str, str] = {
            **self._extra_headers,
            "Authorization": f"Bearer {self._access_token}",
            "X-Trace-Id": self._trace_id,
            "X-Session-Id": self._session_id,
            "X-Turn-Index": str(turn_index),
        }
        if idempotency_key:
            headers["X-Idempotency-Key"] = idempotency_key
        return StreamableHttpTransport(
            url=self._url,
            headers=headers,
            httpx_client_factory=build_mcp_httpx_client_factory(self._url),
        )

    async def list_tools(self) -> list[Any]:
        """获取当前 JWT 角色可见的工具列表（已由网关 Middleware 动态裁剪）。"""
        transport = self._make_transport()
        async with Client(transport) as client:
            return list(await client.list_tools())

    async def list_tools_openai_schema(self) -> list[dict[str, Any]]:
        """将当前角色可见的 MCP 工具转换为 OpenAI Function Calling `tools` 格式。"""
        tools = await self.list_tools()
        schemas: list[dict[str, Any]] = []
        for tool in tools:
            input_schema = getattr(tool, "input_schema", None) or {
                "type": "object",
                "properties": {},
            }
            schemas.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description or tool.name,
                        "parameters": input_schema,
                    },
                }
            )
        return schemas

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        turn_index: int = 0,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """携带 JWT、追踪头与幂等上下文调用远程 FastMCP 工具并解析结果。"""
        transport = self._make_transport(
            turn_index=turn_index,
            idempotency_key=idempotency_key,
        )
        async with Client(transport) as client:
            res = await client.call_tool(tool_name, arguments)
            return parse_mcp_tool_result(res)
