"""ARQ 独立异步 Worker 启动入口与并发配置。

运行方式（Windows / Linux 通用，需先激活 .venv）：
    arq app.workers.arq_worker.WorkerSettings
"""

from __future__ import annotations

from typing import Any, ClassVar

from arq import cron

from app.config import get_settings
from app.infra.db import close_db
from app.infra.logging_conf import get_logger, setup_logging
from app.infra.redis_client import close_redis
from app.memory.mem0_adapter import close_mem0_adapter
from app.workers.tasks import (
    ARQ_QUEUE_NAME,
    build_arq_redis_settings,
    close_arq_pool,
    expire_pending_approvals_job,
    extract_memory_candidate_job,
    run_tool_execution_job,
)

logger = get_logger(__name__)


async def on_startup(ctx: dict[str, Any]) -> None:
    """ARQ Worker 启动钩子：初始化结构化 JSON 日志。"""
    _ = ctx
    settings = get_settings()
    setup_logging(settings.log_level)
    logger.info(
        "MCP-MemGate ARQ 异步 Worker 已启动",
        extra={"extra_fields": {"queue": ARQ_QUEUE_NAME, "env": settings.app_env}},
    )


async def on_shutdown(ctx: dict[str, Any]) -> None:
    """ARQ Worker 退出钩子：安全释放数据库、Redis 与 Mem0 连接池。"""
    _ = ctx
    await close_arq_pool()
    await close_redis()
    await close_db()
    close_mem0_adapter()
    logger.info("MCP-MemGate ARQ 异步 Worker 已安全关闭")


class WorkerSettings:
    """ARQ Worker 核心配置类。"""

    functions: ClassVar[list[Any]] = [
        run_tool_execution_job,
        extract_memory_candidate_job,
    ]
    cron_jobs: ClassVar[list[Any]] = [
        # 每分钟第 0 秒扫描一次超时的 L2 审批单
        cron(expire_pending_approvals_job, second=0),
    ]
    queue_name = ARQ_QUEUE_NAME
    redis_settings = build_arq_redis_settings()
    max_jobs = 10
    job_timeout = 120
    max_tries = 3
    retry_jobs = True
    keep_result = 3600
    on_startup = on_startup
    on_shutdown = on_shutdown
