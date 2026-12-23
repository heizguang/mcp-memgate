"""MCP-MemGate FastAPI 主应用入口：管理连接池生命周期、全链路追踪、业务路由与演示前端。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from app import __version__
from app.api.approvals import router as approvals_router
from app.api.audit import router as audit_router
from app.api.auth import router as auth_router
from app.api.chat import router as chat_router
from app.api.memories import router as memories_router
from app.config import PROJECT_ROOT, get_settings
from app.infra.db import close_db, ping_db
from app.infra.logging_conf import (
    bind_log_context,
    generate_trace_id,
    get_logger,
    reset_log_context,
    setup_logging,
)
from app.infra.redis_client import close_redis, ping_redis
from app.memory.mem0_adapter import close_mem0_adapter
from app.workers.tasks import close_arq_pool

logger = get_logger(__name__)
_FRONTEND_INDEX = PROJECT_ROOT / "frontend" / "index.html"


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """应用启停生命周期：初始化日志并在关闭时释放异步数据库、Redis、ARQ 与 Mem0 资源。"""
    settings = get_settings()
    setup_logging(settings.log_level)
    logger.info(
        "MCP-MemGate 应用启动完成",
        extra={"extra_fields": {"env": settings.app_env, "qdrant_mode": settings.qdrant_mode}},
    )
    try:
        yield
    finally:
        await close_arq_pool()
        await close_redis()
        await close_db()
        close_mem0_adapter()
        logger.info("MCP-MemGate 连接池与向量库资源已安全关闭")


app = FastAPI(
    title="MCP-MemGate 工业设备运维 Agent 平台",
    description="面向工业设备故障诊断与维修派单的持久化记忆与权限网关 Agent 平台",
    version=__version__,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def trace_context_middleware(request: Request, call_next):
    """为每个 HTTP 请求注入并透传全链路 trace_id。"""
    trace_id = request.headers.get("X-Trace-Id") or generate_trace_id()
    tokens = bind_log_context(trace_id=trace_id)
    try:
        response = await call_next(request)
        response.headers["X-Trace-Id"] = trace_id
        return response
    finally:
        reset_log_context(tokens)


# 注册业务路由
app.include_router(auth_router)
app.include_router(chat_router)
app.include_router(approvals_router)
app.include_router(memories_router)
app.include_router(audit_router)


@app.get("/", include_in_schema=False)
async def serve_console():
    """提供轻量中文单页工业运维演示控制台。"""
    if _FRONTEND_INDEX.exists():
        return FileResponse(_FRONTEND_INDEX)
    return JSONResponse({"message": "MCP-MemGate API 运行中，接口文档请访问 /docs"})


@app.get("/health", summary="系统基础健康检查")
async def health_check() -> dict[str, object]:
    """检查 FastAPI、MySQL 8.0 与 Redis 实时连通状态。"""
    mysql_ok = False
    redis_ok = False
    errors: dict[str, str] = {}

    try:
        mysql_ok = await ping_db()
    except Exception as exc:  # noqa: BLE001
        errors["mysql"] = str(exc)

    try:
        redis_ok = await ping_redis()
    except Exception as exc:  # noqa: BLE001
        errors["redis"] = str(exc)

    status = "ok" if (mysql_ok and redis_ok) else "degraded"
    return {
        "status": status,
        "version": __version__,
        "components": {
            "mysql": "up" if mysql_ok else "down",
            "redis": "up" if redis_ok else "down",
        },
        "errors": errors,
    }
