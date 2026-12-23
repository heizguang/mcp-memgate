"""FastMCP 工业运维权限网关服务入口（Streamable HTTP）。"""

from __future__ import annotations

from typing import Any

import uvicorn
from fastmcp import FastMCP

from app.config import get_settings
from app.infra.logging_conf import get_logger, setup_logging
from app.mcp_gateway.middleware import PolicyMiddleware
from app.mcp_gateway.policy_engine import PolicyEngine
from app.mcp_gateway.tools.device_query import (
    query_device_metrics,
    query_device_profile,
    search_fault_manual,
)
from app.mcp_gateway.tools.shutdown_notify import (
    dispatch_shutdown_notice,
    request_spare_parts_purchase,
)
from app.mcp_gateway.tools.ticket_ops import create_maintenance_ticket
from app.workers.tasks import enqueue_tool_execution

logger = get_logger(__name__)

# 全局策略引擎与 FastMCP 网关实例（默认挂载 ARQ 异步任务入队回调）
policy_engine = PolicyEngine(enqueue_callback=enqueue_tool_execution)
mcp = FastMCP(
    name="MCP-MemGate 工业设备运维权限网关",
    instructions=(
        "本网关对外暴露标准化工业设备运维工具，统一实施 JWT 认证、RBAC 工具动态裁剪、"
        "ZSET 限流、L1 幂等防重与 L2 高危人工审批拦截。"
    ),
)

# 注册三类工业运维业务工具
mcp.tool(name="query_device_profile")(query_device_profile)
mcp.tool(name="query_device_metrics")(query_device_metrics)
mcp.tool(name="search_fault_manual")(search_fault_manual)
mcp.tool(name="create_maintenance_ticket")(create_maintenance_ticket)
mcp.tool(name="dispatch_shutdown_notice")(dispatch_shutdown_notice)
mcp.tool(name="request_spare_parts_purchase")(request_spare_parts_purchase)

# 挂载权限、限流、分级拦截与审计中间件
mcp.add_middleware(PolicyMiddleware(policy_engine))


def create_mcp_http_app() -> Any:
    """构建无状态 Streamable HTTP ASGI 应用（支持按请求透传 JWT 与 trace_id）。"""
    return mcp.http_app(
        path="/mcp",
        transport="streamable-http",
        stateless_http=True,
    )


mcp_http_app = create_mcp_http_app()


def run_gateway() -> None:
    """以独立进程方式启动 FastMCP Streamable HTTP 网关服务。"""
    settings = get_settings()
    setup_logging(settings.log_level)
    logger.info(
        "正在启动 FastMCP Streamable HTTP 权限网关",
        extra={"extra_fields": {"host": settings.mcp_host, "port": settings.mcp_port}},
    )
    uvicorn.run(
        "app.mcp_gateway.server:mcp_http_app",
        host=settings.mcp_host,
        port=settings.mcp_port,
        reload=False,
    )


if __name__ == "__main__":
    run_gateway()
