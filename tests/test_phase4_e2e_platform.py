"""阶段四 Agent 编排、全套业务 API、审批恢复与单页演示端端到端验收测试。

覆盖完整业务闭环：
提问 → 查实时指标与标准手册 → 触发 L2 高危审批挂起 → 越权自批被 403 拦截 →
车间主管批准 → ARQ Worker 恢复执行 → 记忆抽取暂存与确认写入 Mem0 → trace_id 审计回放。
"""

from __future__ import annotations

import asyncio
import json
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
import uvicorn
from arq.worker import Worker
from sqlalchemy import delete, select, update

from app.agent.context_builder import build_agent_context
from app.agent.llm_client import AsyncLLMClient, LLMResponse, ToolCallSpec
from app.agent.loop import IndustrialAgentLoop
from app.agent.mcp_client import MCPGatewayClient
from app.api import chat as chat_api
from app.api import memories as memories_api
from app.infra.db import close_db, db_transaction, get_session_factory
from app.infra.redis_client import SessionLock, ShortTermSessionStore, close_redis, get_redis_client
from app.main import app
from app.mcp_gateway.server import create_mcp_http_app
from app.memory.mem0_adapter import Mem0Adapter
from app.memory.staging_service import MemoryStagingService
from app.models.orm import (
    ApprovalRequest,
    AuditLog,
    Device,
    MaintenanceTicket,
    MemoryCandidate,
    ToolExecution,
)
from app.models.schemas import UserContext, UserRole
from app.workers.tasks import (
    ARQ_QUEUE_NAME,
    build_arq_redis_settings,
    close_arq_pool,
    extract_memory_candidate_job,
    run_tool_execution_job,
)


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@asynccontextmanager
async def _temp_mcp_gateway():
    """启动临时本地 Streamable HTTP FastMCP 网关供阶段四端到端联调。"""
    port = _pick_free_port()
    mcp_app = create_mcp_http_app()
    server = uvicorn.Server(uvicorn.Config(mcp_app, host="127.0.0.1", port=port, log_level="error"))
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        await task


class _ScriptedLLMClient(AsyncLLMClient):
    """可控多轮 ReAct 脚本化模拟大模型：先查指标与手册，再触发 L2 停机通知，最后输出中文总结。"""

    def __init__(self) -> None:
        super().__init__(base_url="http://mock", api_key="mock", default_model="mock-llm")
        self._round = 0

    async def stream_chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.2,
        max_tokens: int = 2048,
    ) -> AsyncIterator[dict[str, Any]]:
        _ = (messages, model, tools, temperature, max_tokens)
        self._round += 1
        if self._round == 1:
            yield {"type": "thinking", "delta": "先查询 CELL-03 实时告警指标并检索标准手册 E-CURR-01。"}
            yield {
                "type": "final",
                "response": LLMResponse(
                    reasoning_content="先查询 CELL-03 实时告警指标并检索标准手册 E-CURR-01。",
                    tool_calls=[
                        ToolCallSpec(
                            id="call_1",
                            name="query_device_metrics",
                            arguments={"device_code": "CELL-03", "alarm_only": True, "limit": 3},
                            raw_arguments='{"device_code":"CELL-03","alarm_only":true,"limit":3}',
                        ),
                        ToolCallSpec(
                            id="call_2",
                            name="search_fault_manual",
                            arguments={"alarm_code": "E-CURR-01"},
                            raw_arguments='{"alarm_code":"E-CURR-01"}',
                        ),
                    ],
                    prompt_tokens=120,
                    completion_tokens=45,
                    total_tokens=165,
                ),
            }
            return

        if self._round == 2:
            yield {"type": "thinking", "delta": "检测到 E-CURR-01 高危故障，需发起 CELL-03 停机检修通知。"}
            yield {
                "type": "final",
                "response": LLMResponse(
                    reasoning_content="检测到 E-CURR-01 高危故障，需发起 CELL-03 停机检修通知。",
                    tool_calls=[
                        ToolCallSpec(
                            id="call_3",
                            name="dispatch_shutdown_notice",
                            arguments={
                                "device_code": "CELL-03",
                                "reason": "E-CURR-01 电流剧烈抖动，接触器烧蚀需停机检修",
                                "estimated_hours": 3.0,
                            },
                            raw_arguments='{"device_code":"CELL-03","reason":"E-CURR-01 电流剧烈抖动，接触器烧蚀需停机检修","estimated_hours":3.0}',
                        )
                    ],
                    prompt_tokens=240,
                    completion_tokens=40,
                    total_tokens=280,
                ),
            }
            return

        answer = (
            "已完成 CELL-03 实时指标与 E-CURR-01 标准故障手册排查："
            "停机检修通知属于 L2 高危操作，已被权限网关拦截并生成人工审批单，请等待车间主管审批。"
        )
        yield {"type": "token", "delta": answer}
        yield {
            "type": "final",
            "response": LLMResponse(
                content=answer,
                prompt_tokens=300,
                completion_tokens=60,
                total_tokens=360,
            ),
        }


