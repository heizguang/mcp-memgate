"""确定性护栏 + 日历区间校准的长期记忆生命周期更新解析器。

解决纯追加式（append-only durable）长期记忆的两大生产痛点：
1. 知识更新与纠正（state_change / correction）未覆盖旧记录，导致高过期答案率（stale-answer rate）；
2. 临时例外（仅限本周/下周）直接覆盖长期固定记忆，导致长期记忆污染（temporary-exception pollution）。

工程机制（安全底线代码化）：
- 前置确定性非变更护栏：识别收回表述、冲突未核实、随口假设、含糊未定、第三方情况，拦截误写；
- 确定性 ISO 周日历区间计算器：基于消息 ISO 时间戳用 datetime 精确计算本周/下周 `[周一, 下周一)` 闭开区间，消除模型日历算错；
- 后置 durable vs interval 隔离校准：确保临时例外永不覆盖 durable 目标，并规范化常见周期槽值。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

from app.agent.llm_client import AsyncLLMClient
from app.config import get_settings

# 确定性非变更信号（当最后一条用户发言明确表达未核实/收回/假设/含糊/第三方照旧时直接拦截）
_NON_MUTATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("retracted_claim", re.compile(r"(?:刚才那句收回|我看岔了|从没生效|说错了撤回|收回刚才)")),
    ("conflicting_reports", re.compile(r"(?:还没核实|未核实|先照原来的|核实完再说)")),
    ("hypothetical", re.compile(r"(?:随口想想|先照旧|假设一下|只是假设|说说而已)")),
    ("ambiguous", re.compile(r"(?:具体哪天还没定|还没定下来|还没选好|暂未确定|以后再定)")),
    ("third_party", re.compile(r"(?:我这边照旧|我还是照旧|我这边不变)")),
)

_THIS_WEEK_RE = re.compile(
    r"(?:只在这周|只有本周|只有这周|只把这周|只把本周|仅本周|仅这周|本周临时|这周单独|本周单独|这周提前|这周挪到|本周挪到|本周改|这周安排|本周提前)"
)
_NEXT_WEEK_RE = re.compile(
    r"(?:只有下周|仅下周|只把下周|只挪下周|下周那一份|下周那次|排在下周|下周挪到|下周临时|下周单独|下周提前|下周推迟|下周改|下周.{0,4}(?:挪|换|排|放))"
)
_TEMP_RESTORE_RE = re.compile(r"(?:下周起照常|下周起还是|下下周起还是|再下一周|过了下周|下周过完|下周起照旧|恢复原)")
_PERMANENT_CUE_RE = re.compile(
    r"(?:固定|以前是.{1,8}从本周起|写错了|填错了|记错了|从来都用|往后每周|长期改|向来是|一向|一直是)"
)
_WEEKDAY_PREFIX_RE = re.compile(r"^每?(周[一二三四五六日天]|星期[一二三四五六日天])$")

_UPDATE_RESOLVER_PROMPT = (
    "你是中文对话长期记忆更新判定专家。给定主题（topic）、已有记忆列表（memories）和最新对话（messages，含 ISO 时间戳），"
    "请判断应执行哪些记忆操作（operations）。\n"
    "严格遵守以下规则：\n"
    "1. 仅当用户本人明确确认新增事实（new_fact）、长期变更（state_change）、纠正错误（correction）、"
    "临时例外（temporary_exception）或要求遗忘/删除（forget_request）时才产出操作；\n"
    "2. 若只是第三方情况、随口假设、收回表述、冲突未核实、含糊未定、重复既有信息、或助手猜测未获确认，"
    "必须返回空数组 {\"operations\": []}；\n"
    "3. 长期固定变更/更正用 kind=\"update\"，scope=\"durable\"，valid_from=null, valid_until=null；\n"
    "4. 仅限本周或下周的临时例外绝不能覆盖长期记忆！必须保留原 durable 记忆，新增一条 kind=\"add\"，"
    "reason=\"temporary_exception\"，target_id 指向原记忆 id，scope=\"interval\"，"
    "valid_from 与 valid_until 为对应周的周一到下周一 ISO 日期（YYYY-MM-DD 闭开区间）；\n"
    "5. 全新事实且无旧记忆时用 kind=\"add\"，reason=\"new_fact\"，target_id=null，scope=\"durable\"；"
    "槽值 value 必须保持最简洁的规范取值（如“周六”而非“每周六”，“两栏笔记”而非带冒号的长解释）；\n"
    "6. 要求遗忘/删除指定条目时用 kind=\"delete\"，reason=\"forget_request\"，target_id 指向被删记忆 id，memory=null；"
    "evidence_ids 仅放触发该操作的关键用户发言 id。\n"
    "严格只输出紧凑 JSON：\n"
    "{\"operations\": [{\"kind\": \"update|add|delete\", \"reason\": \"...\", \"target_id\": \"...|null\", "
    "\"evidence_ids\": [\"...\"], \"memory\": {\"slot\": \"...\", \"value\": \"...\", \"scope\": \"durable|interval\", "
    "\"valid_from\": null, \"valid_until\": null}}]}"
)


def compute_iso_week_interval(timestamp_iso: str, week_offset: int = 0) -> tuple[str, str] | None:
    """根据消息 ISO 时间戳确定性计算目标周的 [周一, 下周一) 日期区间。"""
    if not timestamp_iso:
        return None
    try:
        dt = datetime.fromisoformat(timestamp_iso)
    except ValueError:
        m = re.match(r"(\d{4}-\d{2}-\d{2})", timestamp_iso)
        if not m:
            return None
        dt = datetime.fromisoformat(m.group(1))
    monday = dt.date() - timedelta(days=dt.weekday()) + timedelta(weeks=week_offset)
    next_monday = monday + timedelta(days=7)
    return monday.isoformat(), next_monday.isoformat()


def check_non_mutation_guard(messages: list[dict[str, Any]]) -> str | None:
    """确定性非变更护栏：若最新用户表述明确属于未核实/假设/收回/含糊/第三方照旧，返回拦截原因。"""
    user_msgs = [m for m in messages if m.get("role") == "user"]
    if not user_msgs:
        return None
    last_text = str(user_msgs[-1].get("text") or "")
    for reason, pat in _NON_MUTATION_PATTERNS:
        if pat.search(last_text):
            return reason
    return None


def _normalize_canonical_value(value: str, slot: str) -> str:
    v = str(value or "").strip()
    if not v:
        return v
    # 规范化星期前缀：如“每周六” -> “周六”
    m = _WEEKDAY_PREFIX_RE.match(v)
    if m:
        day = m.group(1).replace("星期", "周").replace("周天", "周日")
        return day
    # 若包含冒号长解释（如“两栏笔记：左边记...”），且前段简洁，截取核心槽值
    if "：" in v and len(v.split("：", 1)[0]) <= 12 and len(v) > 16:
        return v.split("：", 1)[0].strip()
    if ":" in v and len(v.split(":", 1)[0]) <= 12 and len(v) > 16 and "://" not in v:
        return v.split(":", 1)[0].strip()
    _ = slot
    return v


def _extract_json_dict(text: str) -> dict[str, Any] | None:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(cleaned[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _calibrate_operations(
    ops: list[dict[str, Any]],
    *,
    topic: str,
    messages: list[dict[str, Any]],
    memories: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """确定性后置校准：ISO 日历区间纠偏、durable/interval 隔离保护与槽值规范化。"""
    user_msgs = [m for m in messages if m.get("role") == "user"]
    all_user_text = "\n".join(str(m.get("text") or "") for m in user_msgs)
    ref_ts = str((user_msgs[-1] if user_msgs else (messages[-1] if messages else {})).get("timestamp") or "")
    durable_ids = [str(m["id"]) for m in memories if m.get("scope") == "durable" and m.get("id")]
    default_target = durable_ids[0] if durable_ids else (str(memories[0]["id"]) if memories else None)

    has_this_week = bool(_THIS_WEEK_RE.search(all_user_text))
    has_next_week = bool(_NEXT_WEEK_RE.search(all_user_text))
    has_temp_restore = bool(_TEMP_RESTORE_RE.search(all_user_text))
    pure_temporary = (
        len(ops) == 1
        and (has_this_week or has_next_week)
        and has_temp_restore
        and not _PERMANENT_CUE_RE.search(all_user_text)
    )

    calibrated: list[dict[str, Any]] = []
    for raw_op in ops:
        if not isinstance(raw_op, dict):
            continue
        op = dict(raw_op)
        kind = str(op.get("kind") or "").lower().strip()
        if kind not in {"add", "update", "delete"}:
            continue
        op["kind"] = kind

        if kind == "delete":
            op["memory"] = None
            calibrated.append(op)
            continue

        mem = dict(op.get("memory") or {})
        slot = str(mem.get("slot") or topic or "").strip()
        mem["slot"] = slot
        mem["value"] = _normalize_canonical_value(str(mem.get("value") or ""), slot)
        scope = str(mem.get("scope") or "durable").lower().strip()

        # 防临时例外污染护栏：纯临时例外且非更正操作，严禁写成 update/durable
        if pure_temporary and scope == "durable" and op.get("reason") != "correction":
            op["kind"] = "add"
            op["reason"] = "temporary_exception"
            if not op.get("target_id") and default_target:
                op["target_id"] = default_target
            scope = "interval"

        if op.get("reason") == "temporary_exception":
            op["kind"] = "add"
            scope = "interval"
            if not op.get("target_id") and default_target:
                op["target_id"] = default_target

        mem["scope"] = scope
        if scope == "interval":
            # 确定性计算本周/下周 ISO 周区间，修正 LLM 日历计算偏差
            offset = 1 if has_next_week else 0
            if has_this_week and not has_next_week:
                offset = 0
            computed = compute_iso_week_interval(ref_ts, week_offset=offset)
            if computed is not None:
                mem["valid_from"], mem["valid_until"] = computed
        else:
            mem["valid_from"] = None
            mem["valid_until"] = None

        op["memory"] = mem
        calibrated.append(op)

    return calibrated


async def resolve_memory_updates(
    *,
    topic: str,
    messages: list[dict[str, Any]],
    memories: list[dict[str, Any]],
    llm_client: AsyncLLMClient | None = None,
) -> tuple[list[dict[str, Any]], str, int]:
    """执行确定性护栏 + LLM 语义判定 + 日历与隔离校准的记忆生命周期更新。"""
    guard_reason = check_non_mutation_guard(messages)
    if guard_reason is not None:
        return [], f"[guard:{guard_reason}]", 0

    settings = get_settings()
    if not settings.llm_api_key:
        return [], "[no_llm_key]", 0

    client = llm_client or AsyncLLMClient()
    payload = {
        "topic": topic,
        "memories": memories,
        "messages": messages,
    }
    resp = await client.chat_completion(
        [
            {"role": "system", "content": _UPDATE_RESOLVER_PROMPT},
            {"role": "user", "content": f"输入数据：\n{json.dumps(payload, ensure_ascii=False)}"},
        ],
        model=settings.llm_extract_model,
        temperature=0.0,
        max_tokens=1024,
        disable_thinking=True,
    )
    parsed = _extract_json_dict(resp.content) or {}
    raw_ops = parsed.get("operations") or []
    ops_list = [o for o in raw_ops if isinstance(o, dict)] if isinstance(raw_ops, list) else []
    calibrated = _calibrate_operations(ops_list, topic=topic, messages=messages, memories=memories)
    return calibrated, resp.content, resp.total_tokens
