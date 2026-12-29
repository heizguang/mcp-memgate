"""FastMCP 核心策略引擎：RBAC 动态裁剪、ZSET 限流、L1 幂等防重与 L2 审批单挂起。"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.infra.db import db_transaction, get_session_factory
from app.infra.logging_conf import get_logger
from app.infra.redis_client import SlidingWindowRateLimiter, get_redis_client
from app.infra.security import (
    compute_business_idempotency_key,
    compute_idempotency_key,
    sanitize_args_for_audit,
)
from app.infra.time_utils import now_shanghai_naive, to_iso_shanghai
from app.mcp_gateway.audit import add_audit_log, write_audit_standalone
from app.mcp_gateway.context import GatewayContext
from app.models.orm import (
    ApprovalRequest,
    Device,
    MaintenanceTicket,
    McpToolPolicy,
    ToolExecution,
)
from app.models.schemas import AuditDecision, ExecutionStatus, RiskLevel, UserRole

logger = get_logger(__name__)

# 供阶段三 ARQ Worker 挂载的异步入队回调类型：(execution_id, tool_name, trace_id) -> None
EnqueueCallback = Callable[[str, str, str], Awaitable[None]]


class PolicyDeniedError(PermissionError):
    """角色越权、策略禁用、跨厂区越界或非法参数触发的确定性拒绝异常。"""


class RateLimitExceededError(RuntimeError):
    """触发单用户每分钟滑动窗口限流（429）异常。"""


def _truncate_clean(text: str, max_len: int) -> str:
    """在句界处优雅截断长文本，避免审批摘要出现残句。"""
    cleaned = " ".join(text.strip().split())
    if len(cleaned) <= max_len:
        return cleaned
    window = cleaned[:max_len]
    for sep in ("。", "；", "，", ";", ",", " "):
        pos = window.rfind(sep)
        if pos >= int(max_len * 0.55):
            return window[:pos].rstrip("，,；; ") + "…"
    return window.rstrip() + "…"


def build_risk_summary(tool_name: str, args: dict[str, Any]) -> str:
    """为高危工具生成面向车间主管的中文风险摘要。"""
    device_code = str(args.get("device_code") or "未知设备").strip().upper()
    if tool_name == "dispatch_shutdown_notice":
        reason = _truncate_clean(str(args.get("reason") or "未填写原因"), 160)
        hours = args.get("estimated_hours", 2.0)
        return (
            f"申请对设备 {device_code} 下发停机检修通知（预计停机 {hours} 小时，"
            f"原因：{reason}），涉及生产中断，需车间主管审批。"
        )
    if tool_name == "request_spare_parts_purchase":
        part = _truncate_clean(str(args.get("part_name") or "未指定备件"), 60)
        qty = args.get("quantity", 1)
        cost = args.get("estimated_cost_cny", 0)
        reason = _truncate_clean(str(args.get("urgency_reason") or "未填写说明"), 130)
        return (
            f"申请为设备 {device_code} 采购备件「{part}」x{qty}（预估金额 ¥{cost}，"
            f"依据：{reason}），涉及大额资金支出，需车间主管审批。"
        )
    return f"申请执行高危工业运维工具 {tool_name}（设备：{device_code}），需车间主管审批。"


class PolicyEngine:
    """工业运维 MCP 工具策略与拦截执行引擎。"""

    def __init__(
        self,
        *,
        rate_limiter: SlidingWindowRateLimiter | None = None,
        policy_cache_ttl_sec: float = 5.0,
        enqueue_callback: EnqueueCallback | None = None,
    ) -> None:
        self._rate_limiter = rate_limiter
        self._policy_cache_ttl_sec = policy_cache_ttl_sec
        self._enqueue_callback = enqueue_callback
        self._policies_cache: dict[str, McpToolPolicy] = {}
        self._cache_loaded_at: float = 0.0

    def set_enqueue_callback(self, callback: EnqueueCallback | None) -> None:
        """注册或替换 L1 异步任务入队回调（阶段三接入 ARQ 队列）。"""
        self._enqueue_callback = callback

    def invalidate_cache(self) -> None:
        """清空策略缓存，供管理端热更新或测试用例使用。"""
        self._policies_cache.clear()
        self._cache_loaded_at = 0.0

    def _get_rate_limiter(self) -> SlidingWindowRateLimiter:
        return self._rate_limiter or SlidingWindowRateLimiter()

    async def load_policies(self, *, force_refresh: bool = False) -> dict[str, McpToolPolicy]:
        """从 MySQL `mcp_tool_policies` 加载策略表（带短时内存缓存）。"""
        now = time.monotonic()
        if (
            not force_refresh
            and self._policies_cache
            and (now - self._cache_loaded_at) < self._policy_cache_ttl_sec
        ):
            return self._policies_cache

        factory = get_session_factory()
        async with factory() as session:
            rows = (await session.execute(select(McpToolPolicy))).scalars().all()

        self._policies_cache = {row.tool_name: row for row in rows}
        self._cache_loaded_at = now
        return self._policies_cache

    async def get_visible_tool_names(self, role: UserRole) -> set[str]:
        """按 RBAC 角色动态返回允许暴露给大模型的工具名称集合。"""
        policies = await self.load_policies()
        visible: set[str] = set()
        for tool_name, policy in policies.items():
            if not policy.enabled:
                continue
            allowed = set(policy.allowed_roles or [])
            if role.value in allowed:
                visible.add(tool_name)
        return visible

    async def authorize_call(
        self,
        ctx: GatewayContext,
        tool_name: str,
        args: dict[str, Any],
    ) -> McpToolPolicy:
        """执行策略存在性校验、角色 RBAC 校验、跨租户伪造拦截与 ZSET 滑动窗口限流。"""
        start = time.perf_counter()
        policies = await self.load_policies()
        policy = policies.get(tool_name)

        # 1. 策略存在与启用校验
        if policy is None or not policy.enabled:
            elapsed = int((time.perf_counter() - start) * 1000)
            await write_audit_standalone(
                trace_id=ctx.trace_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                action_type="POLICY_DENY",
                target=tool_name,
                decision=AuditDecision.DENY,
                detail_json={"reason": "工具未注册策略或已被管理员禁用", "role": ctx.role.value},
                latency_ms=elapsed,
            )
            raise PolicyDeniedError(f"权限拒绝：工具 {tool_name} 未启用或未在策略表中登记")

        # 2. 防止通过参数注入伪造跨租户 tenant_id
        injected_tenant = args.get("tenant_id")
        if injected_tenant is not None and str(injected_tenant) != ctx.tenant_id:
            elapsed = int((time.perf_counter() - start) * 1000)
            await write_audit_standalone(
                trace_id=ctx.trace_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                action_type="POLICY_DENY",
                target=tool_name,
                decision=AuditDecision.DENY,
                detail_json={
                    "reason": "检测到跨厂区租户参数伪造尝试",
                    "injected_tenant": str(injected_tenant),
                    "role": ctx.role.value,
                },
                latency_ms=elapsed,
            )
            raise PolicyDeniedError("权限拒绝：禁止跨越当前厂区租户访问其他厂区数据")

        # 3. 角色 RBAC 校验（防止绕过 list_tools 直接盲调高权限工具）
        allowed_roles = set(policy.allowed_roles or [])
        if ctx.role.value not in allowed_roles:
            elapsed = int((time.perf_counter() - start) * 1000)
            await write_audit_standalone(
                trace_id=ctx.trace_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                action_type="POLICY_DENY",
                target=tool_name,
                decision=AuditDecision.DENY,
                detail_json={
                    "reason": "当前角色无权调用该工具",
                    "role": ctx.role.value,
                    "allowed_roles": sorted(allowed_roles),
                    "risk_level": policy.risk_level,
                    "args": args,
                },
                latency_ms=elapsed,
            )
            raise PolicyDeniedError(
                f"权限拒绝：角色 {ctx.role.value} 禁止调用 {policy.risk_level} 工具 {tool_name}"
            )

        # 4. 单用户分钟级 ZSET 滑动窗口限流
        allowed, current_count = await self._get_rate_limiter().check_and_record(
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            tool_name=tool_name,
            limit_per_min=policy.rate_limit_per_min,
        )
        if not allowed:
            elapsed = int((time.perf_counter() - start) * 1000)
            await write_audit_standalone(
                trace_id=ctx.trace_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                action_type="POLICY_DENY",
                target=tool_name,
                decision=AuditDecision.DENY,
                detail_json={
                    "reason": "触发单用户分钟级滑动窗口限流(429)",
                    "current_count": current_count,
                    "limit_per_min": policy.rate_limit_per_min,
                },
                latency_ms=elapsed,
            )
            raise RateLimitExceededError(
                f"触发限流(429)：工具 {tool_name} 超过每分钟 {policy.rate_limit_per_min} 次上限"
            )

        return policy

    async def _assert_device_belongs_to_tenant(
        self,
        ctx: GatewayContext,
        tool_name: str,
        args: dict[str, Any],
        start_perf: float,
    ) -> str:
        """对涉及设备的写操作/高危操作做确定性租户归属核验。"""
        raw_code = str(args.get("device_code") or "").strip().upper()
        if not raw_code:
            raise PolicyDeniedError(f"参数错误：调用 {tool_name} 必须提供设备编号 device_code")

        factory = get_session_factory()
        async with factory() as session:
            device = await session.scalar(
                select(Device).where(
                    Device.tenant_id == ctx.tenant_id,
                    Device.device_code == raw_code,
                )
            )
        if device is None:
            elapsed = int((time.perf_counter() - start_perf) * 1000)
            await write_audit_standalone(
                trace_id=ctx.trace_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                action_type="POLICY_DENY",
                target=tool_name,
                decision=AuditDecision.DENY,
                detail_json={
                    "reason": "目标设备不存在或不属于当前厂区租户",
                    "device_code": raw_code,
                },
                latency_ms=elapsed,
            )
            raise PolicyDeniedError(
                f"权限拒绝：当前厂区（{ctx.tenant_id}）不存在设备 {raw_code}，已拦截跨厂区写操作"
            )
        return raw_code

    def _resolve_idempotency_key(
        self,
        ctx: GatewayContext,
        tool_name: str,
        args: dict[str, Any],
    ) -> str:
        """优先复用调用方透传的幂等键；L1 派单采用语义业务幂等键防止大模型换词重复建单。"""
        if ctx.idempotency_key:
            return ctx.idempotency_key[:128]
        if tool_name == "create_maintenance_ticket":
            return compute_business_idempotency_key(
                tenant_id=ctx.tenant_id,
                tool_name=tool_name,
                args=args,
                window_minutes=10,
            )
        return compute_idempotency_key(
            session_id=ctx.session_id,
            tool_name=tool_name,
            args=args,
            turn_index=ctx.turn_index,
        )

    async def _find_recent_open_ticket(
        self,
        tenant_id: str,
        device_code: str,
        window_minutes: int = 30,
    ) -> MaintenanceTicket | None:
        """检查同厂区同设备近期是否已存在在办工单（OPEN/IN_PROGRESS），防止语义重复建单。"""
        cutoff = now_shanghai_naive() - timedelta(minutes=window_minutes)
        factory = get_session_factory()
        async with factory() as session:
            return await session.scalar(
                select(MaintenanceTicket)
                .where(
                    MaintenanceTicket.tenant_id == tenant_id,
                    MaintenanceTicket.device_code == device_code,
                    MaintenanceTicket.status.in_(["OPEN", "IN_PROGRESS"]),
                    MaintenanceTicket.created_at >= cutoff,
                )
                .order_by(desc(MaintenanceTicket.created_at))
                .limit(1)
            )

    async def intercept_l1_write(
        self,
        ctx: GatewayContext,
        policy: McpToolPolicy,
        tool_name: str,
        args: dict[str, Any],
        start_perf: float,
    ) -> dict[str, Any]:
        """拦截 L1_WRITE 写操作：校验设备租户归属、在办工单合并与幂等键 → 落库 QUEUED → 投递异步队列。"""
        if (
            tool_name == "create_maintenance_ticket"
            and not str(args.get("fault_summary") or "").strip()
        ):
            raise PolicyDeniedError("参数错误：创建维修工单必须提供故障现象摘要 fault_summary")
        device_code = await self._assert_device_belongs_to_tenant(ctx, tool_name, args, start_perf)

        # 未显式指定外部幂等键时，检查同设备近期是否已有在办工单，彻底杜绝换词重复派单
        if tool_name == "create_maintenance_ticket" and not ctx.idempotency_key:
            open_ticket = await self._find_recent_open_ticket(ctx.tenant_id, device_code)
            if open_ticket is not None:
                await write_audit_standalone(
                    trace_id=ctx.trace_id,
                    tenant_id=ctx.tenant_id,
                    user_id=ctx.user_id,
                    action_type="TOOL_CALL",
                    target=tool_name,
                    decision=AuditDecision.ALLOW,
                    detail_json={
                        "risk_level": policy.risk_level,
                        "execution_id": open_ticket.execution_id,
                        "existing_ticket_no": open_ticket.ticket_no,
                        "device_code": device_code,
                        "idempotent_replay": True,
                        "replay_source": "open_ticket_window_guard",
                    },
                    latency_ms=int((time.perf_counter() - start_perf) * 1000),
                )
                return {
                    "status": ExecutionStatus.SUCCEEDED.value,
                    "risk_level": RiskLevel.L1_WRITE.value,
                    "execution_id": open_ticket.execution_id,
                    "ticket_no": open_ticket.ticket_no,
                    "replayed": True,
                    "result": {
                        "ticket_no": open_ticket.ticket_no,
                        "device_code": open_ticket.device_code,
                        "priority": open_ticket.priority,
                        "status": open_ticket.status,
                    },
                    "message": f"设备 {device_code} 已有在办工单 {open_ticket.ticket_no}（语义幂等防重，未重复建单）",
                }

        idem_key = self._resolve_idempotency_key(ctx, tool_name, args)
        idem_cache_key = f"memgate:idem:{ctx.tenant_id}:{idem_key}"
        safe_args = sanitize_args_for_audit(args)
        execution_id = f"exec-{uuid.uuid4().hex[:16]}"

        # Redis 原子幂等快路径（SET NX EX 抢占）：高并发重复请求同毫秒仅放行 1 个进 MySQL，
        # 其余 49 个直接命中快路径复放，彻底消除 InnoDB 唯一索引锁竞争与 IntegrityError 回滚风暴
        redis_cli = get_redis_client()
        redis_claimed = False
        cached_exec_id: str | None = None
        try:
            claimed = await redis_cli.set(idem_cache_key, execution_id, ex=120, nx=True)
            if claimed:
                redis_claimed = True
            else:
                cached_exec_id = await redis_cli.get(idem_cache_key)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Redis 幂等快路径暂不可用，自动降级至 MySQL 唯一约束兜底",
                extra={"extra_fields": {"error": str(exc)}},
            )

        if cached_exec_id:
            await write_audit_standalone(
                trace_id=ctx.trace_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                action_type="TOOL_CALL",
                target=tool_name,
                decision=AuditDecision.ALLOW,
                detail_json={
                    "risk_level": policy.risk_level,
                    "execution_id": cached_exec_id,
                    "idempotency_key": idem_key,
                    "idempotent_replay": True,
                    "replay_source": "redis_fast_path",
                },
                latency_ms=int((time.perf_counter() - start_perf) * 1000),
            )
            return {
                "status": ExecutionStatus.QUEUED.value,
                "risk_level": RiskLevel.L1_WRITE.value,
                "execution_id": cached_exec_id,
                "idempotency_key": idem_key,
                "replayed": True,
                "result": None,
                "message": "命中幂等防重快路径，未重复创建任务，已返回原有执行流水号",
            }

        elapsed = int((time.perf_counter() - start_perf) * 1000)

        try:
            async with db_transaction() as session:
                execution = ToolExecution(
                    execution_id=execution_id,
                    trace_id=ctx.trace_id,
                    tenant_id=ctx.tenant_id,
                    user_id=ctx.user_id,
                    session_id=ctx.session_id,
                    tool_name=tool_name,
                    idempotency_key=idem_key,
                    args_json=safe_args,
                    status=ExecutionStatus.QUEUED.value,
                )
                session.add(execution)
                add_audit_log(
                    session,
                    trace_id=ctx.trace_id,
                    tenant_id=ctx.tenant_id,
                    user_id=ctx.user_id,
                    action_type="TOOL_CALL",
                    target=tool_name,
                    decision=AuditDecision.ALLOW,
                    detail_json={
                        "risk_level": policy.risk_level,
                        "execution_id": execution_id,
                        "idempotency_key": idem_key,
                        "idempotent_replay": False,
                        "args": safe_args,
                    },
                    latency_ms=elapsed,
                )
        except IntegrityError:
            # 命中唯一索引 uk_tenant_idem (tenant_id, idempotency_key)：确定性幂等防重
            factory = get_session_factory()
            async with factory() as session:
                existing = await session.scalar(
                    select(ToolExecution).where(
                        ToolExecution.tenant_id == ctx.tenant_id,
                        ToolExecution.idempotency_key == idem_key,
                    )
                )
            if existing is None:
                if redis_claimed:
                    await redis_cli.delete(idem_cache_key)
                raise
            await redis_cli.set(idem_cache_key, existing.execution_id, ex=120)
            await write_audit_standalone(
                trace_id=ctx.trace_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                action_type="TOOL_CALL",
                target=tool_name,
                decision=AuditDecision.ALLOW,
                detail_json={
                    "risk_level": policy.risk_level,
                    "execution_id": existing.execution_id,
                    "idempotency_key": idem_key,
                    "idempotent_replay": True,
                    "existing_status": existing.status,
                },
                latency_ms=int((time.perf_counter() - start_perf) * 1000),
            )
            logger.info(
                "命中 L1 写入幂等防重，返回已有执行记录",
                extra={"extra_fields": {"execution_id": existing.execution_id, "tool": tool_name}},
            )
            return {
                "status": existing.status,
                "risk_level": RiskLevel.L1_WRITE.value,
                "execution_id": existing.execution_id,
                "idempotency_key": idem_key,
                "replayed": True,
                "result": existing.result_json,
                "message": "命中幂等防重约束，未重复创建任务，已返回原有执行流水号",
            }
        except Exception:
            if redis_claimed:
                try:
                    await redis_cli.delete(idem_cache_key)
                except Exception as del_exc:  # noqa: BLE001
                    logger.warning(
                        "异常回滚清理 Redis 幂等抢占键失败",
                        extra={"extra_fields": {"error": str(del_exc)}},
                    )
            raise

        # 兜底确保 Redis 快路径生效（若前述 Redis 瞬断降级则补写）并投递 ARQ 异步队列
        if not redis_claimed:
            try:
                await redis_cli.set(idem_cache_key, execution_id, ex=120)
            except Exception as set_exc:  # noqa: BLE001
                logger.warning(
                    "补写 Redis 幂等快路径缓存失败",
                    extra={"extra_fields": {"error": str(set_exc)}},
                )
        enqueued = False
        if self._enqueue_callback is not None:
            await self._enqueue_callback(execution_id, tool_name, ctx.trace_id)
            enqueued = True

        logger.info(
            "L1 写操作已落库 QUEUED 状态",
            extra={
                "extra_fields": {
                    "execution_id": execution_id,
                    "tool": tool_name,
                    "enqueued": enqueued,
                }
            },
        )
        return {
            "status": ExecutionStatus.QUEUED.value,
            "risk_level": RiskLevel.L1_WRITE.value,
            "execution_id": execution_id,
            "idempotency_key": idem_key,
            "replayed": False,
            "enqueued": enqueued,
            "message": "已通过权限与幂等校验，维修工单任务已进入异步执行队列",
        }

    async def intercept_l2_high_risk(
        self,
        ctx: GatewayContext,
        policy: McpToolPolicy,
        tool_name: str,
        args: dict[str, Any],
        start_perf: float,
    ) -> dict[str, Any]:
        """拦截 L2_HIGH_RISK 高危操作：同一事务落库 PENDING_APPROVAL 与人工审批单，严禁直接执行。"""
        if tool_name == "dispatch_shutdown_notice":
            if not str(args.get("reason") or "").strip():
                raise PolicyDeniedError("参数错误：下发停机检修通知必须填写原因 reason")
        elif tool_name == "request_spare_parts_purchase":
            if not str(args.get("part_name") or "").strip():
                raise PolicyDeniedError("参数错误：大额备件申购必须填写备件名称 part_name")
            if int(args.get("quantity") or 0) <= 0:
                raise PolicyDeniedError("参数错误：申购数量 quantity 必须大于 0")
            if float(args.get("estimated_cost_cny") or -1) < 0:
                raise PolicyDeniedError("参数错误：预估采购金额 estimated_cost_cny 不能为负数")

        await self._assert_device_belongs_to_tenant(ctx, tool_name, args, start_perf)

        settings = get_settings()
        idem_key = self._resolve_idempotency_key(ctx, tool_name, args)
        safe_args = sanitize_args_for_audit(args)
        execution_id = f"exec-{uuid.uuid4().hex[:16]}"
        approval_id = f"appr-{uuid.uuid4().hex[:16]}"
        risk_summary = build_risk_summary(tool_name, safe_args)
        # 按高危操作类型分级设置合理审批有效期：停机通知默认 >= 2 小时，备件采购默认 >= 24 小时
        base_minutes = max(120, settings.approval_expire_minutes)
        expire_minutes = (
            max(1440, base_minutes * 12)
            if tool_name == "request_spare_parts_purchase"
            else base_minutes
        )
        expires_at = now_shanghai_naive() + timedelta(minutes=expire_minutes)
        elapsed = int((time.perf_counter() - start_perf) * 1000)

        try:
            async with db_transaction() as session:
                execution = ToolExecution(
                    execution_id=execution_id,
                    trace_id=ctx.trace_id,
                    tenant_id=ctx.tenant_id,
                    user_id=ctx.user_id,
                    session_id=ctx.session_id,
                    tool_name=tool_name,
                    idempotency_key=idem_key,
                    args_json=safe_args,
                    status=ExecutionStatus.PENDING_APPROVAL.value,
                )
                approval = ApprovalRequest(
                    approval_id=approval_id,
                    execution_id=execution_id,
                    tenant_id=ctx.tenant_id,
                    requester_id=ctx.user_id,
                    tool_name=tool_name,
                    risk_summary=risk_summary,
                    status="PENDING",
                    expires_at=expires_at,
                )
                session.add(execution)
                session.add(approval)
                add_audit_log(
                    session,
                    trace_id=ctx.trace_id,
                    tenant_id=ctx.tenant_id,
                    user_id=ctx.user_id,
                    action_type="TOOL_CALL",
                    target=tool_name,
                    decision=AuditDecision.REQUIRE_APPROVAL,
                    detail_json={
                        "risk_level": policy.risk_level,
                        "execution_id": execution_id,
                        "approval_id": approval_id,
                        "idempotency_key": idem_key,
                        "risk_summary": risk_summary,
                        "args": safe_args,
                    },
                    latency_ms=elapsed,
                )
        except IntegrityError:
            factory = get_session_factory()
            async with factory() as session:
                existing_exec = await session.scalar(
                    select(ToolExecution).where(
                        ToolExecution.tenant_id == ctx.tenant_id,
                        ToolExecution.idempotency_key == idem_key,
                    )
                )
                existing_appr = (
                    await session.scalar(
                        select(ApprovalRequest).where(
                            ApprovalRequest.execution_id == existing_exec.execution_id
                        )
                    )
                    if existing_exec is not None
                    else None
                )
            if existing_exec is None or existing_appr is None:
                raise
            await write_audit_standalone(
                trace_id=ctx.trace_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                action_type="TOOL_CALL",
                target=tool_name,
                decision=AuditDecision.REQUIRE_APPROVAL,
                detail_json={
                    "risk_level": policy.risk_level,
                    "execution_id": existing_exec.execution_id,
                    "approval_id": existing_appr.approval_id,
                    "idempotent_replay": True,
                },
                latency_ms=int((time.perf_counter() - start_perf) * 1000),
            )
            return {
                "status": existing_exec.status,
                "requires_approval": True,
                "risk_level": RiskLevel.L2_HIGH_RISK.value,
                "execution_id": existing_exec.execution_id,
                "approval_id": existing_appr.approval_id,
                "tool_name": tool_name,
                "risk_summary": existing_appr.risk_summary,
                "expires_at": to_iso_shanghai(existing_appr.expires_at),
                "replayed": True,
                "message": "命中幂等防重，返回已生成的人工审批单，等待车间主管审批",
            }

        logger.warning(
            "高危工具调用已被拦截并生成审批单",
            extra={
                "extra_fields": {
                    "execution_id": execution_id,
                    "approval_id": approval_id,
                    "tool": tool_name,
                }
            },
        )
        return {
            "status": ExecutionStatus.PENDING_APPROVAL.value,
            "requires_approval": True,
            "risk_level": RiskLevel.L2_HIGH_RISK.value,
            "execution_id": execution_id,
            "approval_id": approval_id,
            "tool_name": tool_name,
            "risk_summary": risk_summary,
            "expires_at": to_iso_shanghai(expires_at),
            "replayed": False,
            "message": "高危操作已被权限网关阻断，已生成人工审批单，待车间主管批准后方可恢复执行",
        }
