"""FastMCP 权限网关中间件：JWT 鉴权、按角色动态裁剪工具列表、限流拦截与全链路审计。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Sequence
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool, ToolResult

from app.infra.logging_conf import (
    bind_log_context,
    generate_trace_id,
    get_logger,
    reset_log_context,
)
from app.infra.security import AuthError, decode_access_token
from app.mcp_gateway.audit import write_audit_standalone
from app.mcp_gateway.context import (
    GatewayContext,
    get_optional_gateway_context,
    reset_gateway_context,
    set_gateway_context,
)
from app.mcp_gateway.policy_engine import (
    PolicyDeniedError,
    PolicyEngine,
    RateLimitExceededError,
)
from app.models.schemas import AuditDecision, RiskLevel

logger = get_logger(__name__)


class PolicyMiddleware(Middleware):
    """挂载在 FastMCP 服务端上的统一策略中间件。"""

    def __init__(self, policy_engine: PolicyEngine) -> None:
        self._engine = policy_engine

    def _resolve_gateway_context(self) -> GatewayContext:
        """从 HTTP Bearer JWT 或进程内受信任上下文解析调用方身份。

        安全底线：绝不信任未签名的 HTTP Header（如 X-Role / X-Tenant-Id），
        远程 Streamable HTTP 调用必须携带经服务端签名的 JWT 令牌。
        """
        headers = get_http_headers(include_all=True)
        if headers:
            auth_header = headers.get("authorization") or ""
            if not auth_header.lower().startswith("bearer "):
                raise ToolError("认证失败：HTTP 请求头缺少有效的 Bearer JWT 令牌")
            token = auth_header[7:].strip()
            try:
                claims = decode_access_token(token)
            except AuthError as exc:
                raise ToolError(f"认证失败：{exc}") from exc

            trace_id = headers.get("x-trace-id") or generate_trace_id()
            session_id = headers.get("x-session-id") or f"sess-{trace_id}"
            raw_turn = headers.get("x-turn-index") or "0"
            try:
                turn_index = int(raw_turn)
            except ValueError:
                turn_index = 0
            idem_key = headers.get("x-idempotency-key") or None
            return GatewayContext(
                tenant_id=claims["tenant_id"],
                user_id=claims["user_id"],
                username=claims["username"],
                role=claims["role"],
                trace_id=trace_id,
                session_id=session_id,
                turn_index=turn_index,
                idempotency_key=idem_key,
            )

        # 仅当非 HTTP 传输（进程内 FastMCPTransport 测试或受信任调用）时回退至 ContextVar
        inproc_ctx = get_optional_gateway_context()
        if inproc_ctx is not None:
            return inproc_ctx

        raise ToolError("认证失败：未检测到已认证的用户上下文或 Bearer JWT 令牌")

    async def on_list_tools(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Sequence[Tool]],
    ) -> Sequence[Tool]:
        """按角色动态裁剪暴露给大模型的工具列表（如 viewer 完全看不到任何写/高危工具）。"""
        ctx = self._resolve_gateway_context()
        log_tokens = bind_log_context(
            trace_id=ctx.trace_id,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
        )
        try:
            all_tools = await call_next(context)
            visible_names = await self._engine.get_visible_tool_names(ctx.role)
            filtered = [tool for tool in all_tools if tool.name in visible_names]
            logger.info(
                "已完成按角色动态工具列表裁剪",
                extra={
                    "extra_fields": {
                        "role": ctx.role.value,
                        "total_tools": len(all_tools),
                        "visible_tools": [t.name for t in filtered],
                    }
                },
            )
            return filtered
        finally:
            reset_log_context(log_tokens)

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, ToolResult],
    ) -> ToolResult:
        """对每次工具调用统一执行鉴权、RBAC 策略、限流、风险分级拦截与审计埋点。"""
        start_perf = time.perf_counter()
        ctx = self._resolve_gateway_context()
        tool_name = str(context.message.name)
        args: dict[str, Any] = dict(context.message.arguments or {})

        log_tokens = bind_log_context(
            trace_id=ctx.trace_id,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
        )
        ctx_token = set_gateway_context(ctx)
        try:
            # 1. 策略、角色 RBAC、跨租户注入检查与分钟级限流
            try:
                policy = await self._engine.authorize_call(ctx, tool_name, args)
            except (PolicyDeniedError, RateLimitExceededError) as exc:
                raise ToolError(str(exc)) from exc

            # 2. 按风险分级分流
            if policy.risk_level == RiskLevel.L0_READ.value:
                try:
                    result = await asyncio.wait_for(
                        call_next(context),
                        timeout=float(policy.timeout_sec),
                    )
                except TimeoutError as exc:
                    elapsed = int((time.perf_counter() - start_perf) * 1000)
                    await write_audit_standalone(
                        trace_id=ctx.trace_id,
                        tenant_id=ctx.tenant_id,
                        user_id=ctx.user_id,
                        action_type="TOOL_CALL",
                        target=tool_name,
                        decision=AuditDecision.DENY,
                        detail_json={"reason": "只读工具执行超时", "timeout_sec": policy.timeout_sec},
                        latency_ms=elapsed,
                    )
                    raise ToolError(f"只读工具 {tool_name} 执行超时（>{policy.timeout_sec}s）") from exc

                elapsed = int((time.perf_counter() - start_perf) * 1000)
                await write_audit_standalone(
                    trace_id=ctx.trace_id,
                    tenant_id=ctx.tenant_id,
                    user_id=ctx.user_id,
                    action_type="TOOL_CALL",
                    target=tool_name,
                    decision=AuditDecision.ALLOW,
                    detail_json={"risk_level": policy.risk_level, "args": args},
                    latency_ms=elapsed,
                )
                return result

            if policy.risk_level == RiskLevel.L1_WRITE.value:
                try:
                    payload = await self._engine.intercept_l1_write(
                        ctx, policy, tool_name, args, start_perf
                    )
                except PolicyDeniedError as exc:
                    raise ToolError(str(exc)) from exc
                return ToolResult(
                    content=json.dumps(payload, ensure_ascii=False),
                    structured_content=payload,
                )

            if policy.risk_level == RiskLevel.L2_HIGH_RISK.value:
                try:
                    payload = await self._engine.intercept_l2_high_risk(
                        ctx, policy, tool_name, args, start_perf
                    )
                except PolicyDeniedError as exc:
                    raise ToolError(str(exc)) from exc
                return ToolResult(
                    content=json.dumps(payload, ensure_ascii=False),
                    structured_content=payload,
                )

            raise ToolError(f"未知的工具风险级别：{policy.risk_level}")
        finally:
            reset_gateway_context(ctx_token)
            reset_log_context(log_tokens)