class _MemoryStubMem0(Mem0Adapter):
    """阶段四离线测试用内存 Mem0 存根，避免无外网时阻塞。"""

    def __init__(self) -> None:
        super().__init__(memory_instance=object())
        self.items: list[dict[str, Any]] = []

    async def add_confirmed_memory(
        self,
        *,
        tenant_id: str,
        user_id: str,
        content: str,
        device_code: str | None = None,
        category: str = "fault_exp",
        candidate_id: str | None = None,
    ) -> str:
        mem_id = f"mem0-p4-{uuid.uuid4().hex[:8]}"
        self.items.append(
            {
                "id": mem_id,
                "memory": content,
                "score": 0.92,
                "device_code": device_code,
                "category": category,
                "metadata": {"tenant_id": tenant_id, "raw_user_id": user_id},
            }
        )
        return mem_id

    async def search_memories(
        self,
        *,
        tenant_id: str,
        user_id: str,
        query: str,
        device_code: str | None = None,
        top_k: int | None = None,
        threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        _ = (query, device_code, top_k, threshold)
        return [
            item
            for item in self.items
            if item["metadata"]["tenant_id"] == tenant_id
            and item["metadata"]["raw_user_id"] == user_id
        ]

    async def delete_memory(self, memory_id: str) -> bool:
        self.items = [i for i in self.items if i["id"] != memory_id]
        return True


def _parse_sse_events(raw_body: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in raw_body.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
    return events


def test_context_builder_token_budget_and_memory_injection() -> None:
    """验证 ContextBuilder 严格受 Token 预算约束，优先保留长期记忆与最新对话轮次。"""
    user = UserContext(
        tenant_id="plant_a",
        user_id="u_operator_a",
        username="维修工老李",
        role=UserRole.OPERATOR,
        trace_id="tr-ctx-01",
    )
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"历史轮次{i}：" + "测试工业排障记录" * 20} for i in range(20)]
    memories = [
        {"memory": "设备编号: CELL-03 | 故障现象: 电流抖动 | 根因分类: 接触器烧蚀 | 处理措施: 更换接触器", "score": 0.89}
    ]
    built = build_agent_context(
        user=user,
        user_message="请帮我检查 CELL-03 为什么电流波动",
        device_code="CELL-03",
        long_term_memories=memories,
        short_term_history=history,
        token_budget=900,
    )
    assert built.memory_count == 1
    assert built.dropped_history_count > 0
    assert built.estimated_tokens <= 950
    assert "接触器烧蚀" in built.messages[0]["content"]
    assert built.messages[-1]["content"] == "请帮我检查 CELL-03 为什么电流波动"


