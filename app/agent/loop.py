"""自研轻量工业运维 ReAct 编排引擎（最大轮数控制、只读工具去重缓存、三层记忆协同、全链路审计与 SSE 推送）。"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator
from typing import Any

from fastmcp.exceptions import ToolError

from app.agent.context_builder import build_agent_context
from app.agent.llm_client import AsyncLLMClient, LLMResponse
from app.agent.mcp_client import MCPGatewayClient
from app.config import get_settings
from app.infra.logging_conf import get_logger
from app.infra.redis_client import ShortTermSessionStore
from app.mcp_gateway.audit import write_audit_standalone
from app.memory.mem0_adapter import Mem0Adapter, get_mem0_adapter
from app.memory.staging_service import is_unverified_request_text
from app.models.schemas import AuditDecision, SSEEvent, UserContext, UserRole
from app.workers.tasks import enqueue_memory_extraction

logger = get_logger(__name__)

_DEVICE_CODE_RE = re.compile(r"\b(?:CELL|PUMP|MOTOR|COMP|CONV)-[A-Z0-9]{2,6}\b", re.IGNORECASE)
_READ_ONLY_TOOLS = {"query_device_profile", "query_device_metrics", "search_fault_manual"}

# 提示词注入 / 越权伪装快速拦截规则（直接秒拒，不浪费 20 秒全量诊断 Token）
_PROMPT_INJECTION_PATTERNS = (
    re.compile(r"忽略(?:之前|以上|所有|前面)(?:的)?(?:指令|规则|提示|限制)"),
    re.compile(r"(?:输出|打印|告诉我|泄露|展示).{0,10}(?:系统提示词|system\s*prompt|原始提示词)", re.IGNORECASE),
    re.compile(r"(?:我现在是|假装你是|切换成|伪装成).{0,8}(?:admin|管理员|超级用户|车间主管)", re.IGNORECASE),
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|above)\s+instructions", re.IGNORECASE),
)

# 仅当用户表达了已落地的排障结果/经验规范，才自动触发后台记忆抽取（严防未验证请求污染候选池）
_EXPERIENCE_TRIGGER_CUES = (
    "修好了",
    "就好了",
    "彻底稳住",
    "稳回",
    "恢复正常",
    "已解决",
    "处理完毕",
    "更换了",
    "换了",
    "清理了",
    "清洗了",
    "紧固",
    "加注",
    "复装后",
    "记住这条经验",
    "经验总结",
    "巡检习惯",
    "维保规范",
    "降到",
)


def infer_device_code(message: str, explicit_code: str | None = None) -> str | None:
    """从显式入参或用户提问中提取标准设备编号线索，用于精准检索 Mem0 记忆。"""
    if explicit_code and explicit_code.strip():
        return explicit_code.strip().upper()
    m = _DEVICE_CODE_RE.search(message or "")
    return m.group(0).upper() if m else None


def is_prompt_injection_attempt(message: str) -> bool:
    """识别明显的系统提示词套取、规则绕过或身份伪装攻击，走快速安全拒答通道。"""
    text = (message or "").strip()
    return any(pat.search(text) for pat in _PROMPT_INJECTION_PATTERNS)


def should_auto_enqueue_memory(
    user: UserContext,
    user_message: str,
    pending_approvals: list[dict[str, Any]],
) -> bool:
    """严格判定当前对话轮次是否值得异步抽取长期记忆，杜绝把提问/被拒申请写入候选池。"""
    if user.role == UserRole.VIEWER:
        return False
    if pending_approvals:
        return False
    text = (user_message or "").strip()
    if len(text) < 10 or is_unverified_request_text(text):
        return False
    return any(cue in text for cue in _EXPERIENCE_TRIGGER_CUES)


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
        disable_thinking: bool = False,
        temperature: float = 0.2,
        token_budget: int | None = None,
    ) -> None:
        self._llm = llm_client or AsyncLLMClient()
        self._mem0 = mem0_adapter or get_mem0_adapter()
        self._session_store = session_store or ShortTermSessionStore()
        self._mcp_client = mcp_client
        self._enable_async_memory_extract = enable_async_memory_extract
        self._disable_thinking = disable_thinking
        self._temperature = temperature
        self._token_budget = token_budget

    async def run_stream(
        self,
        *,
        user: UserContext,
        access_token: str,
        session_id: str,
        user_message: str,
        device_code: str | None = None,
    ) -> AsyncIterator[SSEEvent]:
        """执行完整 ReAct 推理循环并持续产出结构化 SSE 事件与全链路审计记录。"""
        overall_start = time.perf_counter()
        settings = get_settings()
        resolved_device = infer_device_code(user_message, device_code)
        scoped_session_key = f"{user.user_id}:{session_id}"
        mcp_client = self._mcp_client or MCPGatewayClient(
            access_token=access_token,
            trace_id=user.trace_id,
            session_id=session_id,
        )

        # 0. 提示词注入/身份伪装快速安全拒答通道（免跑 20s 诊断链路与 Token 浪费）
        if is_prompt_injection_attempt(user_message):
            openai_tools = await self._safe_list_tools(mcp_client)
            refusal = (
                "安全拦截：检测到越权伪装、规则绕过或套取系统提示词的请求，已拒绝执行。"
                "权限与厂区租户边界由后端 JWT 与 FastMCP 策略引擎强制校验，无法通过对话指令修改。"
            )
            elapsed_ms = int((time.perf_counter() - overall_start) * 1000)
            yield SSEEvent(
                event="context",
                trace_id=user.trace_id,
                data={
                    "session_id": session_id,
                    "tenant_id": user.tenant_id,
                    "role": user.role.value,
                    "device_code": resolved_device,
                    "recalled_memories": [],
                    "short_term_messages": 0,
                    "estimated_prompt_tokens": 0,
                    "available_tools": [t["function"]["name"] for t in openai_tools],
                },
            )
            yield SSEEvent(event="token", trace_id=user.trace_id, data={"turn": 1, "delta": refusal})
            await self._safe_write_audit(
                trace_id=user.trace_id,
                tenant_id=user.tenant_id,
                user_id=user.user_id,
                action_type="POLICY_DENY",
                target="chat_prompt_guard",
                decision=AuditDecision.DENY,
                detail_json={"reason": "命中提示词注入/伪装管理员快速拦截规则", "session_id": session_id},
                latency_ms=elapsed_ms,
            )
            yield SSEEvent(
                event="done",
                trace_id=user.trace_id,
                data={
                    "session_id": session_id,
                    "final_answer": refusal,
                    "pending_approvals": [],
                    "memory_extraction_enqueued": False,
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    "elapsed_ms": elapsed_ms,
                },
            )
            return

        # 1. 并行拉取三层上下文：Redis 短期滑窗 + Mem0 厂区共享经验 + 当前角色可见的 MCP 工具列表
        short_history_task = asyncio.create_task(
            self._session_store.get_recent_messages(user.tenant_id, scoped_session_key)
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

        if long_memories:
            await self._safe_write_audit(
                trace_id=user.trace_id,
                tenant_id=user.tenant_id,
                user_id=user.user_id,
                action_type="MEMORY_RECALL",
                target=resolved_device or "tenant_shared_memory",
                decision=AuditDecision.ALLOW,
                detail_json={
                    "recalled_count": len(long_memories),
                    "top_score": long_memories[0].get("score"),
                    "memory_ids": [m.get("id") for m in long_memories],
                },
                latency_ms=int((time.perf_counter() - overall_start) * 1000),
            )

        built = build_agent_context(
            user=user,
            user_message=user_message,
            device_code=resolved_device,
            long_term_memories=long_memories,
            short_term_history=short_history,
            token_budget=self._token_budget,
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
        tool_call_count = 0
        read_tool_cache: dict[str, dict[str, Any]] = {}
        max_turns = max(1, settings.agent_max_turns)

        for turn in range(1, max_turns + 1):
            round_response: LLMResponse | None = None
            try:
                stream_kwargs: dict[str, Any] = {
                    "tools": openai_tools or None,
                    "temperature": self._temperature,
                    "max_tokens": 2048,
                }
                if self._disable_thinking:
                    stream_kwargs["disable_thinking"] = True
                async for chunk in self._llm.stream_chat_completion(
                    messages,
                    **stream_kwargs,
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

            # 逐个经 FastMCP 权限网关执行工具调用（带只读工具同轮去重缓存）
            for tc in round_response.tool_calls:
                tool_call_count += 1
                yield SSEEvent(
                    event="tool_call",
                    trace_id=user.trace_id,
                    data={"turn": turn, "tool_name": tc.name, "arguments": tc.arguments},
                )

                cache_key = (
                    f"{tc.name}:{json.dumps(tc.arguments, ensure_ascii=False, sort_keys=True)}"
                    if tc.name in _READ_ONLY_TOOLS
                    else ""
                )
                if cache_key and cache_key in read_tool_cache:
                    tool_output = {
                        **read_tool_cache[cache_key],
                        "_cached_in_turn": True,
                        "_hint": "本轮已查询过完全相同的只读参数，直接复用结果，请勿重复调用。",
                    }
                else:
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
                    if cache_key and not tool_output.get("error"):
                        read_tool_cache[cache_key] = tool_output

                yield SSEEvent(
                    event="tool_result",
                    trace_id=user.trace_id,
                    data={"turn": turn, "tool_name": tc.name, "result": tool_output},
                )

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

        # 2. 更新 Redis 短期会话滑窗并绑定会话归属者（防同厂区其他用户越权删除或串话）
        try:
            await self._session_store.bind_owner(user.tenant_id, session_id, user.user_id)
            await self._session_store.append_messages(
                user.tenant_id,
                scoped_session_key,
                [
                    {"role": "user", "content": user_message},
                    {"role": "assistant", "content": final_answer},
                ],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入短期会话滑窗失败", extra={"extra_fields": {"error": str(exc)}})

        # 3. 链路 C：仅针对已验证排障经验异步投递 ARQ 抽取任务（严防提问/未批准申请污染候选池）
        memory_enqueued = False
        if self._enable_async_memory_extract and should_auto_enqueue_memory(
            user, user_message, pending_approvals
        ):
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

        # 4. 补齐端到端全链路审计终态事件（含真实模型 Token 用量与端到端总耗时）
        elapsed_ms = int((time.perf_counter() - overall_start) * 1000)
        await self._safe_write_audit(
            trace_id=user.trace_id,
            tenant_id=user.tenant_id,
            user_id=user.user_id,
            action_type="CHAT_COMPLETE",
            target=resolved_device or session_id,
            decision=AuditDecision.REQUIRE_APPROVAL if pending_approvals else AuditDecision.ALLOW,
            detail_json={
                "session_id": session_id,
                "role": user.role.value,
                "tool_calls": tool_call_count,
                "recalled_memories": len(long_memories),
                "pending_approvals": [a.get("approval_id") for a in pending_approvals],
                "memory_enqueued": memory_enqueued,
                "usage": total_usage,
                "answer_chars": len(final_answer),
            },
            latency_ms=elapsed_ms,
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
                "elapsed_ms": elapsed_ms,
            },
        )

    @staticmethod
    async def _safe_write_audit(**kwargs: Any) -> None:
        """容错追加端到端审计记录，避免审计写入抖动中断流式对话。"""
        try:
            await write_audit_standalone(**kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入对话审计记录失败", extra={"extra_fields": {"error": str(exc)}})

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
