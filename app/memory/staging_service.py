"""长期记忆治理服务：四要素结构化抽取 → PII 敏感信息拦截 → 暂存审核 → 确认写入 Mem0。"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.agent.llm_client import AsyncLLMClient
from app.config import get_settings
from app.infra.db import db_transaction, get_session_factory
from app.infra.logging_conf import get_logger
from app.mcp_gateway.audit import add_audit_log
from app.memory.mem0_adapter import Mem0Adapter, get_mem0_adapter
from app.memory.pii_filter import inspect_pii
from app.models.orm import Device, MemoryCandidate
from app.models.schemas import AuditDecision, MemoryStatus, UserRole

logger = get_logger(__name__)

_DEVICE_CODE_RE = re.compile(r"\b(?:CELL|PUMP|MOTOR|COMP|CONV)-[A-Z0-9]{2,6}\b", re.IGNORECASE)

_EXTRACT_SYSTEM_PROMPT = """你是工业设备运维知识治理专家。
请将现场工程师的口语化排障反馈或巡检经验，抽取为严格 JSON（不得输出任何额外说明或 Markdown 代码块）：
{
  "should_save": true,
  "device_code": "必须优先从提供的本厂区设备台账中匹配标准编号如 CELL-03、PUMP-12；无法匹配则填 null",
  "category": "fault_exp | preference | workflow | constraint",
  "fault_symptom": "精炼故障现象或场景说明",
  "root_cause": "精炼根因分类或依据",
  "resolution": "精炼处理措施或规范动作"
}
规则：
1. 若文本仅为寒暄、无实质运维经验或单纯提问，设 should_save 为 false。
2. 禁止编造原文未提及的数据、故障码或零件型号。
3. 结合本厂区设备台账对照表，将口语称呼（如“3号槽”“12号碱液泵”“1号排烟电机”“动力站空压机”）归一化为对应的标准 device_code。
4. 全部使用简洁规范的中文工业术语，直接输出紧凑 JSON。"""


async def load_tenant_device_catalog(tenant_id: str) -> list[dict[str, str]]:
    """从 MySQL 设备台账加载当前厂区设备对照清单，用于口语实体归一化。"""
    try:
        factory = get_session_factory()
        async with factory() as session:
            rows = (
                (
                    await session.execute(
                        select(Device).where(Device.tenant_id == tenant_id).order_by(Device.device_code)
                    )
                )
                .scalars()
                .all()
            )
        return [
            {
                "device_code": d.device_code,
                "device_name": d.device_name,
                "device_type": d.device_type,
                "workshop": d.workshop,
            }
            for d in rows
        ]
    except Exception:  # noqa: BLE001
        return []


def resolve_device_code_from_catalog(
    raw_text: str,
    catalog: list[dict[str, str]],
) -> str | None:
    """结合厂区设备台账将口语设备别称（如“1号排烟电机”“12号泵”“动力站空压机”）确定性归一化为标准编号。"""
    m = _DEVICE_CODE_RE.search(raw_text)
    if m:
        return m.group(0).upper()
    if not catalog:
        return None

    # 1. 精确设备全名匹配
    for item in catalog:
        if item["device_name"] in raw_text:
            return item["device_code"]

    # 2. 提取口语中的“数字+号”与设备类型关键词联合匹配（如 12号 + 泵 -> PUMP-12）
    num_match = re.search(r"(\d{1,2})\s*(?:号|到\d+号)", raw_text)
    type_aliases: dict[str, tuple[str, ...]] = {
        "电解槽": ("电解槽", "槽"),
        "离心泵": ("离心泵", "碱液泵", "冷却泵", "泵"),
        "高压电机": ("高压电机", "排烟电机", "电机"),
        "空压机": ("螺杆空压机", "空压机"),
        "传送带": ("皮带传送带", "传送带", "皮带机", "皮带"),
    }
    if num_match:
        num = int(num_match.group(1))
        for item in catalog:
            aliases = type_aliases.get(item["device_type"], (item["device_type"],))
            if any(a in raw_text for a in aliases) and (
                f"{num}号" in item["device_name"] or item["device_code"].endswith(f"-{num:02d}")
            ):
                return item["device_code"]

    # 3. 按所属车间 + 设备类型匹配（如“动力站” + “空压机” -> COMP-01）
    for item in catalog:
        aliases = type_aliases.get(item["device_type"], (item["device_type"],))
        if item["workshop"] in raw_text and any(a in raw_text for a in aliases):
            return item["device_code"]

    return None


def compute_content_hash(content: str) -> str:
    """计算标准化记忆正文的 SHA256 去重哈希。"""
    normalized = " ".join(content.strip().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def format_four_elements(
    *,
    device_code: str | None,
    fault_symptom: str,
    root_cause: str,
    resolution: str,
) -> str:
    """按平台统一规范拼接四要素标准化记忆正文。"""
    code = (device_code or "通用设备").strip().upper()
    return (
        f"设备编号: {code} | "
        f"故障现象: {fault_symptom.strip()} | "
        f"根因分类: {root_cause.strip()} | "
        f"处理措施: {resolution.strip()}"
    )


def _rule_extract_four_elements(raw_text: str, device_code: str | None = None) -> dict[str, Any]:
    """轻量确定性规则抽取（作为无网络/单测或 LLM 异常时的可靠兜底）。"""
    text = raw_text.strip()
    detected_code = device_code
    if not detected_code:
        m = _DEVICE_CODE_RE.search(text)
        if m:
            detected_code = m.group(0).upper()
        elif "3号" in text and ("电解槽" in text or "槽" in text):
            detected_code = "CELL-03"
        elif "12号" in text and "泵" in text:
            detected_code = "PUMP-12"
        elif "2号" in text and "泵" in text:
            detected_code = "PUMP-02"
        elif "2号" in text and "电机" in text:
            detected_code = "MOTOR-02"
        elif "2号" in text and "空压机" in text:
            detected_code = "COMP-02"
        elif "2号" in text and "传送带" in text:
            detected_code = "CONV-02"

    # 判断是否包含明确运维经验信号
    exp_signals = ("换了", "更换", "清洗", "清理", "紧固", "排", "加注", "修", "好了", "恢复", "习惯", "偏好", "规范", "降到", "稳回", "压差", "抖动", "告警", "故障")
    if len(text) < 8 or not any(sig in text for sig in exp_signals):
        return {"should_save": False}

    category = "fault_exp"
    if any(k in text for k in ("习惯", "偏好", "统一按", "顺序填报")):
        category = "preference"
    elif any(k in text for k in ("巡检", "流程", "先测", "再看")):
        category = "workflow"

    # 按中文标点粗拆现象、根因与措施
    clauses = [c.strip() for c in re.split(r"[，。；,;]+", text) if c.strip()]
    symptom = clauses[0] if clauses else text[:80]
    resolution = clauses[-1] if len(clauses) >= 2 else text[:100]
    root_cause = clauses[1] if len(clauses) >= 3 else "现场排查定位的设备异常或班组经验"

    return {
        "should_save": True,
        "device_code": detected_code,
        "category": category,
        "fault_symptom": symptom[:120],
        "root_cause": root_cause[:120],
        "resolution": resolution[:160],
    }


async def extract_structured_experience(
    raw_text: str,
    *,
    device_code: str | None = None,
    tenant_id: str | None = None,
    device_catalog: list[dict[str, str]] | None = None,
    use_llm: bool = True,
    llm_client: AsyncLLMClient | None = None,
) -> dict[str, Any]:
    """抽取四要素结构化经验：结合厂区设备台账实体归一化，优先使用轻量 LLM 并在异常时规则兜底。"""
    settings = get_settings()
    catalog = device_catalog
    if catalog is None and tenant_id:
        catalog = await load_tenant_device_catalog(tenant_id)
    catalog = catalog or []

    resolved_hint = (
        device_code.strip().upper()
        if device_code and device_code.strip()
        else resolve_device_code_from_catalog(raw_text, catalog)
    )

    if use_llm and settings.llm_api_key:
        client = llm_client or AsyncLLMClient()
        catalog_lines = [
            f"- {d['device_code']}: {d['device_name']}（{d['device_type']} / {d['workshop']}）"
            for d in catalog[:25]
        ]
        catalog_block = (
            "\n本厂区设备台账对照表：\n" + "\n".join(catalog_lines)
            if catalog_lines
            else ""
        )
        user_prompt = (
            f"设备线索：{resolved_hint or '未指定'}"
            f"{catalog_block}\n"
            f"原始反馈：{raw_text}"
        )
        try:
            resp = await client.chat_completion(
                [
                    {"role": "system", "content": _EXTRACT_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                model=settings.llm_extract_model,
                temperature=0.1,
                max_tokens=2048,
            )
            cleaned = resp.content.strip()
            if cleaned.startswith("```"):
                cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
            start_idx = cleaned.find("{")
            end_idx = cleaned.rfind("}")
            if start_idx != -1 and end_idx > start_idx:
                parsed = json.loads(cleaned[start_idx : end_idx + 1])
                if isinstance(parsed, dict) and "should_save" in parsed:
                    if not parsed.get("device_code") and resolved_hint:
                        parsed["device_code"] = resolved_hint
                    return parsed
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "LLM 四要素抽取失败，已降级为规则抽取",
                extra={"extra_fields": {"error": str(exc)}},
            )

    return _rule_extract_four_elements(raw_text, device_code=resolved_hint)


class MemoryStagingService:
    """“先抽取、再过滤、落暂存、人工确认后入 Mem0”全流程服务。"""

    def __init__(
        self,
        *,
        mem0_adapter: Mem0Adapter | None = None,
        llm_client: AsyncLLMClient | None = None,
    ) -> None:
        self._mem0 = mem0_adapter
        self._llm = llm_client

    def _get_mem0(self) -> Mem0Adapter:
        return self._mem0 or get_mem0_adapter()

    async def stage_from_text(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str,
        trace_id: str,
        raw_text: str,
        device_code: str | None = None,
        use_llm: bool = True,
    ) -> MemoryCandidate | None:
        """从口语反馈中抽取候选记忆并执行 PII 闸门校验，写入 `memory_candidates`。"""
        # 1. 第一道安全闸门：先扫描原始输入！命中敏感信息立即阻断，绝不发给外部 LLM 或入向量库
        raw_pii = inspect_pii(raw_text)
        if raw_pii.flagged:
            candidate_id = f"mc-{uuid.uuid4().hex[:16]}"
            sanitized_content = (
                f"[敏感信息已拦截，命中规则: {','.join(raw_pii.matched_rules)}] "
                f"{raw_pii.sanitized_text}"
            )
            content_hash = compute_content_hash(sanitized_content)
            candidate = MemoryCandidate(
                candidate_id=candidate_id,
                tenant_id=tenant_id,
                user_id=user_id,
                session_id=session_id,
                device_code=device_code.strip().upper() if device_code else None,
                category="fault_exp",
                content=sanitized_content,
                content_hash=content_hash,
                pii_flagged=1,
                status=MemoryStatus.BLOCKED_PII.value,
            )
            saved = await self._persist_candidate(
                candidate=candidate,
                trace_id=trace_id,
                audit_action="MEMORY_BLOCK_PII",
                audit_decision=AuditDecision.DENY,
                audit_detail={
                    "candidate_id": candidate_id,
                    "matched_rules": raw_pii.matched_rules,
                    "reason": "原始维修反馈命中 PII/密钥敏感规则，已阻断入库",
                },
            )
            logger.warning(
                "候选记忆命中敏感信息规则，已标记 BLOCKED_PII",
                extra={"extra_fields": {"candidate_id": saved.candidate_id, "rules": raw_pii.matched_rules}},
            )
            return saved

        # 2. 四要素标准化抽取（自动携带当前厂区设备台账执行实体归一化）
        extracted = await extract_structured_experience(
            raw_text,
            device_code=device_code,
            tenant_id=tenant_id,
            use_llm=use_llm,
            llm_client=self._llm,
        )
        if not extracted.get("should_save"):
            return None

        final_code = extracted.get("device_code") or device_code
        if isinstance(final_code, str):
            final_code = final_code.strip().upper() or None
        category = str(extracted.get("category") or "fault_exp").strip()
        if category not in {"fault_exp", "preference", "workflow", "constraint"}:
            category = "fault_exp"

        formatted = format_four_elements(
            device_code=final_code,
            fault_symptom=str(extracted.get("fault_symptom") or "设备运行异常"),
            root_cause=str(extracted.get("root_cause") or "现场排查定位原因"),
            resolution=str(extracted.get("resolution") or "已按规范完成处理"),
        )

        # 3. 第二道安全闸门：复检抽取后的标准化文本，防止模型幻觉带出敏感片段
        out_pii = inspect_pii(formatted)
        candidate_id = f"mc-{uuid.uuid4().hex[:16]}"
        if out_pii.flagged:
            status = MemoryStatus.BLOCKED_PII.value
            pii_flag = 1
            final_content = out_pii.sanitized_text
            audit_action = "MEMORY_BLOCK_PII"
            audit_decision = AuditDecision.DENY
            audit_detail: dict[str, Any] = {
                "candidate_id": candidate_id,
                "matched_rules": out_pii.matched_rules,
                "reason": "抽取结果二次复检命中敏感规则",
            }
        else:
            status = MemoryStatus.PENDING.value
            pii_flag = 0
            final_content = formatted
            audit_action = "MEMORY_STAGE"
            audit_decision = AuditDecision.ALLOW
            audit_detail = {
                "candidate_id": candidate_id,
                "device_code": final_code,
                "category": category,
            }

        candidate = MemoryCandidate(
            candidate_id=candidate_id,
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            device_code=final_code,
            category=category,
            content=final_content,
            content_hash=compute_content_hash(final_content),
            pii_flagged=pii_flag,
            status=status,
        )
        return await self._persist_candidate(
            candidate=candidate,
            trace_id=trace_id,
            audit_action=audit_action,
            audit_decision=audit_decision,
            audit_detail=audit_detail,
        )

    async def _persist_candidate(
        self,
        *,
        candidate: MemoryCandidate,
        trace_id: str,
        audit_action: str,
        audit_decision: AuditDecision,
        audit_detail: dict[str, Any],
    ) -> MemoryCandidate:
        """幂等落库候选记忆（按 uk_user_hash 自动去重）并追加审计日志。"""
        try:
            async with db_transaction() as session:
                session.add(candidate)
                add_audit_log(
                    session,
                    trace_id=trace_id,
                    tenant_id=candidate.tenant_id,
                    user_id=candidate.user_id,
                    action_type=audit_action,
                    target=candidate.candidate_id,
                    decision=audit_decision,
                    detail_json=audit_detail,
                )
                await session.flush()
                await session.refresh(candidate)
            return candidate
        except IntegrityError:
            factory = get_session_factory()
            async with factory() as session:
                existing = await session.scalar(
                    select(MemoryCandidate).where(
                        MemoryCandidate.tenant_id == candidate.tenant_id,
                        MemoryCandidate.user_id == candidate.user_id,
                        MemoryCandidate.content_hash == candidate.content_hash,
                    )
                )
            if existing is None:
                raise
            return existing

    async def confirm_candidate(
        self,
        *,
        tenant_id: str,
        operator_user_id: str,
        operator_role: UserRole,
        candidate_id: str,
        trace_id: str,
    ) -> MemoryCandidate:
        """人工确认候选记忆：强制校验租户与非 BLOCKED_PII 后以 infer=False 写入 Mem0。"""
        factory = get_session_factory()
        async with factory() as session:
            candidate = await session.scalar(
                select(MemoryCandidate).where(
                    MemoryCandidate.candidate_id == candidate_id,
                    MemoryCandidate.tenant_id == tenant_id,
                )
            )
        if candidate is None:
            raise LookupError(f"未找到候选记忆 {candidate_id}（或不属于当前厂区租户）")
        if operator_role != UserRole.ADMIN and candidate.user_id != operator_user_id:
            raise PermissionError("无权确认其他工程师的候选记忆")
        if candidate.status == MemoryStatus.BLOCKED_PII.value or candidate.pii_flagged:
            raise PermissionError("安全阻断：命中敏感信息规则的记忆（BLOCKED_PII）禁止写入 Mem0")
        if candidate.status == MemoryStatus.CONFIRMED.value and candidate.mem0_memory_id:
            return candidate
        if candidate.status != MemoryStatus.PENDING.value:
            raise ValueError(f"当前状态 {candidate.status} 不允许确认入库")

        # 写入前再次执行确定性 PII 复检，防止数据库被篡改后绕过
        recheck = inspect_pii(candidate.content)
        if recheck.flagged:
            raise PermissionError("安全阻断：入库前二次 PII 复检未通过，拒绝写入 Mem0")

        mem0_id = await self._get_mem0().add_confirmed_memory(
            tenant_id=candidate.tenant_id,
            user_id=candidate.user_id,
            content=candidate.content,
            device_code=candidate.device_code,
            category=candidate.category,
            candidate_id=candidate.candidate_id,
        )

        async with db_transaction() as session:
            db_obj = await session.scalar(
                select(MemoryCandidate).where(
                    MemoryCandidate.candidate_id == candidate_id,
                    MemoryCandidate.tenant_id == tenant_id,
                )
            )
            if db_obj is None:
                raise LookupError(f"候选记忆 {candidate_id} 已不存在")
            db_obj.status = MemoryStatus.CONFIRMED.value
            db_obj.mem0_memory_id = mem0_id
            db_obj.confirmed_at = datetime.now()
            add_audit_log(
                session,
                trace_id=trace_id,
                tenant_id=tenant_id,
                user_id=operator_user_id,
                action_type="MEMORY_COMMIT",
                target=mem0_id,
                decision=AuditDecision.ALLOW,
                detail_json={
                    "candidate_id": candidate_id,
                    "device_code": db_obj.device_code,
                    "category": db_obj.category,
                },
            )
            await session.flush()
            return db_obj

    async def reject_candidate(
        self,
        *,
        tenant_id: str,
        operator_user_id: str,
        operator_role: UserRole,
        candidate_id: str,
        trace_id: str,
    ) -> MemoryCandidate:
        """人工拒绝暂存候选记忆（不写入 Mem0）。"""
        async with db_transaction() as session:
            db_obj = await session.scalar(
                select(MemoryCandidate).where(
                    MemoryCandidate.candidate_id == candidate_id,
                    MemoryCandidate.tenant_id == tenant_id,
                )
            )
            if db_obj is None:
                raise LookupError(f"未找到候选记忆 {candidate_id}")
            if operator_role != UserRole.ADMIN and db_obj.user_id != operator_user_id:
                raise PermissionError("无权操作其他工程师的候选记忆")
            if db_obj.status == MemoryStatus.CONFIRMED.value:
                raise ValueError("已确认入库的记忆请通过删除接口撤销")
            db_obj.status = MemoryStatus.REJECTED.value
            add_audit_log(
                session,
                trace_id=trace_id,
                tenant_id=tenant_id,
                user_id=operator_user_id,
                action_type="MEMORY_REJECT",
                target=candidate_id,
                decision=AuditDecision.DENY,
                detail_json={"candidate_id": candidate_id},
            )
            await session.flush()
            return db_obj

    async def delete_candidate_and_memory(
        self,
        *,
        tenant_id: str,
        operator_user_id: str,
        operator_role: UserRole,
        candidate_id: str,
        trace_id: str,
    ) -> bool:
        """删除候选记忆；若已写入 Mem0 则同步从向量库中撤销删除。"""
        factory = get_session_factory()
        async with factory() as session:
            existing = await session.scalar(
                select(MemoryCandidate).where(
                    MemoryCandidate.candidate_id == candidate_id,
                    MemoryCandidate.tenant_id == tenant_id,
                )
            )
        if existing is None:
            raise LookupError(f"未找到候选记忆 {candidate_id}")
        if operator_role != UserRole.ADMIN and existing.user_id != operator_user_id:
            raise PermissionError("无权删除其他工程师的记忆")

        mem0_id = existing.mem0_memory_id
        if mem0_id:
            await self._get_mem0().delete_memory(mem0_id)

        async with db_transaction() as session:
            db_obj = await session.scalar(
                select(MemoryCandidate).where(
                    MemoryCandidate.candidate_id == candidate_id,
                    MemoryCandidate.tenant_id == tenant_id,
                )
            )
            if db_obj is not None:
                await session.delete(db_obj)
            add_audit_log(
                session,
                trace_id=trace_id,
                tenant_id=tenant_id,
                user_id=operator_user_id,
                action_type="MEMORY_DELETE",
                target=mem0_id or candidate_id,
                decision=AuditDecision.ALLOW,
                detail_json={"candidate_id": candidate_id, "mem0_memory_id": mem0_id},
            )
        return True
