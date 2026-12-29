"""MCP-MemGate FastAPI 纯 API 后端主入口（前后端分离架构）。

前端 Vue 3 SPA 由 Vite 开发服务器（本地开发）或 Nginx（Linux 生产）独立托管，
后端仅对外暴露 REST API、SSE 流式接口与 OpenAPI/Swagger 文档。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import __version__
from app.agent.llm_client import close_llm_http_client
from app.api.approvals import router as approvals_router
from app.api.audit import router as audit_router
from app.api.auth import router as auth_router
from app.api.chat import router as chat_router
from app.api.devices import router as devices_router
from app.api.memories import router as memories_router
from app.config import get_settings
from app.infra.db import close_db, ping_db
from app.infra.logging_conf import (
    bind_log_context,
    generate_trace_id,
    get_logger,
    reset_log_context,
    setup_logging,
    trace_id_var,
)
from app.infra.redis_client import close_redis, ping_redis
from app.memory.mem0_adapter import close_mem0_adapter
from app.workers.tasks import close_arq_pool

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """应用启停生命周期：初始化日志、预热数据库与 Redis 连接池并在关闭时安全释放资源。"""
    settings = get_settings()
    setup_logging(settings.log_level)
    # 启动预热连接池，消除首次登录冷启动慢响应
    try:
        await ping_db()
        await ping_redis()
    except Exception as exc:  # noqa: BLE001
        logger.warning("启动连接池预热出现非致命异常", extra={"extra_fields": {"error": str(exc)}})
    logger.info(
        "MCP-MemGate 纯 API 后端启动完成",
        extra={"extra_fields": {"env": settings.app_env, "qdrant_mode": settings.qdrant_mode}},
    )
    try:
        yield
    finally:
        await close_llm_http_client()
        await close_arq_pool()
        await close_redis()
        await close_db()
        close_mem0_adapter()
        logger.info("MCP-MemGate 连接池与向量库资源已安全关闭")


_boot_settings = get_settings()
_cors_origins = [
    o.strip() for o in _boot_settings.cors_allow_origins.split(",") if o.strip()
] or ["*"]

app = FastAPI(
    title="MCP-MemGate 工业设备运维 Agent 平台 API",
    description="面向工业设备故障诊断与维修派单的持久化记忆与权限网关 Agent 平台（前后端分离纯 API 服务）",
    version=__version__,
    docs_url="/docs" if _boot_settings.enable_docs else None,
    redoc_url="/redoc" if _boot_settings.enable_docs else None,
    openapi_url="/openapi.json" if _boot_settings.enable_docs else None,
    lifespan=lifespan,
)

# 支持前后端分离独立部署，CORS 允许源可通过 .env CORS_ALLOW_ORIGINS 收紧白名单
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Trace-Id", "X-Response-Time-Ms"],
)


@app.middleware("http")
async def trace_context_middleware(request: Request, call_next):
    """为每个 HTTP 请求注入并透传全链路 trace_id 与接口响应耗时。"""
    trace_id = request.headers.get("X-Trace-Id") or generate_trace_id()
    tokens = bind_log_context(trace_id=trace_id)
    started = time.perf_counter()
    try:
        response = await call_next(request)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        response.headers["X-Trace-Id"] = trace_id
        response.headers["X-Response-Time-Ms"] = str(elapsed_ms)
        return response
    finally:
        reset_log_context(tokens)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """捕获未预期的服务端异常，记录带 trace_id 的结构化日志并返回统一脱敏 JSON 响应。"""
    trace_id = trace_id_var.get()
    if not trace_id or trace_id == "-":
        trace_id = request.headers.get("X-Trace-Id") or generate_trace_id()
    logger.exception(
        "未捕获的服务端运行异常",
        extra={
            "extra_fields": {
                "path": str(request.url.path),
                "method": request.method,
                "error_type": type(exc).__name__,
            }
        },
    )
    return JSONResponse(
        status_code=500,
        content={
            "detail": "服务端内部处理异常，请携带 trace_id 联系运维排查运行日志",
            "trace_id": trace_id,
        },
        headers={"X-Trace-Id": trace_id},
    )


# 注册全部业务 API 路由
app.include_router(auth_router)
app.include_router(devices_router)
app.include_router(chat_router)
app.include_router(approvals_router)
app.include_router(memories_router)
app.include_router(audit_router)


@app.get("/", summary="后端 API 服务元信息")
async def api_root() -> dict[str, object]:
    """返回前后端分离架构的 API 服务基础描述与文档入口。"""
    return {
        "service": "MCP-MemGate 工业设备运维 Agent 平台 API",
        "version": __version__,
        "mode": "frontend-backend-separated",
        "docs": "/docs",
        "health": "/health",
    }


async def _probe_mcp_gateway() -> bool:
    """轻量级异步 TCP 探活，检查 FastMCP 权限网关监听端口是否就绪。"""
    parsed = urlparse(get_settings().mcp_server_url)
    host = parsed.hostname or get_settings().mcp_host
    port = parsed.port or get_settings().mcp_port
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=0.6)
        writer.close()
        await writer.wait_closed()
        return True
    except Exception:  # noqa: BLE001
        return False


async def _timed_probe(
    coro: Awaitable[bool],
    *,
    timeout_seconds: float = 1.5,
) -> tuple[bool, float, str | None]:
    """执行带超时保护的单组件探活，返回 (是否健康, 耗时毫秒, 错误信息)。"""
    started = time.perf_counter()
    try:
        ok = bool(await asyncio.wait_for(coro, timeout=timeout_seconds))
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        return ok, elapsed_ms, None
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        return False, elapsed_ms, str(exc) or type(exc).__name__


@app.get("/health", summary="系统基础健康检查")
async def health_check() -> dict[str, object]:
    """并发探测 MySQL 8.0、Redis 与 FastMCP 权限网关连通状态及分项响应耗时。"""
    (mysql_ok, mysql_ms, mysql_err), (redis_ok, redis_ms, redis_err), (mcp_ok, mcp_ms, _) = (
        await asyncio.gather(
            _timed_probe(ping_db(), timeout_seconds=1.5),
            _timed_probe(ping_redis(), timeout_seconds=1.5),
            _timed_probe(_probe_mcp_gateway(), timeout_seconds=0.8),
        )
    )

    errors: dict[str, str] = {}
    if mysql_err:
        errors["mysql"] = mysql_err
    if redis_err:
        errors["redis"] = redis_err

    status = "ok" if (mysql_ok and redis_ok) else "degraded"
    return {
        "status": status,
        "version": __version__,
        "components": {
            "mysql": "up" if mysql_ok else "down",
            "redis": "up" if redis_ok else "down",
        },
        "mcp_gateway": "up" if mcp_ok else "down",
        "latencies_ms": {
            "mysql": mysql_ms,
            "redis": redis_ms,
            "mcp_gateway": mcp_ms,
        },
        "errors": errors,
    }