async def test_auth_login_me_and_console_page() -> None:
    """验证前后端分离 API 根入口、设备与总览租户隔离接口、多租户登录签发 JWT 与 /me 接口。"""
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            home = await client.get("/")
            assert home.status_code == 200
            home_json = home.json()
            assert "MCP-MemGate" in home_json["service"]
            assert home_json["mode"] == "frontend-backend-separated"

            accounts = await client.get("/api/v1/auth/demo-accounts")
            assert accounts.status_code == 200
            assert len(accounts.json()["accounts"]) >= 6

            bad = await client.post(
                "/api/v1/auth/login",
                json={"tenant_id": "plant_a", "account": "u_operator_a", "password": "wrong"},
            )
            assert bad.status_code == 401

            ok = await client.post(
                "/api/v1/auth/login",
                json={"tenant_id": "plant_a", "account": "u_operator_a", "password": "operator123"},
            )
            assert ok.status_code == 200
            token = ok.json()["access_token"]
            auth = {"Authorization": f"Bearer {token}"}

            me = await client.get("/api/v1/auth/me", headers=auth)
            assert me.status_code == 200
            assert me.json()["tenant_id"] == "plant_a"
            assert me.json()["role"] == "operator"

            # 验证新增前后端分离看板接口（严格租户隔离 + 条件聚合字段 + 耗时响应头）
            overview = await client.get("/api/v1/overview", headers=auth)
            assert overview.status_code == 200
            assert "X-Response-Time-Ms" in overview.headers
            assert overview.json()["tenant_id"] == "plant_a"
            assert overview.json()["device_total"] >= 14
            assert overview.json()["device_running"] >= 1

            devices = await client.get("/api/v1/devices", headers=auth)
            assert devices.status_code == 200
            codes = {d["device_code"] for d in devices.json()}
            assert "CELL-03" in codes
            assert "CELL-B01" not in codes

            metrics_ok = await client.get("/api/v1/devices/CELL-03/metrics", headers=auth)
            assert metrics_ok.status_code == 200
            assert len(metrics_ok.json()["metrics"]) >= 1

            # 跨厂区读取 plant_b 设备指标必须返回 404
            metrics_cross = await client.get("/api/v1/devices/CELL-B01/metrics", headers=auth)
            assert metrics_cross.status_code == 404

            tickets = await client.get("/api/v1/tickets", headers=auth)
            assert tickets.status_code == 200

            # 验证会话短期滑窗清理接口
            cleared = await client.delete("/api/v1/chat/sessions/sess-clear-check", headers=auth)
            assert cleared.status_code == 200
            assert cleared.json()["cleared"] is True
            assert isinstance(tickets.json(), list)
    finally:
        await close_redis()
        await close_db()


async def test_chat_session_distributed_lock_conflict() -> None:
    """验证同一会话并发重入时触发 Redis 分布式锁返回 409 Conflict。"""
    sess_id = f"sess-lock-{uuid.uuid4().hex[:8]}"
    transport = httpx.ASGITransport(app=app)
    lock = SessionLock(f"plant_a:{sess_id}", ttl_seconds=15)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            login_res = await client.post(
                "/api/v1/auth/login",
                json={"tenant_id": "plant_a", "account": "u_operator_a", "password": "operator123"},
            )
            token = login_res.json()["access_token"]

            assert await lock.acquire() is True
            resp = await client.post(
                "/api/v1/chat/stream",
                headers={"Authorization": f"Bearer {token}"},
                json={"session_id": sess_id, "message": "测试并发重入拦截"},
            )
            assert resp.status_code == 409
    finally:
        await lock.release()
        await close_redis()
        await close_db()


