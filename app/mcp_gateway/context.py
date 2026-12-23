"""FastMCP 网关调用上下文管理（基于 ContextVar 严格传递经认证的租户与角色身份）。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass

from app.models.schemas import UserRole


@dataclass(frozen=True)
class GatewayContext:
    """经权限中间件校验后的单次 MCP 调用可信上下文。"""

    tenant_id: str
    user_id: str
    username: str
    role: UserRole
    trace_id: str
    session_id: str
    turn_index: int = 0
    idempotency_key: str | None = None


_gateway_context_var: ContextVar[GatewayContext | None] = ContextVar(
    "mcp_gateway_context",
    default=None,
)


def set_gateway_context(ctx: GatewayContext) -> Token[GatewayContext | None]:
    """绑定当前协程的网关调用上下文。"""
    return _gateway_context_var.set(ctx)


def reset_gateway_context(token: Token[GatewayContext | None]) -> None:
    """恢复当前协程的网关调用上下文。"""
    _gateway_context_var.reset(token)


def get_optional_gateway_context() -> GatewayContext | None:
    """读取当前网关上下文（若未绑定返回 None）。"""
    return _gateway_context_var.get()


def get_current_gateway_context() -> GatewayContext:
    """读取当前必须存在的已认证网关上下文，未认证时强制报错阻断。"""
    ctx = _gateway_context_var.get()
    if ctx is None:
        raise PermissionError("未检测到已认证的网关租户上下文，拒绝执行工业运维工具")
    return ctx


@contextmanager
def use_gateway_context(ctx: GatewayContext) -> Iterator[GatewayContext]:
    """便捷上下文管理器，用于测试或进程内可信调用时绑定网关身份。"""
    token = set_gateway_context(ctx)
    try:
        yield ctx
    finally:
        reset_gateway_context(token)
