"""AsyncLLMClient 连接池复用、瞬时 429/5xx 退避重试与流式聚合纯离线单元测试。"""

from __future__ import annotations

import json

import httpx
import pytest

from app.agent.llm_client import (
    AsyncLLMClient,
    close_llm_http_client,
    get_llm_http_client,
)


async def test_llm_shared_http_client_pool_reuse_and_cleanup() -> None:
    """验证全局 LLM HTTP 连接池单例复用与关闭后重建行为。"""
    c1 = get_llm_http_client()
    c2 = get_llm_http_client()
    assert c1 is c2
    assert c1.is_closed is False

    await close_llm_http_client()
    assert c1.is_closed is True

    c3 = get_llm_http_client()
    assert c3 is not c1
    assert c3.is_closed is False
    await close_llm_http_client()


async def test_chat_completion_retries_transient_503_and_recovers() -> None:
    """验证非流式请求在 503 网关抖动时自动指数退避重试并成功返回。"""
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(503, json={"error": "upstream overloaded"}, request=request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "CELL-03 直流接触器触点烧蚀",
                            "reasoning_content": "结合实时电流与手册分析",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 35, "total_tokens": 155},
            },
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        llm = AsyncLLMClient(
            base_url="http://mock-llm/v1",
            api_key="test-key",
            http_client=mock_client,
            max_retries=2,
            retry_base_delay=0.01,
        )
        res = await llm.chat_completion([{"role": "user", "content": "诊断 CELL-03"}])

    assert attempts == 3
    assert res.content == "CELL-03 直流接触器触点烧蚀"
    assert res.total_tokens == 155


async def test_chat_completion_fast_fails_on_non_retryable_400() -> None:
    """验证客户端参数错误（400）绝不浪费重试次数，立即抛出 HTTPStatusError。"""
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(400, json={"error": "invalid parameter"}, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        llm = AsyncLLMClient(
            base_url="http://mock-llm/v1",
            api_key="test-key",
            http_client=mock_client,
            max_retries=2,
            retry_base_delay=0.01,
        )
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await llm.chat_completion([{"role": "user", "content": "bad request"}])

    assert exc_info.value.response.status_code == 400
    assert attempts == 1


async def test_stream_chat_completion_retries_before_first_chunk_and_aggregates_tools() -> None:
    """验证流式接口首包前遇 502 自动重试，并正确聚合流式 thinking/token/tool_calls 与 usage。"""
    attempts = 0

    sse_lines = [
        {
            "choices": [
                {"delta": {"reasoning_content": "先查指标"}, "finish_reason": None},
            ]
        },
        {
            "choices": [
                {"delta": {"content": "正在诊断"}, "finish_reason": None},
            ]
        },
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "function": {"name": "query_device_metrics", "arguments": '{"device_code":'},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ]
        },
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": '"CELL-03"}'},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 200, "completion_tokens": 40, "total_tokens": 240},
        },
    ]
    sse_body = "".join(f"data: {json.dumps(item, ensure_ascii=False)}\n\n" for item in sse_lines)
    sse_body += "data: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(502, text="Bad Gateway", request=request)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=sse_body.encode("utf-8"),
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        llm = AsyncLLMClient(
            base_url="http://mock-llm/v1",
            api_key="test-key",
            http_client=mock_client,
            max_retries=2,
            retry_base_delay=0.01,
        )
        events = [ev async for ev in llm.stream_chat_completion([{"role": "user", "content": "查指标"}])]

    assert attempts == 2
    assert events[0] == {"type": "thinking", "delta": "先查指标"}
    assert events[1] == {"type": "token", "delta": "正在诊断"}
    final = events[-1]["response"]
    assert final.finish_reason == "tool_calls"
    assert final.total_tokens == 240
    assert len(final.tool_calls) == 1
    assert final.tool_calls[0].name == "query_device_metrics"
    assert final.tool_calls[0].arguments == {"device_code": "CELL-03"}
