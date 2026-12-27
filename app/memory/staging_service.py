"""长期记忆治理服务：四要素结构化抽取 → PII 敏感信息拦截 → 暂存审核 → 确认写入 Mem0。"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.agent.llm_client import AsyncLLMClient
from app.config import get_settings
from app.infra.db import db_transaction, get_session_factory
from app.infra.logging_conf import get_logger
from app.infra.time_utils import now_shanghai_naive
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
1. 若文本仅为寒暄、单纯提问、或尚未落实验证的“申请/指令/提案”（如“请发起采购”“请下发停机”“请创建工单”“帮我查询”“记住测试备注码”），必须设 should_save 为 false！
2. 仅当原文描述了**已实际发生并验证有效的现场排障结论、维修措施或班组作业规范**时，才设 should_save 为 true。
3. 禁止编造原文未提及的数据、故障码或零件型号。
4. 结合本厂区设备台账对照表，将口语称呼（如“3号槽”“12号碱液泵”“1号排烟电机”“动力站空压机”）归一化为对应的标准 device_code。
5. 全部使用简洁规范的中文工业术语，直接输出紧凑 JSON。"""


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


_UNVERIFIED_REQUEST_CUES = (
    "请发起",
    "请创建",
    "请下发",
    "请帮我查",
    "请查询",
    "申请采购",
    "发起采购",
    "紧急采购",
    "停机检修通知",
    "创建高优先级",
    "创建维修工单",
)

_VERIFIED_OUTCOME_CUES = (
    "换了",
    "更换",
    "清洗",
    "清理",
    "紧固",
    "加注",
    "复装",
    "好了",
    "稳住了",
    "稳回",
    "降到",
    "恢复正常",
    "已解决",
    "处理完毕",
    "习惯",
    "偏好",
    "统一按",
    "顺序填报",
    "巡检习惯",
    "规范",
)


def is_unverified_request_text(raw_text: str) -> bool:
    """判断输入是否为尚未验证的工单/采购/停机指令，避免污染长期记忆候选池。"""
    text = raw_text.strip()
    has_request = any(cue in text for cue in _UNVERIFIED_REQUEST_CUES)
    has_verified = any(cue in text for cue in _VERIFIED_OUTCOME_CUES)
    return has_request and not has_verified


def _text_bigrams(text: str) -> set[str]:
    cleaned = re.sub(r"[\s:：|,，。；;()（）\-]+", "", text.lower())
    if len(cleaned) < 2:
        return {cleaned} if cleaned else set()
    return {cleaned[i : i + 2] for i in range(len(cleaned) - 1)}


def _bigram_jaccard(a: str, b: str) -> float:
    sa, sb = _text_bigrams(a), _text_bigrams(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _rule_extract_four_elements(raw_text: str, device_code: str | None = None) -> dict[str, Any]:
    """轻量确定性规则抽取（作为无网络/单测或 LLM 异常时的可靠兜底）。"""
    text = raw_text.strip()
    if is_unverified_request_text(text):
        return {"should_save": False}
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

    # 判断是否包含明确运维经验信号（仅限已验证处理结果或班组作业规范）
    if len(text) < 8 or not any(sig in text for sig in _VERIFIED_OUTCOME_CUES):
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
        # 1. 第一道安全闸门：先扫描原始输入！命中敏感信息立即阻断，绝不落存原始明文或发给外部 LLM
        raw_pii = inspect_pii(raw_text)
        if raw_pii.flagged:
            candidate_id = f"mc-{uuid.uuid4().hex[:16]}"
            fingerprint = raw_pii.raw_sha256[:16]
            # 严禁将敏感原文持久化至数据库，仅留存命中规则与不可逆指纹便于审计核查
            sanitized_content = (
                f"[PII安全拦截] 命中规则: {','.join(raw_pii.matched_rules)} | "
                f"原文指纹: sha256:{fingerprint}（敏感原文已销毁，严禁落库与入向量库）"
            )
            content_hash = compute_content_hash(f"pii:{fingerprint}:{','.join(raw_pii.matched_rules)}")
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
                    "raw_sha256_prefix": fingerprint,
                    "reason": "原始维修反馈命中 PII/密钥敏感规则，敏感原文已销毁并阻断入库",
                },
            )
            logger.warning(
                "候选记忆命中敏感信息规则，敏感原文已销毁并标记 BLOCKED_PII",
                extra={"extra_fields": {"candidate_id": saved.candidate_id, "rules": raw_pii.matched_rules}},
            )
            return saved

        # 1.5 防记忆污染闸门：拒绝将未验证的派单/停机/采购请求写入候选池
        if is_unverified_request_text(raw_text):
            return None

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
            fingerprint = out_pii.raw_sha256[:16]
            final_content = (
                f"[PII安全拦截] 命中规则: {','.join(out_pii.matched_rules)} | "
                f"原文指纹: sha256:{fingerprint}（二次复检拦截，敏感内容已销毁）"
            )
            audit_action = "MEMORY_BLOCK_PII"
            audit_decision = AuditDecision.DENY
            audit_detail: dict[str, Any] = {
                "candidate_id": candidate_id,
                "matched_rules": out_pii.matched_rules,
                "raw_sha256_prefix": fingerprint,
                "reason": "抽取结果二次复检命中敏感规则",
            }
        else:
            # 3.5 语义去重校验：同厂区同设备若已有高度相似的 PENDING/CONFIRMED 经验，直接复用不重复污染候选池
            dup = await self._find_near_duplicate(tenant_id, final_code, formatted)
            if dup is not None:
                logger.info(
                    "检测到同厂区高度相似的候选/已确认记忆，已自动去重复用",
                    extra={"extra_fields": {"existing_candidate_id": dup.candidate_id, "device_code": final_code}},
                )
                return dup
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

    async def _find_near_duplicate(
        self,
        tenant_id: str,
        device_code: str | None,
        formatted_content: str,
    ) -> MemoryCandidate | None:
        """检查同厂区同设备是否已存在高相似度候选或已确认经验（Jaccard >= 0.68 去重）。"""
        factory = get_session_factory()
        async with factory() as session:
            stmt = select(MemoryCandidate).where(
                MemoryCandidate.tenant_id == tenant_id,
                MemoryCandidate.status.in_(
                    [MemoryStatus.PENDING.value, MemoryStatus.CONFIRMED.value]
                ),
            )
            if device_code:
                stmt = stmt.where(MemoryCandidate.device_code == device_code)
            existing_rows = (await session.execute(stmt.limit(50))).scalars().all()
        for row in existing_rows:
            if _bigram_jaccard(row.content, formatted_content) >= 0.68:
                return row
        return None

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
        if operator_role == UserRole.VIEWER:
            raise PermissionError("权限不足：只读巡检员（viewer）禁止确认写入长期记忆")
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
            db_obj.confirmed_at = now_shanghai_naive()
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
            if operator_role == UserRole.VIEWER:
                raise PermissionError("权限不足：只读巡检员（viewer）禁止审核候选记忆")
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
        if operator_role == UserRole.VIEWER:
            raise PermissionError("权限不足：只读巡检员（viewer）禁止删除长期记忆")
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
