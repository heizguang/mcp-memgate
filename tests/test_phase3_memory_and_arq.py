"""阶段三持久化记忆治理与 ARQ 异步任务队列验收测试。

覆盖：
1. PII / 密钥正则拦截器在 100 条口语维修数据集上达到 10/10 敏感拦截 + 0/90 误杀；
2. 候选记忆暂存流：命中 PII 标 BLOCKED_PII 且严禁人工确认入 Mem0；合法经验四要素暂存并确认写入 Mem0；
3. ARQ 真实 Redis 持久化队列：Worker 离线入队不丢任务，Worker 启动消费完成 QUEUED -> RUNNING -> SUCCEEDED；
4. ARQ 定时任务自动关闭过期 L2 审批单并联动更新执行状态机为 EXPIRED；
5. 真实 Mem0 2.2 + 本地 Qdrant + 硅基流动 BAAI/bge-m3 端到端写入、高分召回与跨厂区零泄露实测（live 标记）。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from arq.worker import Worker
from sqlalchemy import delete, select

from app.config import PROJECT_ROOT
from app.infra.db import close_db, db_transaction, get_session_factory
from app.infra.redis_client import close_redis, get_redis_client
from app.mcp_gateway.context import GatewayContext
from app.mcp_gateway.policy_engine import PolicyEngine
from app.memory.mem0_adapter import Mem0Adapter, build_mem0_config
from app.memory.pii_filter import inspect_pii
from app.memory.staging_service import MemoryStagingService
from app.models.orm import (
    ApprovalRequest,
    AuditLog,
    MaintenanceTicket,
    MemoryCandidate,
    ToolExecution,
)
from app.models.schemas import ApprovalStatus, ExecutionStatus, MemoryStatus, UserRole
from app.workers.tasks import (
    ARQ_QUEUE_NAME,
    build_arq_redis_settings,
    close_arq_pool,
    enqueue_tool_execution,
    expire_pending_approvals_job,
    extract_memory_candidate_job,
    run_tool_execution_job,
)


class _StubMem0Adapter(Mem0Adapter):
    """离线单元测试用内存模拟 Mem0 适配器，验证 infer=False 精确调用契约。"""

    def __init__(self) -> None:
        super().__init__(memory_instance=object())
        self.saved: dict[str, dict[str, Any]] = {}
        self.deleted: list[str] = []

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
        mem_id = f"mem0-stub-{uuid.uuid4().hex[:10]}"
        self.saved[mem_id] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "content": content,
            "device_code": device_code,
            "category": category,
            "candidate_id": candidate_id,
        }
        return mem_id

    async def delete_memory(self, memory_id: str) -> bool:
        self.deleted.append(memory_id)
        self.saved.pop(memory_id, None)
        return True


def test_pii_filter_on_200_colloquial_records() -> None:
    """验收项 1：在 200 条口语维修样本上达到 100% 敏感拦截率（40/40）与 0% 正常样本误报率（0/160）。"""
    dataset = PROJECT_ROOT / "scripts" / "seed_colloquial_records_200.jsonl"
    assert dataset.exists(), "缺少 200 条口语维修样本集"
    rows = [json.loads(line) for line in dataset.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 200

    pii_total = 0
    pii_blocked = 0
    clean_total = 0
    clean_false_positive = 0

    for item in rows:
        res = inspect_pii(item["raw_text"])
        if item["contains_pii"]:
            pii_total += 1
            if res.flagged:
                pii_blocked += 1
        else:
            clean_total += 1
            if res.flagged:
                clean_false_positive += 1

    assert pii_total == 40
    assert pii_blocked == 40, f"敏感样本应 100% 拦截，实际拦截 {pii_blocked}/{pii_total}"
    assert clean_total == 160
    assert clean_false_positive == 0, f"正常口语维修样本不应误杀，误报数：{clean_false_positive}"


async def test_staging_blocks_pii_and_confirms_clean_memory() -> None:
    """验收项 2：含敏感信息记忆标记 BLOCKED_PII 且禁止入 Mem0；合法经验可暂存、确认、删除。"""
    trace_id = f"tr-p3-mem-{uuid.uuid4().hex[:8]}"
    sess_id = f"sess-p3-mem-{uuid.uuid4().hex[:8]}"
    user_id = f"u_p3_{uuid.uuid4().hex[:6]}"
    stub_mem0 = _StubMem0Adapter()
    service = MemoryStagingService(mem0_adapter=stub_mem0)

    try:
        # 1. 含内网 IP 和密码的维修反馈：必须直接拦截为 BLOCKED_PII
        blocked = await service.stage_from_text(
            tenant_id="plant_a",
            user_id=user_id,
            session_id=sess_id,
            trace_id=trace_id,
            raw_text="3号电解槽PLC内网地址192.168.10.45，维护密码admin#2026，连上去重置下料周期。",
            device_code="CELL-03",
            use_llm=False,
        )
        assert blocked is not None
        assert blocked.status == MemoryStatus.BLOCKED_PII.value
        assert blocked.pii_flagged == 1
        assert "192.168.10.45" not in blocked.content
        assert "admin#2026" not in blocked.content

        # 强行尝试确认 BLOCKED_PII 必须被安全阻断
        with pytest.raises(PermissionError, match="BLOCKED_PII"):
            await service.confirm_candidate(
                tenant_id="plant_a",
                operator_user_id=user_id,
                operator_role=UserRole.OPERATOR,
                candidate_id=blocked.candidate_id,
                trace_id=trace_id,
            )
        assert len(stub_mem0.saved) == 0

        # 2. 合法口语维修反馈：四要素标准化入暂存表（PENDING）
        clean = await service.stage_from_text(
            tenant_id="plant_a",
            user_id=user_id,
            session_id=sess_id,
            trace_id=trace_id,
            raw_text="3号铝电解槽早上电流抖得厉害，检查发现直流接触器烧蚀，停电换了接触器就好了。",
            device_code="CELL-03",
            use_llm=False,
        )
        assert clean is not None
        assert clean.status == MemoryStatus.PENDING.value
        assert "设备编号: CELL-03" in clean.content
        assert "故障现象:" in clean.content
        assert "根因分类:" in clean.content
        assert "处理措施:" in clean.content

        # 3. 人工确认后精准写入 Mem0 并落库 MEMORY_COMMIT 审计
        confirmed = await service.confirm_candidate(
            tenant_id="plant_a",
            operator_user_id=user_id,
            operator_role=UserRole.OPERATOR,
            candidate_id=clean.candidate_id,
            trace_id=trace_id,
        )
        assert confirmed.status == MemoryStatus.CONFIRMED.value
        assert confirmed.mem0_memory_id is not None
        assert confirmed.mem0_memory_id in stub_mem0.saved
        assert stub_mem0.saved[confirmed.mem0_memory_id]["tenant_id"] == "plant_a"

        # 4. 删除记忆同步撤销 Mem0
        deleted_ok = await service.delete_candidate_and_memory(
            tenant_id="plant_a",
            operator_user_id=user_id,
            operator_role=UserRole.OPERATOR,
            candidate_id=clean.candidate_id,
            trace_id=trace_id,
        )
        assert deleted_ok is True
        assert confirmed.mem0_memory_id in stub_mem0.deleted
    finally:
        async with db_transaction() as session:
            await session.execute(
                delete(MemoryCandidate).where(MemoryCandidate.session_id == sess_id)
            )
            await session.execute(delete(AuditLog).where(AuditLog.trace_id == trace_id))
        await close_redis()
        await close_db()


async def test_arq_queue_persistence_and_tool_execution_lifecycle() -> None:
    """验收项 3 & 4：ARQ 队列持久化入队（Worker 未启动也不丢）、真实 Worker 消费建单、定时清理过期审批。"""
    trace_id = f"tr-p3-arq-{uuid.uuid4().hex[:8]}"
    sess_id = f"sess-p3-arq-{uuid.uuid4().hex[:8]}"
    user_id = f"u_arq_{uuid.uuid4().hex[:6]}"
    engine = PolicyEngine(enqueue_callback=enqueue_tool_execution)

    ctx = GatewayContext(
        tenant_id="plant_a",
        user_id=user_id,
        username="维修工老李",
        role=UserRole.OPERATOR,
        trace_id=trace_id,
        session_id=sess_id,
        turn_index=1,
    )
    args = {
        "device_code": "PUMP-12",
        "fault_summary": "12号碱液泵振动超标 8.6mm/s",
        "root_cause": "入口Y型滤网堵塞引发汽蚀",
        "priority": "HIGH",
    }

    try:
        # 1. Worker 离线状态下通过策略引擎提交 L1 写操作 → 落库 QUEUED 并持久化到 Redis ARQ 队列
        policy = await engine.authorize_call(ctx, "create_maintenance_ticket", args)
        res = await engine.intercept_l1_write(ctx, policy, "create_maintenance_ticket", args, 0.0)
        assert res["status"] == ExecutionStatus.QUEUED.value
        assert res["enqueued"] is True
        execution_id = res["execution_id"]

        # 确认任务已持久化在 Redis 队列中（模拟 Worker 重启前任务已安全落地）
        redis_cli = get_redis_client()
        q_score = await redis_cli.zscore(ARQ_QUEUE_NAME, f"exec:{execution_id}")
        assert q_score is not None, "ARQ 任务未持久化到 Redis 队列"

        # 2. 启动真实 ARQ Worker（burst=True）消费积压队列任务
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

        # 3. 验证状态机已流转为 SUCCEEDED 且真实创建了 1 张维修工单
        factory = get_session_factory()
        async with factory() as session:
            exec_row = await session.scalar(
                select(ToolExecution).where(ToolExecution.execution_id == execution_id)
            )
            ticket_row = await session.scalar(
                select(MaintenanceTicket).where(MaintenanceTicket.execution_id == execution_id)
            )
        assert exec_row is not None
        assert exec_row.status == ExecutionStatus.SUCCEEDED.value
        assert exec_row.result_json is not None and exec_row.result_json["ticket_no"].startswith("WO-")
        assert ticket_row is not None
        assert ticket_row.device_code == "PUMP-12"
        assert ticket_row.status == "OPEN"

        # 4. 校验定时任务清理过期 L2 审批单（同时验证未批准 L2 不会被偷跑）
        l2_args = {"device_code": "CELL-03", "reason": "测试审批过期自动关闭"}
        l2_policy = await engine.authorize_call(ctx, "dispatch_shutdown_notice", l2_args)
        l2_res = await engine.intercept_l2_high_risk(
            ctx, l2_policy, "dispatch_shutdown_notice", l2_args, 0.0
        )
        l2_exec_id = l2_res["execution_id"]
        l2_appr_id = l2_res["approval_id"]

        # 安全防线：直接向 Worker 投递未审批的 L2 流水必须被阻断保持 PENDING_APPROVAL
        blocked_exec = await run_tool_execution_job({}, l2_exec_id, trace_id)
        assert blocked_exec["status"] == ExecutionStatus.PENDING_APPROVAL.value

        # 将审批过期时间回拨至 1 分钟前，运行定时扫描任务
        async with db_transaction() as session:
            appr_row = await session.scalar(
                select(ApprovalRequest).where(ApprovalRequest.approval_id == l2_appr_id)
            )
            assert appr_row is not None
            appr_row.expires_at = datetime.now() - timedelta(minutes=1)

        expire_report = await expire_pending_approvals_job({})
        assert l2_appr_id in expire_report["approval_ids"]

        async with factory() as session:
            appr_after = await session.scalar(
                select(ApprovalRequest).where(ApprovalRequest.approval_id == l2_appr_id)
            )
            exec_after = await session.scalar(
                select(ToolExecution).where(ToolExecution.execution_id == l2_exec_id)
            )
        assert appr_after is not None and appr_after.status == ApprovalStatus.EXPIRED.value
        assert exec_after is not None and exec_after.status == ExecutionStatus.EXPIRED.value
    finally:
        async with db_transaction() as session:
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
            await session.execute(delete(AuditLog).where(AuditLog.trace_id == trace_id))
        r = get_redis_client()
        rl_keys = [k async for k in r.scan_iter(f"memgate:rl:plant_a:{user_id}:*")]
        if rl_keys:
            await r.delete(*rl_keys)
        await close_arq_pool()
        await close_redis()
        await close_db()


@pytest.mark.live
async def test_live_mem0_qdrant_tenant_isolation(tmp_path: Path) -> None:
    """验收项 5（实测外部 Embedding）：真实 Mem0 + 本地 Qdrant + SiliconFlow BAAI/bge-m3 写入与跨厂区隔离检索。"""
    cfg = build_mem0_config(
        local_qdrant_path_override=tmp_path / "qdrant_live",
        history_db_path_override=tmp_path / "history.db",
        collection_name_override=f"test_memgate_{uuid.uuid4().hex[:8]}",
    )
    adapter = Mem0Adapter(config_dict=cfg)
    try:
        mem_a = await adapter.add_confirmed_memory(
            tenant_id="plant_a",
            user_id="u_operator_a",
            content="设备编号: CELL-03 | 故障现象: 铝电解槽直流母线电流剧烈抖动 | 根因分类: 直流接触器主触点烧蚀 | 处理措施: 停电切换备用回路并更换直流接触器",
            device_code="CELL-03",
            category="fault_exp",
        )
        mem_b = await adapter.add_confirmed_memory(
            tenant_id="plant_b",
            user_id="u_operator_b",
            content="设备编号: CELL-B01 | 故障现象: 二厂电解槽槽壳温度偏高 | 根因分类: 炉帮变薄 | 处理措施: 开启轴流风冷并补加氟化铝",
            device_code="CELL-B01",
            category="fault_exp",
        )
        assert mem_a and mem_b

        # plant_a 精准召回自身 CELL-03 经验，绝不泄露 plant_b
        hits_a = await adapter.search_memories(
            tenant_id="plant_a",
            user_id="u_operator_a",
            query="3号铝电解槽电流抖动怎么排查处理",
            device_code="CELL-03",
            top_k=5,
            threshold=0.5,
        )
        assert len(hits_a) >= 1
        assert any("直流接触器" in h["memory"] for h in hits_a)
        assert all(h["metadata"].get("tenant_id") == "plant_a" for h in hits_a)

        # plant_b 检索 plant_a 的关键词，必须零泄露
        hits_cross = await adapter.search_memories(
            tenant_id="plant_b",
            user_id="u_operator_b",
            query="CELL-03 直流接触器主触点烧蚀",
            top_k=5,
            threshold=0.5,
        )
        assert all(h["metadata"].get("tenant_id") == "plant_b" for h in hits_cross)
        assert not any("CELL-03" in h["memory"] for h in hits_cross)
    finally:
        adapter.close()
