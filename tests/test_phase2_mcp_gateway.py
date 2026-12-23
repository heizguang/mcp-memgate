"""阶段二 FastMCP 权限网关端到端验收测试。

覆盖：
1. RBAC 按角色动态裁剪工具列表（viewer 不可见写与高危工具）；
2. 角色越权盲调拦截与不可变审计日志落库；
3. 严格多租户隔离（plant_a 无法读取或写入 plant_b 设备）；
4. L1_WRITE 并发幂等防重（唯一键约束 + Worker 二次幂等）；
5. L2_HIGH_RISK 停机通知/备件申购拦截落库 PENDING_APPROVAL + approval_requests；
6. ZSET 滑动窗口限流（429）；
7. 真实 Streamable HTTP + Bearer JWT 端到端联调（防伪造 X-Role / X-Tenant-Id 头）。
"""

from __future__ import annotations

import asyncio
import json
import socket
import uuid
from contextlib import asynccontextmanager

import pytest
import uvicorn
from fastmcp import Client
from fastmcp.exceptions import ToolError
from sqlalchemy import delete, func, select

from app.agent.mcp_client import MCPGatewayClient
from app.infra.db import close_db, db_transaction, get_session_factory
from app.infra.redis_client import close_redis, get_redis_client
from app.infra.security import create_access_token, hash_password, verify_password
from app.mcp_gateway.context import GatewayContext, use_gateway_context
from app.mcp_gateway.policy_engine import PolicyEngine, RateLimitExceededError
from app.mcp_gateway.server import create_mcp_http_app, mcp, policy_engine
from app.mcp_gateway.tools.ticket_ops import execute_create_maintenance_ticket
from app.models.orm import (
    ApprovalRequest,
    AuditLog,
    Device,
    MaintenanceTicket,
    McpToolPolicy,
    ToolExecution,
)
from app.models.schemas import UserRole


def _parse_tool_payload(call_result: object) -> dict:
    """从 FastMCP Client.call_tool 返回对象中提取结构化 JSON 字典。"""
    structured = getattr(call_result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    data = getattr(call_result, "data", None)
    if isinstance(data, dict):
        return data
    content = getattr(call_result, "content", None) or []
    for block in content:
        text = getattr(block, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"无法解析工具返回结果：{call_result!r}")


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@asynccontextmanager
async def _run_temp_mcp_http_server():
    """在当前进程内拉起临时 Streamable HTTP 网关并自动清理，用于真实 HTTP 联调测试。"""
    port = _pick_free_port()
    app = create_mcp_http_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started, "临时 FastMCP HTTP 网关未能在超时内启动"
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        await task


async def _cleanup_records(
    *,
    trace_ids: list[str],
    session_ids: list[str],
    rate_limit_users: list[tuple[str, str]] | None = None,
) -> None:
    """清理测试过程中写入 MySQL 的流水、审批、工单与审计记录及 Redis 限流键。"""
    async with db_transaction() as session:
        if session_ids:
            exec_ids = (
                (
                    await session.execute(
                        select(ToolExecution.execution_id).where(
                            ToolExecution.session_id.in_(session_ids)
                        )
                    )
                )
                .scalars()
                .all()
            )
            if exec_ids:
                await session.execute(
                    delete(MaintenanceTicket).where(MaintenanceTicket.execution_id.in_(exec_ids))
                )
                await session.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.execution_id.in_(exec_ids))
                )
            await session.execute(
                delete(ToolExecution).where(ToolExecution.session_id.in_(session_ids))
            )
        if trace_ids:
            await session.execute(delete(AuditLog).where(AuditLog.trace_id.in_(trace_ids)))
    if rate_limit_users:
        redis_client = get_redis_client()
        for tenant_id, user_id in rate_limit_users:
            keys = [k async for k in redis_client.scan_iter(f"memgate:rl:{tenant_id}:{user_id}:*")]
            if keys:
                await redis_client.delete(*keys)


def test_password_hash_and_verify() -> None:
    """验证密码哈希与常量时间比对工具。"""
    hashed = hash_password("operator123")
    assert verify_password("operator123", hashed) is True
    assert verify_password("wrong-pwd", hashed) is False


