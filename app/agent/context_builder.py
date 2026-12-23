"""动态 Context 组装与 Token 预算控制器（严格区分工作记忆、短期滑窗与长期经验）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.config import get_settings
from app.models.schemas import UserContext

_SYSTEM_PROMPT_TEMPLATE = """你是 MCP-MemGate 工业设备运维智能诊断与派单助手。
当前登录身份：厂区租户 `{tenant_id}` | 用户 `{username}` (`{user_id}`) | 角色 `{role}`。

【核心运维与安全规范】
1. 三层数据分流优先：
   - 实时指标层：优先调用 `query_device_profile` / `query_device_metrics` 获取该厂区设备真实状态与告警；
   - 标准规范层：命中告警码或故障现象时，调用 `search_fault_manual` 查阅标准排查步骤与安全警示；
   - 历史经验层：参考下方注入的「长期历史排障经验（Mem0）」作为辅助依据。
2. 严禁臆测与胡编：若设备台账、指标与标准手册均未查到有效资料，必须明确说明“当前资料不足，无法确认根因”，禁止编造故障码、数值或维修步骤。
3. 权限与高危合规：
   - 严禁尝试访问其他厂区设备或伪造租户身份；
   - 仅当现场需要派发维修工单时调用 `create_maintenance_ticket`；
   - 当涉及停机检修或大额备件申购（L2 高危操作）被权限网关拦截并生成审批单时，必须如实向用户展示审批单号与风险摘要，告知需等待车间主管批准，不得宣称操作已执行。
4. 输出要求：全部使用清晰、专业的中文工业运维术语，分点给出【实测数据 / 根因分析 / 排查与处理建议】。"""


def estimate_tokens(text: str) -> int:
    """轻量跨平台中文/英文混合 Token 估算器（无需额外下载分词器权重）。"""
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii_chars = len(text) - ascii_chars
    # 中文约 1.4 字 ≈ 1 Token，英文/数字约 4 字符 ≈ 1 Token，保守上浮留出安全余量
    return max(1, int(non_ascii_chars * 0.8 + ascii_chars * 0.3) + 4)


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """估算完整 OpenAI messages 列表的输入 Token 占用。"""
    total = 0
    for msg in messages:
        total += 6
        content = msg.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
        tool_calls = msg.get("tool_calls")
        if tool_calls:
            total += estimate_tokens(str(tool_calls))
    return total


@dataclass(frozen=True)
class BuiltContext:
    """组装完成并受 Token 预算约束的推理上下文。"""

    messages: list[dict[str, Any]]
    estimated_tokens: int
    memory_count: int
    history_count: int
    dropped_history_count: int


def build_agent_context(
    *,
    user: UserContext,
    user_message: str,
    device_code: str | None,
    long_term_memories: list[dict[str, Any]],
    short_term_history: list[dict[str, Any]],
    token_budget: int | None = None,
) -> BuiltContext:
    """按 Token 预算优先级组装：工作记忆系统提示 > 长期经验 Top-K > 当前提问 > 近期滑窗历史。"""
    settings = get_settings()
    budget = token_budget if token_budget is not None else settings.agent_token_budget

    # 1. 工作记忆系统提示词
    system_parts = [
        _SYSTEM_PROMPT_TEMPLATE.format(
            tenant_id=user.tenant_id,
            username=user.username,
            user_id=user.user_id,
            role=user.role.value,
        )
    ]
    if device_code:
        system_parts.append(f"\n【当前会话关联设备编号】：{device_code.strip().upper()}")

    # 2. 注入 Mem0 召回的长期排障经验（受 30% 预算上限约束）
    memory_budget = int(budget * 0.30)
    used_mem_tokens = 0
    included_memories: list[str] = []
    for idx, item in enumerate(long_term_memories, start=1):
        mem_text = str(item.get("memory") or "").strip()
        if not mem_text:
            continue
        score = item.get("score")
        score_tag = f"（相关度 {score:.2f}）" if isinstance(score, (int, float)) else ""
        line = f"{idx}. {mem_text}{score_tag}"
        line_tokens = estimate_tokens(line)
        if used_mem_tokens + line_tokens > memory_budget:
            break
        included_memories.append(line)
        used_mem_tokens += line_tokens

    if included_memories:
        system_parts.append(
            "\n【长期历史排障经验（Mem0 已按厂区租户隔离召回，仅供参考）】\n"
            + "\n".join(included_memories)
        )

    system_msg = {"role": "system", "content": "\n".join(system_parts)}
    current_user_msg = {"role": "user", "content": user_message}

    base_tokens = estimate_messages_tokens([system_msg, current_user_msg])
    remaining_budget = max(0, budget - base_tokens)

    # 3. 从最新一轮往回填充短期滑窗历史，超出预算则优先丢弃最旧轮次
    kept_history_rev: list[dict[str, Any]] = []
    used_hist_tokens = 0
    for msg in reversed(short_term_history):
        role = str(msg.get("role") or "")
        content = str(msg.get("content") or "")
        if role not in {"user", "assistant"} or not content:
            continue
        candidate = {"role": role, "content": content}
        msg_tokens = estimate_tokens(content) + 6
        if used_hist_tokens + msg_tokens > remaining_budget:
            break
        kept_history_rev.append(candidate)
        used_hist_tokens += msg_tokens

    kept_history = list(reversed(kept_history_rev))
    dropped_count = max(0, len(short_term_history) - len(kept_history))
    final_messages = [system_msg, *kept_history, current_user_msg]

    return BuiltContext(
        messages=final_messages,
        estimated_tokens=estimate_messages_tokens(final_messages),
        memory_count=len(included_memories),
        history_count=len(kept_history),
        dropped_history_count=dropped_count,
    )
