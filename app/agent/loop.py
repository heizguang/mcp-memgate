"""自研轻量工业运维 ReAct 编排引擎（最大轮数控制、超时保护、三层记忆协同、L2 审批挂起与 SSE 流式推送）。"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from typing import Any

from fastmcp.exceptions import ToolError

from app.agent.context_builder import build_agent_context
from app.agent.llm_client import AsyncLLMClient, LLMResponse
from app.agent.mcp_client import MCPGatewayClient
from app.config import get_settings
from app.infra.logging_conf import get_logger
from app.infra.redis_client import ShortTermSessionStore
from app.memory.mem0_adapter import Mem0Adapter, get_mem0_adapter
from app.models.schemas import SSEEvent, UserContext
from app.workers.tasks import enqueue_memory_extraction

logger = get_logger(__name__)

_DEVICE_CODE_RE = re.compile(r"\b(?:CELL|PUMP|MOTOR|COMP|CONV)-[A-Z0-9]{2,6}\b", re.IGNORECASE)


def infer_device_code(message: str, explicit_code: str | None = None) -> str | None:
    """从显式入参或用户提问中提取标准设备编号线索，用于精准检索 Mem0 记忆。"""
    if explicit_code and explicit_code.strip():
        return explicit_code.strip().upper()
    m = _DEVICE_CODE_RE.search(message or "")
    return m.group(0).upper() if m else None


class IndustrialAgentLoop:
    """面向工业设备故障诊断与维修派单的自研 ReAct 编排器。"""

    def __init__(
        self,
        *,
        llm_client: AsyncLLMClient | None = None,
        mem0_adapter: Mem0Adapter | None = None,
        session_store: ShortTermSessionStore | None = None,
        mcp_client: MCPGatewayClient | None = None,
        enable_async_memory_extract: bool = True,
    ) -> None:
        self._llm = llm_client or AsyncLLMClient()
        self._mem0 = mem0_adapter or get_mem0_adapter()
        self._session_store = session_store or ShortTermSessionStore()
        self._mcp_client = mcp_client
        self._enable_async_memory_extract = enable_async_memory_extract

    async def run_stream(
        self,
        *,
        user: UserContext,
        access_token: str,
        session_id: str,
        user_message: str,
        device_code: str | None = None,
    ) -> AsyncIterator[SSEEvent]:
        """执行完整 ReAct 推理循环并持续产出结构化 SSE 事件。"""
        settings = get_settings()
        resolved_device = infer_device_code(user_message, device_code)
        mcp_client = self._mcp_client or MCPGatewayClient(
            access_token=access_token,
            trace_id=user.trace_id,
            session_id=session_id,
        )

        # 1. 并行拉取三层上下文：Redis 短期滑窗 + Mem0 长期经验 + 当前角色可见的 MCP 工具列表
        short_history_task = asyncio.create_task(
            self._session_store.get_recent_messages(user.tenant_id, session_id)
        )
        long_mem_task = asyncio.create_task(
            self._mem0.search_memories(
                tenant_id=user.tenant_id,
                user_id=user.user_id,
                query=user_message,
                device_code=resolved_device,
            )
        )
        tools_task = asyncio.create_task(self._safe_list_tools(mcp_client))

        short_history, long_memories, openai_tools = await asyncio.gather(
            short_history_task,
            long_mem_task,
            tools_task,
        )

        built = build_agent_context(
            user=user,
            user_message=user_message,
            device_code=resolved_device,
            long_term_memories=long_memories,
            short_term_history=short_history,
        )
        messages: list[dict[str, Any]] = list(built.messages)

        yield SSEEvent(
            event="context",
            trace_id=user.trace_id,
            data={
                "session_id": session_id,
                "tenant_id": user.tenant_id,
                "role": user.role.value,
                "device_code": resolved_device,
                "recalled_memories": long_memories,
                "short_term_messages": built.history_count,
                "estimated_prompt_tokens": built.estimated_tokens,
                "available_tools": [t["function"]["name"] for t in openai_tools],
            },
        )

        final_answer_parts: list[str] = []
        pending_approvals: list[dict[str, Any]] = []
        total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        max_turns = max(1, settings.agent_max_turns)

        for turn in range(1, max_turns + 1):
            round_response: LLMResponse | None = None
            try:
                async for chunk in self._llm.stream_chat_completion(
                    messages,
                    tools=openai_tools or None,
                    temperature=0.2,
                    max_tokens=2048,
                ):
                    ctype = chunk["type"]
                    if ctype == "thinking":
                        yield SSEEvent(
                            event="thinking",
                            trace_id=user.trace_id,
                            data={"turn": turn, "delta": chunk["delta"]},
                        )
                    elif ctype == "token":
                        yield SSEEvent(
                            event="token",
                            trace_id=user.trace_id,
                            data={"turn": turn, "delta": chunk["delta"]},
                        )
                    elif ctype == "final":
                        round_response = chunk["response"]
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "大模型流式推理异常",
                    extra={"extra_fields": {"turn": turn, "error": str(exc)}},
                )
                yield SSEEvent(
                    event="error",
                    trace_id=user.trace_id,
                    data={"message": f"大模型调用失败：{exc}", "turn": turn},
                )
                return

            if round_response is None:
                break

            total_usage["prompt_tokens"] += round_response.prompt_tokens
            total_usage["completion_tokens"] += round_response.completion_tokens
            total_usage["total_tokens"] += round_response.total_tokens

            # 无工具调用 → 本轮输出即为最终回答，退出 ReAct 循环
            if not round_response.tool_calls:
                if round_response.content:
                    final_answer_parts.append(round_response.content)
                break

            # 记录 assistant 工具调用消息进入工作记忆
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": round_response.content or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": tc.raw_arguments},
                    }
                    for tc in round_response.tool_calls
                ],
            }
            messages.append(assistant_msg)

            # 逐个经 FastMCP 权限网关执行工具调用
            for tc in round_response.tool_calls:
                yield SSEEvent(
                    event="tool_call",
                    trace_id=user.trace_id,
                    data={"turn": turn, "tool_name": tc.name, "arguments": tc.arguments},
                )

                try:
                    tool_output = await mcp_client.call_tool(
                        tc.name,
                        tc.arguments,
                        turn_index=turn,
                    )
                except ToolError as exc:
                    tool_output = {"error": True, "denied": True, "message": str(exc)}
                except Exception as exc:  # noqa: BLE001
                    tool_output = {"error": True, "message": f"调用 MCP 网关异常：{exc}"}

                yield SSEEvent(
                    event="tool_result",
                    trace_id=user.trace_id,
                    data={"turn": turn, "tool_name": tc.name, "result": tool_output},
                )

                # 若命中 L2 高危审批阻断，立刻推送人工审批卡片事件给前端
                if tool_output.get("requires_approval") or (
                    tool_output.get("status") == "PENDING_APPROVAL"
                ):
                    pending_approvals.append(tool_output)
                    yield SSEEvent(
                        event="approval_required",
                        trace_id=user.trace_id,
                        data=tool_output,
                    )

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tc.name,
                        "content": json.dumps(tool_output, ensure_ascii=False),
                    }
                )
        else:
            # 达到最大轮次上限时的优雅兜底提示
            fallback_note = "\n\n（已达到单次对话最大工具排查轮次上限，请结合上述观测结果继续追问。）"
            final_answer_parts.append(fallback_note)
            yield SSEEvent(
                event="token",
                trace_id=user.trace_id,
                data={"turn": max_turns, "delta": fallback_note},
            )

        final_answer = "".join(final_answer_parts).strip()
        if not final_answer and pending_approvals:
            appr = pending_approvals[0]
            final_answer = (
                f"高危操作「{appr.get('tool_name')}」已被权限网关拦截，"
                f"已生成审批单 {appr.get('approval_id')}，等待车间主管审批后自动恢复执行。"
            )
            yield SSEEvent(
                event="token",
                trace_id=user.trace_id,
                data={"turn": max_turns, "delta": final_answer},
            )

        # 2. 更新 Redis 短期会话滑窗
        try:
            await self._session_store.append_messages(
                user.tenant_id,
                session_id,
                [
                    {"role": "user", "content": user_message},
                    {"role": "assistant", "content": final_answer},
                ],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入短期会话滑窗失败", extra={"extra_fields": {"error": str(exc)}})

        # 3. 链路 C：对话结束后异步投递 ARQ 经验抽取与 PII 审查任务（不阻塞主响应）
        memory_enqueued = False
        if self._enable_async_memory_extract:
            try:
                await enqueue_memory_extraction(
                    tenant_id=user.tenant_id,
                    user_id=user.user_id,
                    session_id=session_id,
                    trace_id=user.trace_id,
                    raw_text=user_message,
                    device_code=resolved_device,
                )
                memory_enqueued = True
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "投递异步记忆抽取任务失败（已忽略，不影响主回复）",
                    extra={"extra_fields": {"error": str(exc)}},
                )

        yield SSEEvent(
            event="done",
            trace_id=user.trace_id,
            data={
                "session_id": session_id,
                "final_answer": final_answer,
                "pending_approvals": pending_approvals,
                "memory_extraction_enqueued": memory_enqueued,
                "usage": total_usage,
            },
        )

    @staticmethod
    async def _safe_list_tools(mcp_client: MCPGatewayClient) -> list[dict[str, Any]]:
        """容错拉取 MCP 工具 Schema，避免网关短暂不可达时直接中断纯问答。"""
        try:
            return await mcp_client.list_tools_openai_schema()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "拉取 FastMCP 工具列表失败，本轮将降级为无工具对话",
                extra={"extra_fields": {"error": str(exc)}},
            )
            return []
