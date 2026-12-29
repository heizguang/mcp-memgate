"""阶段一基础设施单元测试：配置中心、ORM 九表结构、JSON 日志与 Redis 并发原语。"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from pathlib import Path

import httpx
from sqlalchemy import func, select

from app.config import get_settings
from app.infra.db import close_db, get_session_factory, ping_db
from app.infra.logging_conf import (
    JsonLogFormatter,
    bind_log_context,
    generate_trace_id,
    reset_log_context,
)
from app.infra.redis_client import (
    SessionLock,
    ShortTermSessionStore,
    SlidingWindowRateLimiter,
    close_redis,
    ping_redis,
)
from app.main import app
from app.models.orm import Base, Device, DeviceMetric, McpToolPolicy, User
from scripts.seed_industrial_data import generate_colloquial_dataset


def test_orm_contains_all_nine_tables() -> None:
    """确认 ORM 完整覆盖 6 张治理底座表 + 3 张工业运维业务表。"""
    expected = {
        "users",
        "mcp_tool_policies",
        "tool_executions",
        "approval_requests",
        "memory_candidates",
        "audit_logs",
        "devices",
        "device_metrics",
        "maintenance_tickets",
    }
    assert set(Base.metadata.tables.keys()) == expected


def test_json_log_formatter_includes_trace_context() -> None:
    """确认结构化日志器能透传 trace_id / tenant_id / user_id 并正确输出中文。"""
    trace_id = generate_trace_id()
    tokens = bind_log_context(trace_id=trace_id, tenant_id="plant_a", user_id="u_operator_a")
    try:
        formatter = JsonLogFormatter()
        record = logging.LogRecord(
            name="test.logger",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="测试工业设备告警审计日志",
            args=(),
            exc_info=None,
        )
        raw = formatter.format(record)
        payload = json.loads(raw)
        assert payload["trace_id"] == trace_id
        assert payload["tenant_id"] == "plant_a"
        assert payload["user_id"] == "u_operator_a"
        assert payload["message"] == "测试工业设备告警审计日志"
    finally:
        reset_log_context(tokens)


def test_settings_mysql_url_and_qdrant_path() -> None:
    """确认配置中心生成的异步 MySQL URL 与 Qdrant 路径格式正确。"""
    settings = get_settings()
    assert settings.mysql_async_url.startswith("mysql+aiomysql://")
    assert settings.qdrant_resolved_local_path.is_absolute()


def test_generate_colloquial_dataset_200(tmp_path: Path) -> None:
    """确认口语化维修样本生成器产出 160 条正常记录 + 40 条多变体敏感信息对抗记录。"""
    out = tmp_path / "colloquial_200.jsonl"
    count = generate_colloquial_dataset(out)
    assert count == 200
    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 200
    assert sum(1 for item in lines if item["contains_pii"]) == 40
    assert sum(1 for item in lines if not item["contains_pii"]) == 160


async def test_redis_lock_rate_limiter_and_session_store() -> None:
    """验证本地 Redis 连通性、Lua 防重入锁、ZSET 滑动窗口限流与短期会话滑窗。"""
    try:
        assert await ping_redis() is True

        # 1. 分布式锁防重入校验
        sess_id = f"pytest-{uuid.uuid4().hex[:8]}"
        lock1 = SessionLock(sess_id, ttl_seconds=10)
        lock2 = SessionLock(sess_id, ttl_seconds=10)
        assert await lock1.acquire() is True
        assert await lock2.acquire() is False
        # 锁2 不能误释放锁1
        assert await lock2.release() is False
        assert await lock1.release() is True
        # 释放后锁2 可以重新获取
        assert await lock2.acquire() is True
        assert await lock2.release() is True

        # 2. ZSET 滑动窗口限流校验
        limiter = SlidingWindowRateLimiter()
        tool = f"test_tool_{uuid.uuid4().hex[:6]}"
        for i in range(1, 4):
            allowed, cnt = await limiter.check_and_record(
                tenant_id="plant_a",
                user_id="u_test",
                tool_name=tool,
                limit_per_min=3,
            )
            assert allowed is True
            assert cnt == i
        allowed_4th, cnt_4th = await limiter.check_and_record(
            tenant_id="plant_a",
            user_id="u_test",
            tool_name=tool,
            limit_per_min=3,
        )
        assert allowed_4th is False
        assert cnt_4th == 3

        # 3. 短期会话滑窗存储与裁剪
        store = ShortTermSessionStore()
        await store.clear("plant_a", sess_id)
        msgs = [{"role": "user", "content": f"第{i}轮问题"} for i in range(25)]
        await store.append_messages("plant_a", sess_id, msgs)
        recent = await store.get_recent_messages("plant_a", sess_id)
        assert len(recent) == 20
        assert recent[0]["content"] == "第5轮问题"
        assert recent[-1]["content"] == "第24轮问题"
        await store.clear("plant_a", sess_id)
    finally:
        await close_redis()


async def test_session_lock_watchdog_auto_renews_and_stops_on_release() -> None:
    """验证分布式锁看门狗在短 TTL 场景下自动续期保活，非持有者不可误续，释放时安全回收任务。"""
    sess_id = f"pytest-wd-{uuid.uuid4().hex[:8]}"
    lock1 = SessionLock(sess_id, ttl_seconds=2)
    lock2 = SessionLock(sess_id, ttl_seconds=2)
    try:
        assert await lock1.acquire() is True
        lock1.start_watchdog(interval_seconds=0.6)

        # 超过初始 2 秒 TTL 后仍应由看门狗续期保活
        await asyncio.sleep(2.4)
        assert await lock2.acquire() is False
        assert await lock2.extend() is False

        assert await lock1.release() is True
        assert lock1._watchdog_task is None
        assert await lock2.acquire() is True
        assert await lock2.release() is True
    finally:
        await lock1.release()
        await lock2.release()
        await close_redis()


async def test_mysql_seed_data_and_health_endpoint() -> None:
    """验证 MySQL 种子数据完整入库且 FastAPI /health 返回 MySQL + Redis 双通。"""
    try:
        assert await ping_db() is True

        factory = get_session_factory()
        async with factory() as session:
            policy_cnt = await session.scalar(select(func.count()).select_from(McpToolPolicy))
            user_cnt = await session.scalar(select(func.count()).select_from(User))
            device_cnt = await session.scalar(select(func.count()).select_from(Device))
            metric_cnt = await session.scalar(select(func.count()).select_from(DeviceMetric))

        assert policy_cnt == 6
        assert user_cnt == 6
        assert device_cnt == 20
        assert metric_cnt is not None and metric_cnt >= 500

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/health")

        assert resp.status_code == 200
        assert resp.headers.get("X-Trace-Id", "").startswith("tr-")
        body = resp.json()
        assert body["status"] == "ok"
        assert body["components"] == {"mysql": "up", "redis": "up"}
        assert set(body["latencies_ms"].keys()) == {"mysql", "redis", "mcp_gateway"}
        assert all(isinstance(v, (int, float)) and v >= 0 for v in body["latencies_ms"].values())
    finally:
        await close_redis()
        await close_db()