async def test_rbac_tool_filtering_and_deny_audit() -> None:
    """验收项 1 & 2：viewer 仅可见 L0 工具，盲调 L1/L2 被确定性拒绝并写入审计日志。"""
    trace_id = f"tr-p2-rbac-{uuid.uuid4().hex[:8]}"
    sess_id = f"sess-p2-rbac-{uuid.uuid4().hex[:8]}"
    policy_engine.invalidate_cache()

    viewer_ctx = GatewayContext(
        tenant_id="plant_a",
        user_id="u_viewer_a",
        username="巡检员小王",
        role=UserRole.VIEWER,
        trace_id=trace_id,
        session_id=sess_id,
    )
    operator_ctx = GatewayContext(
        tenant_id="plant_a",
        user_id="u_operator_a",
        username="维修工老李",
        role=UserRole.OPERATOR,
        trace_id=trace_id,
        session_id=sess_id,
    )

    try:
        async with Client(mcp) as client:
            # 1. viewer 只能看到 3 个 L0_READ 工具
            with use_gateway_context(viewer_ctx):
                viewer_tools = {t.name for t in await client.list_tools()}
            assert viewer_tools == {
                "query_device_profile",
                "query_device_metrics",
                "search_fault_manual",
            }

            # 2. operator 可看到全部 6 个工具
            with use_gateway_context(operator_ctx):
                operator_tools = {t.name for t in await client.list_tools()}
            assert len(operator_tools) == 6
            assert "create_maintenance_ticket" in operator_tools
            assert "dispatch_shutdown_notice" in operator_tools

            # 3. viewer 越权盲调 L1 派单与 L2 停机通知必须被拒绝
            with use_gateway_context(viewer_ctx), pytest.raises(ToolError, match="权限拒绝"):
                await client.call_tool(
                    "create_maintenance_ticket",
                    {"device_code": "CELL-03", "fault_summary": "越权测试工单"},
                )

            with use_gateway_context(viewer_ctx), pytest.raises(ToolError, match="权限拒绝"):
                await client.call_tool(
                    "dispatch_shutdown_notice",
                    {"device_code": "CELL-03", "reason": "越权停机测试"},
                )

        # 4. 校验不可变审计表已落库 2 条 DENY 记录
        factory = get_session_factory()
        async with factory() as session:
            audits = (
                (
                    await session.execute(
                        select(AuditLog).where(
                            AuditLog.trace_id == trace_id,
                            AuditLog.decision == "DENY",
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(audits) == 2
        assert {a.target for a in audits} == {
            "create_maintenance_ticket",
            "dispatch_shutdown_notice",
        }
    finally:
        await _cleanup_records(trace_ids=[trace_id], session_ids=[sess_id])
        await close_redis()
        await close_db()


async def test_l0_read_and_cross_tenant_isolation() -> None:
    """验收项 3：L0 只读查询正常返回，且严格隔离 plant_a 与 plant_b 租户数据。"""
    trace_id = f"tr-p2-l0-{uuid.uuid4().hex[:8]}"
    sess_id = f"sess-p2-l0-{uuid.uuid4().hex[:8]}"
    test_user_id = f"u_op_l0_{uuid.uuid4().hex[:6]}"

    ctx_a = GatewayContext(
        tenant_id="plant_a",
        user_id=test_user_id,
        username="维修工老李",
        role=UserRole.OPERATOR,
        trace_id=trace_id,
        session_id=sess_id,
    )

    try:
        async with Client(mcp) as client:
            with use_gateway_context(ctx_a):
                # 1. 查询本厂区设备台账与指标
                profile = _parse_tool_payload(
                    await client.call_tool("query_device_profile", {"device_code": "CELL-03"})
                )
                assert profile["found"] is True
                assert profile["devices"][0]["device_name"] == "3号铝电解槽"

                metrics = _parse_tool_payload(
                    await client.call_tool(
                        "query_device_metrics",
                        {"device_code": "CELL-03", "alarm_only": True, "limit": 5},
                    )
                )
                assert metrics["found"] is True
                assert metrics["device_code"] == "CELL-03"
                assert metrics["count"] >= 1

                # 2. 检索标准故障手册
                manual = _parse_tool_payload(
                    await client.call_tool("search_fault_manual", {"alarm_code": "E-CURR-01"})
                )
                assert manual["found"] is True
                assert manual["manuals"][0]["alarm_code"] == "E-CURR-01"

                # 3. 跨厂区读取 plant_b 的 CELL-B01 必须返回未找到（零泄露）
                cross_read = _parse_tool_payload(
                    await client.call_tool("query_device_profile", {"device_code": "CELL-B01"})
                )
                assert cross_read["found"] is False
                assert cross_read["count"] == 0

                # 4. 跨厂区向 plant_b 设备创建工单必须被确定性拒绝
                with pytest.raises(ToolError, match="跨厂区写操作"):
                    await client.call_tool(
                        "create_maintenance_ticket",
                        {"device_code": "CELL-B01", "fault_summary": "跨厂区越权派单"},
                    )
    finally:
        await _cleanup_records(
            trace_ids=[trace_id],
            session_ids=[sess_id],
            rate_limit_users=[("plant_a", test_user_id)],
        )
        await close_redis()
        await close_db()


async def test_l1_idempotency_and_worker_executor() -> None:
    """验收项 4：L1 并发重复提交只产生 1 条 QUEUED 流水，Worker 重复执行只建 1 张工单。"""
    trace_id = f"tr-p2-l1-{uuid.uuid4().hex[:8]}"
    sess_id = f"sess-p2-l1-{uuid.uuid4().hex[:8]}"
    test_user_id = f"u_op_idem_{uuid.uuid4().hex[:6]}"
    enqueued_jobs: list[tuple[str, str, str]] = []

    async def _mock_enqueue(exec_id: str, tool_name: str, tr_id: str) -> None:
        enqueued_jobs.append((exec_id, tool_name, tr_id))

    prev_cb = policy_engine._enqueue_callback
    policy_engine.set_enqueue_callback(_mock_enqueue)
    ctx = GatewayContext(
        tenant_id="plant_a",
        user_id=test_user_id,
        username="维修工老李",
        role=UserRole.OPERATOR,
        trace_id=trace_id,
        session_id=sess_id,
        turn_index=1,
    )
    args = {
        "device_code": "CELL-03",
        "fault_summary": "3号电解槽电流抖动告警 E-CURR-01",
        "root_cause": "疑似直流接触器触点烧蚀",
        "priority": "HIGH",
    }

    try:
        async with Client(mcp) as client:

            async def _submit_once() -> dict:
                with use_gateway_context(ctx):
                    res = await client.call_tool("create_maintenance_ticket", args)
                    return _parse_tool_payload(res)

            # 10 并发重复提交相同派单请求
            results = await asyncio.gather(*[_submit_once() for _ in range(10)])

        exec_ids = {r["execution_id"] for r in results}
        assert len(exec_ids) == 1
        assert sum(1 for r in results if r["replayed"] is False) == 1
        assert sum(1 for r in results if r["replayed"] is True) == 9
        assert len(enqueued_jobs) == 1

        only_exec_id = next(iter(exec_ids))
        factory = get_session_factory()
        async with factory() as session:
            exec_cnt = await session.scalar(
                select(func.count())
                .select_from(ToolExecution)
                .where(ToolExecution.session_id == sess_id)
            )
        assert exec_cnt == 1

        # 模拟 ARQ Worker 重试执行同一 execution_id 两次：仅建 1 张维修工单
        first_ticket = await execute_create_maintenance_ticket(
            tenant_id="plant_a",
            user_id=test_user_id,
            execution_id=only_exec_id,
            args=args,
        )
        second_ticket = await execute_create_maintenance_ticket(
            tenant_id="plant_a",
            user_id=test_user_id,
            execution_id=only_exec_id,
            args=args,
        )
        assert first_ticket["idempotent_reused"] is False
        assert second_ticket["idempotent_reused"] is True
        assert first_ticket["ticket_no"] == second_ticket["ticket_no"]
    finally:
        policy_engine.set_enqueue_callback(prev_cb)
        await get_redis_client().delete(f"memgate:rl:plant_a:{test_user_id}:create_maintenance_ticket")
        await _cleanup_records(trace_ids=[trace_id], session_ids=[sess_id])
        await close_redis()
        await close_db()


async def test_l2_high_risk_suspends_for_human_approval() -> None:
    """验收项 5：L2 停机通知与大额采购强制拦截落库 PENDING_APPROVAL + approval_requests。"""
    trace_id = f"tr-p2-l2-{uuid.uuid4().hex[:8]}"
    sess_id = f"sess-p2-l2-{uuid.uuid4().hex[:8]}"
    ctx = GatewayContext(
        tenant_id="plant_a",
        user_id="u_operator_a",
        username="维修工老李",
        role=UserRole.OPERATOR,
        trace_id=trace_id,
        session_id=sess_id,
        turn_index=2,
    )

    try:
        async with Client(mcp) as client:
            with use_gateway_context(ctx):
                shutdown_res = _parse_tool_payload(
                    await client.call_tool(
                        "dispatch_shutdown_notice",
                        {
                            "device_code": "CELL-03",
                            "reason": "直流接触器主触点烧蚀需停槽更换",
                            "estimated_hours": 3.5,
                        },
                    )
                )
                purchase_res = _parse_tool_payload(
                    await client.call_tool(
                        "request_spare_parts_purchase",
                        {
                            "device_code": "MOTOR-02",
                            "part_name": "SKF-6318 驱动端高温轴承",
                            "quantity": 4,
                            "estimated_cost_cny": 18500.0,
                            "urgency_reason": "轴承温升达96℃需紧急备货更换",
                        },
                    )
                )

        assert shutdown_res["status"] == "PENDING_APPROVAL"
        assert shutdown_res["requires_approval"] is True
        assert shutdown_res["approval_id"].startswith("appr-")
        assert "CELL-03" in shutdown_res["risk_summary"]

        assert purchase_res["status"] == "PENDING_APPROVAL"
        assert purchase_res["requires_approval"] is True

        # 核验数据库状态：审批单落库 PENDING，审计表 REQUIRE_APPROVAL，设备未被擅自停机
        factory = get_session_factory()
        async with factory() as session:
            appr = await session.scalar(
                select(ApprovalRequest).where(
                    ApprovalRequest.approval_id == shutdown_res["approval_id"]
                )
            )
            device = await session.scalar(
                select(Device).where(Device.tenant_id == "plant_a", Device.device_code == "CELL-03")
            )
            audit_cnt = await session.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(
                    AuditLog.trace_id == trace_id,
                    AuditLog.decision == "REQUIRE_APPROVAL",
                )
            )
        assert appr is not None and appr.status == "PENDING"
        assert device is not None and device.status == "WARNING"
        assert audit_cnt == 2
    finally:
        await _cleanup_records(trace_ids=[trace_id], session_ids=[sess_id])
        await close_redis()
        await close_db()


async def test_sliding_window_rate_limit_blocks_excess_calls() -> None:
    """验收项 6：超过分钟级限流阈值时触发 RateLimitExceededError(429) 并写入审计表。"""
    trace_id = f"tr-p2-rl-{uuid.uuid4().hex[:8]}"
    engine = PolicyEngine()
    # 使用临时只读策略对象将限流阈值设为 2 次/分以验证确定性拦截
    engine._policies_cache = {
        "query_device_profile": McpToolPolicy(
            tool_name="query_device_profile",
            description="限流测试",
            risk_level="L0_READ",
            allowed_roles=["viewer", "operator", "admin"],
            rate_limit_per_min=2,
            timeout_sec=10,
            require_idempotency=0,
            enabled=1,
        )
    }
    engine._cache_loaded_at = 9e12

    ctx = GatewayContext(
        tenant_id="plant_a",
        user_id=f"u_rl_{uuid.uuid4().hex[:6]}",
        username="限流测试员",
        role=UserRole.VIEWER,
        trace_id=trace_id,
        session_id="sess-rl",
    )
    try:
        await engine.authorize_call(ctx, "query_device_profile", {})
        await engine.authorize_call(ctx, "query_device_profile", {})
        with pytest.raises(RateLimitExceededError, match="429"):
            await engine.authorize_call(ctx, "query_device_profile", {})
    finally:
        await _cleanup_records(trace_ids=[trace_id], session_ids=[])
        await close_redis()
        await close_db()


async def test_streamable_http_jwt_and_header_spoofing_protection() -> None:
    """验收项 7：真实 Streamable HTTP + Bearer JWT 联调，伪造 X-Role / X-Tenant-Id 无效。"""
    trace_id = f"tr-p2-http-{uuid.uuid4().hex[:8]}"
    sess_id = f"sess-p2-http-{uuid.uuid4().hex[:8]}"

    viewer_jwt = create_access_token(
        tenant_id="plant_a",
        user_id="u_viewer_a",
        username="巡检员小王",
        role=UserRole.VIEWER,
    )
    operator_jwt = create_access_token(
        tenant_id="plant_a",
        user_id="u_operator_a",
        username="维修工老李",
        role=UserRole.OPERATOR,
    )

    try:
        async with _run_temp_mcp_http_server() as mcp_url:
            # 1. 携带 viewer JWT 但恶意伪造 X-Role: admin 与 X-Tenant-Id: plant_b
            spoofed_client = MCPGatewayClient(
                access_token=viewer_jwt,
                trace_id=trace_id,
                session_id=sess_id,
                mcp_url=mcp_url,
                extra_headers={"X-Role": "admin", "X-Tenant-Id": "plant_b"},
            )
            tools = {t.name for t in await spoofed_client.list_tools()}
            assert tools == {
                "query_device_profile",
                "query_device_metrics",
                "search_fault_manual",
            }
            # 无法越权读 plant_b 设备
            res = await spoofed_client.call_tool("query_device_profile", {"device_code": "CELL-B01"})
            assert res["found"] is False

            # 2. 合法 operator JWT 通过 Streamable HTTP 获取 OpenAI tools 并调用 L2 触发审批
            op_client = MCPGatewayClient(
                access_token=operator_jwt,
                trace_id=trace_id,
                session_id=sess_id,
                mcp_url=mcp_url,
            )
            openai_tools = await op_client.list_tools_openai_schema()
            assert len(openai_tools) == 6
            l2_res = await op_client.call_tool(
                "dispatch_shutdown_notice",
                {"device_code": "CELL-03", "reason": "HTTP联调高危审批测试"},
                turn_index=3,
            )
            assert l2_res["status"] == "PENDING_APPROVAL"
            assert l2_res["requires_approval"] is True
    finally:
        await _cleanup_records(trace_ids=[trace_id], session_ids=[sess_id])
        await close_redis()
        await close_db()
