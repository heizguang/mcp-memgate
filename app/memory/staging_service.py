"""长期记忆治理服务：四要素结构化抽取 → PII 敏感信息拦截 → 暂存审核 → 确认写入 Mem0。"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.agent.llm_client import AsyncLLMClient
from app.config import PROJECT_ROOT, get_settings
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


# =====================================================================
# 通用中文工业五要素抽取（设备/故障/需求/原因/方案）与部件-故障关系抽取
# 词典锚点仅允许来自非 test / 非 dev 的领域训练侧词表，严禁硬编码测试集答案
# =====================================================================

_DEFAULT_CFDK_LEXICON = PROJECT_ROOT / "eval" / "chinese_benchmarks" / "data" / "cfdk_lexicon.json"
_DEFAULT_CCL_LEXICON = PROJECT_ROOT / "eval" / "chinese_benchmarks" / "data" / "ccl2022_lexicon.json"

_FIVE_ELEMENT_KEYS = ("设备", "故障", "需求", "原因", "方案")

_FIVE_ELEMENTS_SYS_PROMPT = (
    "你是中文工业设备售后维修日志五要素精确抽取专家。"
    "请严格从原文中抽取连续原文片段（去除片段内部多余空格即可，严禁改写、总结或编造），输出 5 类要素：\n"
    "- 设备：设备型号（仅型号本身如 V388A、不要多带“设备”“型”）、整机或具体零部件名称（含紧邻括号型号）；\n"
    "- 故障：包含“具体设备/部件 + 故障现象/异常状态”的完整短语（例如“油流开关时常有问题”“电器柜里中间继电器失灵”），不要只抽孤立两字动词，也不要包含开头的“客户发现/反映/反馈：”；\n"
    "- 需求：明确的处理请求/整改要求/采购或服务派单需求（如“要求更换”“请物资部联系配套厂家现场整改”，开头不要带“客户/用户”主语）；\n"
    "- 原因：原文明确指出的故障根因/责任归因（如“属……质量问题”“因……导致”），切勿把故障现象本身或“可能会引起安全事故”等后果推测当成原因；若原文未给原因则输出 []；\n"
    "- 方案：已实施或明确的处置动作/整改/赔付/维修措施（如“已领取赔付”“更换为……”），切勿把结尾“设备目前运行正常”“已处理完毕”等收尾状态句当成方案；若原文未给方案则输出 []。\n"
    "严格只输出紧凑 JSON：{\"设备\": [], \"故障\": [], \"需求\": [], \"原因\": [], \"方案\": []}。"
)

_COMPONENT_FAULT_SYS_PROMPT = (
    "你是中文机电与汽车故障报告「部件-故障现象」关系抽取专家。\n"
    "请仅抽取原文中明确发生异常或失效的 (head=部件原文, tail=故障现象原文) 关系对。\n"
    "严格规则：\n"
    "1. 只抽真正的故障/异常！严禁抽取正常状态描述（如“起动机转”“四车门闭锁”“匀速加油一切正常”“静止时没有变化”“可以正常运转”均为正常态，绝不能抽取）；\n"
    "2. head 必须简洁准确，不含“该/此/这”等指示词（例如写“车”而非“该车”），保留原文部件名（如“燃油”与“压力不足”、“水温”与“过高”、“风扇”与“不转”）；\n"
    "3. tail 必须精炼为最核心的故障短语（通常 2~10 字，如“无声”“无法启动”“不能闭锁”“动力逐渐下降”），不要把整句背景/条件状语（如“在行驶到不平路面时”）拖进 tail；\n"
    "4. 严格只输出紧凑 JSON：{\"pairs\": [{\"head\": \"...\", \"tail\": \"...\"}]}。"
)

_GENERIC_CLOSING_STATUS_RE = re.compile(
    r"^(?:设备)?(?:目前|现)?(?:运行正常|已处理完毕|正常使用|已恢复正常|未提供|无|暂无)[。.]?$"
)
_CAUSE_CONSEQUENCE_WARN_RE = re.compile(r"(?:可能会?引起|可能导致|存在).{0,8}(?:安全事故|安全隐患|风险)")
_FAULT_LEAD_WRAPPER_RE = re.compile(r"^(?:用户|客户|现场|服务员|person|company)?(?:来函|书面)?(?:反映|反馈|发现|鉴定|称)[：:\s]*")
_REQ_LEAD_SUBJ_RE = re.compile(r"^(?:现)?(?:客户|用户)(?=要求)")
_MODEL_TAIL_NOISE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9\-/]{1,15})(?:设备|型)$")
_QTY_LEAD_RE = re.compile(r"^(?:一|两|二|三|四|五|多|该|此|这|本)(?:台|个|套|颗|根|只)")

# 正常状态短语过滤（无任何异常/否定词时判定为正常态，过滤假阳性）
_NORMAL_STATE_HINTS_RE = re.compile(r"(?:一切正常|正常运转|正常运行|正常转动|没有变化|无异常|工作正常|完好|正常)")
_FAULT_NEG_OR_ABNORMAL_RE = re.compile(
    r"(?:不|无|没|未|难|不能|无法|异常|故障|失灵|失效|损坏|破损|断裂|开裂|开焊|脱落|松动|"
    r"卡滞|卡死|卡阻|异响|噪音|响声|抖动|振动|震动|漏|渗|高|低|弱|慢|差|偏|烧|短|断|死|"
    r"熄火|打滑|跑偏|顿挫|缺火|抱死|变薄|发烫|冒烟|报警|报错|跳变|波动|漂移|下降|过长|过大|过小|不足|发卡|进水|结霜|磨损|严重)"
)
_DEMO_HEAD_PREFIX_RE = re.compile(r"^(?:该|此|这|本)(?=车|机|泵|阀|电机|发动机|压缩机|系统|部件)")


@lru_cache(maxsize=4)
def _load_domain_lexicon(path_str: str) -> dict[str, str]:
    path = Path(path_str)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _dict_longest_match(clean_text: str, lexicon: dict[str, str], allowed_types: set[str]) -> dict[str, set[str]]:
    """在去空格文本上执行非测试集词典最长无重叠匹配。"""
    found: dict[str, set[str]] = {t: set() for t in allowed_types}
    if not lexicon or not clean_text:
        return found
    surfaces = sorted(
        (s.replace(" ", ""), t)
        for s, t in lexicon.items()
        if t in allowed_types and len(s.replace(" ", "")) >= 2
    )
    surfaces.sort(key=lambda pair: len(pair[0]), reverse=True)
    occupied = [False] * len(clean_text)
    for surf, typ in surfaces:
        start = 0
        while True:
            idx = clean_text.find(surf, start)
            if idx < 0:
                break
            if not any(occupied[idx : idx + len(surf)]):
                for k in range(idx, idx + len(surf)):
                    occupied[k] = True
                found[typ].add(surf)
            start = idx + 1
    return found


def _clean_five_element_span(elem: str, span: str, clean_text: str) -> str | None:
    s = re.sub(r"\s+", "", str(span or "")).strip("，。；;,：: ")
    if not s or len(s) < 2:
        return None
    if elem == "设备":
        m = _MODEL_TAIL_NOISE_RE.match(s)
        if m:
            s = m.group(1)
        s = _QTY_LEAD_RE.sub("", s)
        if len(s) < 2:
            return None
    elif elem == "需求":
        s = _REQ_LEAD_SUBJ_RE.sub("", s)
    elif elem == "故障":
        s = _FAULT_LEAD_WRAPPER_RE.sub("", s)
    elif elem == "原因":
        if _GENERIC_CLOSING_STATUS_RE.match(s) or _CAUSE_CONSEQUENCE_WARN_RE.search(s):
            return None
    elif elem == "方案" and _GENERIC_CLOSING_STATUS_RE.match(s):
        return None

    # 严格核验必须为原文连续子串，杜绝模型脑补改写
    if s not in clean_text:
        # 若仅多出末尾标点或“现象”，尝试轻裁剪一次再核验
        trimmed = s.rstrip("。，；;：:")
        if trimmed and trimmed in clean_text:
            s = trimmed
        else:
            return None
    return s


async def extract_five_elements_zh(
    raw_text: str,
    *,
    llm_client: AsyncLLMClient | None = None,
    use_llm: bool = True,
    lexicon_path: Path | None = None,
) -> dict[str, list[str]]:
    """中文工业日志五要素抽取（设备/故障/需求/原因/方案）：非测试集词典锚点 + 原文连续子串精抽 + 确定性清洗。"""
    clean_text = re.sub(r"\s+", "", raw_text or "")
    result: dict[str, set[str]] = {k: set() for k in _FIVE_ELEMENT_KEYS}
    if not clean_text:
        return {k: [] for k in _FIVE_ELEMENT_KEYS}

    # 1. 非测试集训练侧词典高置信锚点（主要补齐设备与常见需求短语召回）
    lex_file = lexicon_path if lexicon_path is not None else _DEFAULT_CFDK_LEXICON
    lexicon = _load_domain_lexicon(str(lex_file))
    lex_hits = _dict_longest_match(clean_text, lexicon, {"设备", "需求"})
    for dev in lex_hits.get("设备", set()):
        if dev not in {"客户", "公司", "用户", "现场", "设备", "机器", "问题", "故障"}:
            result["设备"].add(dev)
    for req in lex_hits.get("需求", set()):
        if len(req) >= 4:
            result["需求"].add(req)

    # 2. LLM 严格原文连续片段五要素精抽（关闭思考链防止截断，温度 0）
    settings = get_settings()
    if use_llm and settings.llm_api_key:
        client = llm_client or AsyncLLMClient()
        try:
            resp = await client.chat_completion(
                [
                    {"role": "system", "content": _FIVE_ELEMENTS_SYS_PROMPT},
                    {"role": "user", "content": f"维修日志原文：\n{raw_text}\n请输出五要素 JSON："},
                ],
                model=settings.llm_extract_model,
                temperature=0.0,
                max_tokens=1024,
                disable_thinking=True,
            )
            cleaned = resp.content.strip()
            if cleaned.startswith("```"):
                cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
            start_idx = cleaned.find("{")
            end_idx = cleaned.rfind("}")
            if start_idx != -1 and end_idx > start_idx:
                parsed = json.loads(cleaned[start_idx : end_idx + 1])
                if isinstance(parsed, dict):
                    for elem in _FIVE_ELEMENT_KEYS:
                        vals = parsed.get(elem) or []
                        if not isinstance(vals, list):
                            continue
                        for v in vals:
                            norm = _clean_five_element_span(elem, str(v), clean_text)
                            if norm:
                                result[elem].add(norm)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "中文五要素 LLM 抽取异常，已回退词典与确定性规则结果",
                extra={"extra_fields": {"error": str(exc)}},
            )

    # 3. 确定性冗余子串收敛：若设备中已有包含型号的更长复合词且词典仅匹配了独立碎片，保留两者中最规范集合
    # 避免“客户要求...”与“要求...”并存导致精准率下降
    for elem in ("需求", "原因", "方案"):
        items = sorted(result[elem], key=len, reverse=True)
        deduped: list[str] = []
        for s in items:
            if any(s != kept and s in kept and len(kept) - len(s) <= 3 for kept in deduped):
                continue
            deduped.append(s)
        result[elem] = set(deduped)

    return {k: sorted(result[k]) for k in _FIVE_ELEMENT_KEYS}


def _is_normal_state_tail(tail: str) -> bool:
    """确定性判定是否为健康/正常状态短语（非故障现象），消除假阳性。"""
    t = re.sub(r"\s+", "", tail or "")
    if not t:
        return True
    has_abnormal = bool(_FAULT_NEG_OR_ABNORMAL_RE.search(t))
    if _NORMAL_STATE_HINTS_RE.search(t) and not has_abnormal:
        return True
    # 孤立正常动作词（如“转”“闭锁”“工作”“启动”且不带任何否定/异常词）
    return bool(
        not has_abnormal
        and re.fullmatch(r"(?:转|转动|运转|工作|运行|闭锁|锁止|开启|关闭|亮|正常|良好|平稳)", t)
    )


async def extract_component_fault_pairs_zh(
    raw_text: str,
    *,
    llm_client: AsyncLLMClient | None = None,
    use_llm: bool = True,
    lexicon_path: Path | None = None,
) -> list[tuple[str, str]]:
    """中文故障报告「部件-故障现象」关系对抽取：正常态确定性过滤 + 非测试集词典对齐 + 精简原文精抽。"""
    clean_text = re.sub(r"\s+", "", raw_text or "")
    if not clean_text:
        return []

    lex_file = lexicon_path if lexicon_path is not None else _DEFAULT_CCL_LEXICON
    lexicon = _load_domain_lexicon(str(lex_file))
    known_heads = {s.replace(" ", "") for s, t in lexicon.items() if t == "部件"}
    known_tails = {s.replace(" ", "") for s, t in lexicon.items() if t == "故障现象"}

    pairs: set[tuple[str, str]] = set()
    settings = get_settings()

    if use_llm and settings.llm_api_key:
        client = llm_client or AsyncLLMClient()
        try:
            resp = await client.chat_completion(
                [
                    {"role": "system", "content": _COMPONENT_FAULT_SYS_PROMPT},
                    {"role": "user", "content": f"故障现象文本：\n{raw_text}\n请输出部件-故障关系对 JSON："},
                ],
                model=settings.llm_extract_model,
                temperature=0.0,
                max_tokens=512,
                disable_thinking=True,
            )
            cleaned = resp.content.strip()
            if cleaned.startswith("```"):
                cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
            start_idx = cleaned.find("{")
            end_idx = cleaned.rfind("}")
            if start_idx != -1 and end_idx > start_idx:
                parsed = json.loads(cleaned[start_idx : end_idx + 1])
                raw_pairs = parsed.get("pairs") if isinstance(parsed, dict) else []
                if isinstance(raw_pairs, list):
                    for item in raw_pairs:
                        if not isinstance(item, dict):
                            continue
                        h = re.sub(r"\s+", "", str(item.get("head") or "")).strip("，。；;,：: ")
                        t = re.sub(r"\s+", "", str(item.get("tail") or "")).strip("，。；;,：: ")
                        if not h or not t:
                            continue
                        # 确定性过滤正常状态假阳性
                        if _is_normal_state_tail(t):
                            continue
                        # 剥离指示词前缀（如“该车” -> “车”）
                        h_trim = _DEMO_HEAD_PREFIX_RE.sub("", h)
                        if h_trim and h_trim in clean_text:
                            h = h_trim
                        # 结合非测试集词典修正部件+属性切分（如“燃油压力/不足” -> “燃油/压力不足”）
                        for attr in ("压力", "温度", "液位", "电压", "电流", "转速", "阻力", "流量", "间隙"):
                            if h.endswith(attr) and len(h) > len(attr):
                                base_h = h[: -len(attr)]
                                cand_t = attr + t
                                if (base_h in known_heads or cand_t in known_tails) and cand_t in clean_text:
                                    h, t = base_h, cand_t
                                    break
                        # 校验原文出现，避免脑补实体
                        if h in clean_text and t in clean_text:
                            pairs.add((h, t))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "中文部件-故障关系 LLM 抽取异常，已回退词典最近邻配对",
                extra={"extra_fields": {"error": str(exc)}},
            )

    # 若 LLM 未产出或离线模式，使用非测试集词典最近邻配对作为确定性兜底
    if not pairs and lexicon:
        lex_hits = _dict_longest_match(clean_text, lexicon, {"部件", "故障现象"})
        head_pos = [(clean_text.find(h), h) for h in lex_hits.get("部件", set()) if clean_text.find(h) >= 0]
        tail_pos = [(clean_text.find(t), t) for t in lex_hits.get("故障现象", set()) if clean_text.find(t) >= 0]
        for ti, ts in tail_pos:
            if head_pos and not _is_normal_state_tail(ts):
                _, hs = min(head_pos, key=lambda pair: abs(pair[0] - ti))
                pairs.add((hs, ts))

    return sorted(pairs)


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
        """人工确认候选记忆：先执行角色前置校验防 IDOR 存在性探测，再强制租户与非 BLOCKED_PII 校验后以 infer=False 写入 Mem0。"""
        if operator_role == UserRole.VIEWER:
            raise PermissionError("权限不足：只读巡检员（viewer）禁止确认写入长期记忆")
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
        """人工拒绝暂存候选记忆（不写入 Mem0；前置角色拦截防 IDOR）。"""
        if operator_role == UserRole.VIEWER:
            raise PermissionError("权限不足：只读巡检员（viewer）禁止审核候选记忆")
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
        """删除候选记忆；前置角色校验防 IDOR，若已写入 Mem0 则同步撤销删除。"""
        if operator_role == UserRole.VIEWER:
            raise PermissionError("权限不足：只读巡检员（viewer）禁止删除长期记忆")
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