async def test_e2e_chat_l0_l2_approval_resume_memory_and_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    """阶段四核心全链路闭环验收：SSE 诊断 → L2 审批挂起 → 越权自批 403 → 主管批准 → ARQ 恢复 → 记忆审核 → 审计回放。"""
    sess_id = f"sess-p4-e2e-{uuid.uuid4().hex[:8]}"
    trace_id = f"tr-p4-e2e-{uuid.uuid4().hex[:8]}"
    stub_mem0 = _MemoryStubMem0()
    orig_device_status = "WARNING"

    factory = get_session_factory()
    async with factory() as session:
        dev = await session.scalar(
            select(Device).where(Device.tenant_id == "plant_a", Device.device_code == "CELL-03")
        )
        if dev is not None:
            orig_device_status = dev.status

    try:
        async with _temp_mcp_gateway() as mcp_url:
            # 替换 chat 与 memories 依赖的 LLM / MCP URL / Mem0 存根
            def _make_loop() -> IndustrialAgentLoop:
                class _PatchedLoop(IndustrialAgentLoop):
                    async def run_stream(self, *, user, access_token, session_id, user_message, device_code=None):
                        self._mcp_client = MCPGatewayClient(
                            access_token=access_token,
                            trace_id=user.trace_id,
                            session_id=session_id,
                            mcp_url=mcp_url,
                        )
                        async for item in super().run_stream(
                            user=user,
                            access_token=access_token,
                            session_id=session_id,
                            user_message=user_message,
                            device_code=device_code,
                        ):
                            yield item

                return _PatchedLoop(
                    llm_client=_ScriptedLLMClient(),
                    mem0_adapter=stub_mem0,
                    enable_async_memory_extract=False,
                )

            monkeypatch.setattr(chat_api, "IndustrialAgentLoop", _make_loop)
            monkeypatch.setattr(memories_api, "get_mem0_adapter", lambda: stub_mem0)
            monkeypatch.setattr(
                memories_api,
                "MemoryStagingService",
                lambda: MemoryStagingService(mem0_adapter=stub_mem0),
            )

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. 维修工与车间主管分别登录
                op_token = (
                    await client.post(
                        "/api/v1/auth/login",
                        json={"tenant_id": "plant_a", "account": "u_operator_a", "password": "operator123"},
                    )
                ).json()["access_token"]
                admin_token = (
                    await client.post(
                        "/api/v1/auth/login",
                        json={"tenant_id": "plant_a", "account": "u_admin_a", "password": "admin123"},
                    )
                ).json()["access_token"]

                # 2. 维修工发起 SSE 对话：查指标+查手册+触发 L2 停机检修审批
                sse_resp = await client.post(
                    "/api/v1/chat/stream",
                    headers={"Authorization": f"Bearer {op_token}", "X-Trace-Id": trace_id},
                    json={
                        "session_id": sess_id,
                        "device_code": "CELL-03",
                        "message": "3号电解槽电流抖得厉害，排查后如果严重请下发停机检修通知",
                    },
                )
                assert sse_resp.status_code == 200
                events = _parse_sse_events(sse_resp.text)
                ev_types = [e["event"] for e in events]
                assert "context" in ev_types
                assert "thinking" in ev_types
                assert "tool_call" in ev_types
                assert "approval_required" in ev_types
                assert "token" in ev_types
                assert "done" in ev_types

                appr_ev = next(e for e in events if e["event"] == "approval_required")
                approval_id = appr_ev["data"]["approval_id"]
                execution_id = appr_ev["data"]["execution_id"]

                # 3. 维修工尝试越权自批必须返回 403
                self_approve = await client.post(
                    f"/api/v1/approvals/{approval_id}/decision",
                    headers={"Authorization": f"Bearer {op_token}"},
                    json={"decision": "approve", "note": "试图绕过主管自批"},
                )
                assert self_approve.status_code == 403

                # 4. 车间主管查看并批准审批单 → 落库 APPROVED + QUEUED 并投递 ARQ 队列
                pending_list = await client.get(
                    "/api/v1/approvals?status=PENDING",
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                assert pending_list.status_code == 200
                assert any(a["approval_id"] == approval_id for a in pending_list.json())

                approve_res = await client.post(
                    f"/api/v1/approvals/{approval_id}/decision",
                    headers={"Authorization": f"Bearer {admin_token}", "X-Trace-Id": trace_id},
                    json={"decision": "approve", "note": "已核实安全条件，批准停机检修"},
                )
                assert approve_res.status_code == 200
                assert approve_res.json()["approval_status"] == "APPROVED"
                assert approve_res.json()["execution_status"] == "QUEUED"
                assert approve_res.json()["enqueued"] is True

                # 5. 启动真实 ARQ Worker 消费恢复任务，将设备切至 MAINTENANCE 并返回回执
                worker = Worker(
                    functions=[run_tool_execution_job, extract_memory_candidate_job],
                    queue_name=ARQ_QUEUE_NAME,
                    redis_settings=build_arq_redis_settings(),
                    burst=True,
                    poll_delay=0.05,
                    handle_signals=False,
                )
                await worker.async_run()
                if worker.pool is not None:
                    await worker.pool.aclose()

                exec_res = await client.get(
                    f"/api/v1/executions/{execution_id}",
                    headers={"Authorization": f"Bearer {op_token}"},
                )
                assert exec_res.status_code == 200
                assert exec_res.json()["status"] == "SUCCEEDED"
                assert exec_res.json()["result"]["notice_no"].startswith("SD-")
                assert exec_res.json()["result"]["current_status"] == "MAINTENANCE"

                # 6. 提交口语经验（PII 样本拦截 + 正常样本确认写入 Mem0）
                pii_stage = await client.post(
                    "/api/v1/memories/stage",
                    headers={"Authorization": f"Bearer {op_token}", "X-Trace-Id": trace_id},
                    json={
                        "raw_text": "3号槽网关IP 192.168.10.45 密码admin#2026",
                        "session_id": sess_id,
                        "device_code": "CELL-03",
                        "use_llm": False,
                    },
                )
                assert pii_stage.status_code == 200
                assert pii_stage.json()["candidate"]["status"] == "BLOCKED_PII"

                clean_stage = await client.post(
                    "/api/v1/memories/stage",
                    headers={"Authorization": f"Bearer {op_token}", "X-Trace-Id": trace_id},
                    json={
                        "raw_text": "3号铝电解槽电流剧烈抖动，停电更换直流接触器后恢复正常。",
                        "session_id": sess_id,
                        "device_code": "CELL-03",
                        "use_llm": False,
                    },
                )
                assert clean_stage.status_code == 200
                cand_id = clean_stage.json()["candidate"]["candidate_id"]
                assert clean_stage.json()["candidate"]["status"] == "PENDING"

                confirm_res = await client.post(
                    f"/api/v1/memories/candidates/{cand_id}/confirm",
                    headers={"Authorization": f"Bearer {op_token}", "X-Trace-Id": trace_id},
                )
                assert confirm_res.status_code == 200
                assert confirm_res.json()["status"] == "CONFIRMED"
                assert confirm_res.json()["mem0_memory_id"].startswith("mem0-p4-")

                mem_search = await client.get(
                    "/api/v1/memories/search?q=电流抖动",
                    headers={"Authorization": f"Bearer {op_token}"},
                )
                assert mem_search.status_code == 200
                assert mem_search.json()["count"] == 1

                # 7. 全链路审计回放：同一个 trace_id 完整串起 L0/L2/审批/执行/记忆拦截与提交
                audit_res = await client.get(
                    f"/api/v1/audit?trace_id={trace_id}",
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                assert audit_res.status_code == 200
                actions = [a["action_type"] for a in audit_res.json()]
                assert "TOOL_CALL" in actions
                assert "APPROVAL" in actions
                assert "TOOL_EXEC_DONE" in actions
                assert "MEMORY_BLOCK_PII" in actions
                assert "MEMORY_COMMIT" in actions
    finally:
        # 恢复 CELL-03 原始设备状态并清理测试流水与会话缓存
        async with db_transaction() as session:
            await session.execute(
                update(Device)
                .where(Device.tenant_id == "plant_a", Device.device_code == "CELL-03")
                .values(status=orig_device_status)
            )
            exec_ids = (
                (
                    await session.execute(
                        select(ToolExecution.execution_id).where(
                            ToolExecution.session_id == sess_id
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
                delete(ToolExecution).where(ToolExecution.session_id == sess_id)
            )
            await session.execute(
                delete(MemoryCandidate).where(MemoryCandidate.session_id == sess_id)
            )
            await session.execute(delete(AuditLog).where(AuditLog.trace_id == trace_id))
        await ShortTermSessionStore().clear("plant_a", sess_id)
        r = get_redis_client()
        for uid in ("u_operator_a", "u_admin_a"):
            keys = [k async for k in r.scan_iter(f"memgate:rl:plant_a:{uid}:*")]
            if keys:
                await r.delete(*keys)
        await close_arq_pool()
        await close_redis()
        await close_db()


@pytest.mark.live
async def test_live_full_chain_with_real_llm_and_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    """实测外部大模型：真实 AutoDL DeepSeek-V4.1-Flash + FastMCP Streamable HTTP + MySQL + 审计全链路。"""
    sess_id = f"sess-p4-live-{uuid.uuid4().hex[:8]}"
    trace_id = f"tr-p4-live-{uuid.uuid4().hex[:8]}"
    stub_mem0 = _MemoryStubMem0()

    try:
        async with _temp_mcp_gateway() as mcp_url:
            def _make_live_loop() -> IndustrialAgentLoop:
                class _LiveLoop(IndustrialAgentLoop):
                    async def run_stream(self, *, user, access_token, session_id, user_message, device_code=None):
                        self._mcp_client = MCPGatewayClient(
                            access_token=access_token,
                            trace_id=user.trace_id,
                            session_id=session_id,
                            mcp_url=mcp_url,
                        )
                        async for item in super().run_stream(
                            user=user,
                            access_token=access_token,
                            session_id=session_id,
                            user_message=user_message,
                            device_code=device_code,
                        ):
                            yield item

                return _LiveLoop(
                    mem0_adapter=stub_mem0,
                    enable_async_memory_extract=False,
                )

            monkeypatch.setattr(chat_api, "IndustrialAgentLoop", _make_live_loop)

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=90.0) as client:
                token = (
                    await client.post(
                        "/api/v1/auth/login",
                        json={"tenant_id": "plant_a", "account": "u_operator_a", "password": "operator123"},
                    )
                ).json()["access_token"]

                resp = await client.post(
                    "/api/v1/chat/stream",
                    headers={"Authorization": f"Bearer {token}", "X-Trace-Id": trace_id},
                    json={
                        "session_id": sess_id,
                        "device_code": "CELL-03",
                        "message": "请调用工具查询 CELL-03 的最新告警指标，并根据标准故障手册简要说明可能根因。",
                    },
                )
                assert resp.status_code == 200
                events = _parse_sse_events(resp.text)
                called_tools = [e["data"]["tool_name"] for e in events if e["event"] == "tool_call"]
                done_ev = next(e for e in events if e["event"] == "done")
                assert len(called_tools) >= 1
                assert len(done_ev["data"]["final_answer"]) >= 20

                audit_res = await client.get(
                    f"/api/v1/audit?trace_id={trace_id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert audit_res.status_code == 200
                assert any(a["action_type"] == "TOOL_CALL" and a["decision"] == "ALLOW" for a in audit_res.json())
    finally:
        async with db_transaction() as session:
            await session.execute(delete(AuditLog).where(AuditLog.trace_id == trace_id))
        await ShortTermSessionStore().clear("plant_a", sess_id)
        await close_arq_pool()
        await close_redis()
        await close_db()
