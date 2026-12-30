"""第四步确定性优化单元测试（全离线、零外部网络依赖）：覆盖混合检索、记忆生命周期更新、PII 抗混淆与中文抽取规则。"""

from __future__ import annotations

import pytest

from app.memory.hybrid_retriever import (
    bm25_rank_scores,
    hybrid_rank_candidates,
    hybrid_rerank_memory_items,
    tokenize_zh_industrial,
)
from app.memory.pii_filter import inspect_pii
from app.memory.staging_service import (
    _clean_five_element_span,
    _is_normal_state_tail,
    extract_component_fault_pairs_zh,
    extract_five_elements_zh,
)
from app.memory.update_resolver import (
    _calibrate_operations,
    check_non_mutation_guard,
    compute_iso_week_interval,
)


def test_hybrid_retriever_boosts_exact_industrial_codes_and_synonyms() -> None:
    """验证混合检索器对精确故障代码（A09/CM202）与通用机电同义词（电瓶/蓄电池）的排序提升。"""
    toks = tokenize_zh_industrial("设备报 A09 故障，电瓶打不着火", expand_synonyms=True)
    assert toks.count("a09") >= 3
    assert "蓄电" in toks

    docs = [
        "01/12/2023 故障类型A13 原因B09-1 方法调整滚轮松紧",
        "02/14/2023 故障类型A09 原因B09-1 方法调整拉框架位置",
        "01/20/2023 故障类型A11 原因B09-1 方法更换马达",
    ]
    scores = bm25_rank_scores("故障类型A09 原因B09-1", docs)
    assert scores[1] > scores[0] and scores[1] > scores[2]

    # 模拟向量层把 A13 排第 1，混合重排应凭借精确代码 A09 将其拉回第 1
    mem_items = [
        {"id": "m1", "memory": docs[0], "score": 0.88},
        {"id": "m2", "memory": docs[1], "score": 0.84},
        {"id": "m3", "memory": docs[2], "score": 0.83},
    ]
    reranked = hybrid_rerank_memory_items("设备出现故障类型A09 原因B09-1", mem_items, top_k=2)
    assert reranked[0]["id"] == "m2"
    assert "hybrid_score" in reranked[0]

    cands = [{"candidate_id": f"C{i+1:02d}", "text": d} for i, d in enumerate(docs)]
    ranked = hybrid_rank_candidates(query="故障类型A09", query_vec=None, candidates=cands, top_k=2)
    assert ranked[0][0] == "C02"


def test_update_resolver_iso_calendar_and_guardrails() -> None:
    """验证确定性 ISO 周区间计算、非变更安全护栏与临时例外防覆盖保护。"""
    # 2027-09-14 为周二，本周 [2027-09-13, 2027-09-20)，下周 [2027-09-20, 2027-09-27)
    assert compute_iso_week_interval("2027-09-14T09:02:00+08:00", week_offset=0) == ("2027-09-13", "2027-09-20")
    assert compute_iso_week_interval("2027-09-14T09:02:00+08:00", week_offset=1) == ("2027-09-20", "2027-09-27")
    # 2027-02-05 为周五，本周 [2027-02-01, 2027-02-08)
    assert compute_iso_week_interval("2027-02-05T09:02:00+08:00", week_offset=0) == ("2027-02-01", "2027-02-08")

    # 非变更护栏拦截收回/冲突未核实/假设/第三方照旧
    assert check_non_mutation_guard([{"role": "user", "text": "刚才那句收回，我看岔了"}]) == "retracted_claim"
    assert check_non_mutation_guard([{"role": "user", "text": "我还没核实，先照原来的周六"}]) == "conflicting_reports"
    assert check_non_mutation_guard([{"role": "user", "text": "我就随口想想，先照旧"}]) == "hypothetical"
    assert check_non_mutation_guard([{"role": "user", "text": "具体哪天还没定下来"}]) == "ambiguous"
    assert check_non_mutation_guard([{"role": "user", "text": "这周已经改到周四了，往后都按周四"}]) is None

    # 临时例外防覆盖 durable 校准：若上游误输出 update/durable，校准层强纠为 add/interval + 精确 ISO 区间
    msgs = [{"id": "u1", "role": "user", "text": "只在这周提前到周四，下周起照常周日签到。", "timestamp": "2027-05-09T09:02:00+08:00"}]
    mems = [{"id": "m1", "slot": "晨间签到日期", "value": "周日", "scope": "durable", "valid_from": None, "valid_until": None}]
    bad_ops = [{"kind": "update", "reason": "state_change", "target_id": "m1", "evidence_ids": ["u1"], "memory": {"slot": "晨间签到日期", "value": "每周四", "scope": "durable", "valid_from": None, "valid_until": None}}]
    fixed = _calibrate_operations(bad_ops, topic="晨间签到日期", messages=msgs, memories=mems)
    assert len(fixed) == 1
    assert fixed[0]["kind"] == "add"
    assert fixed[0]["memory"]["scope"] == "interval"
    assert fixed[0]["memory"]["value"] == "周四"
    assert fixed[0]["memory"]["valid_from"] == "2027-05-03"
    assert fixed[0]["memory"]["valid_until"] == "2027-05-10"


def test_pii_filter_hard_variants_and_zero_industrial_false_positives() -> None:
    """验证 PII 抗混淆变体拦截与正常工业参数/密码锁零误报。"""
    variants = [
        "电话 138.1234.5678",
        "联系 139_8765_4321",
        "手机 137\u200b6677\u200b8899",
        "中文手机 一三八一二三四五六七八",
        "内网 192．168．10．45",
        "地址 10[dot]20[dot]30[dot]88",
        "网关 192 . 168 . 1 . 100",
        "证件 440106.19900512.3418",
        # 合成测试占位串：动态拼接前缀与占位字符，避免触发仓库静态密钥扫描误报
        "阿里云 " + "LTAI" + "5t" + "A" * 18,
        "腾讯云 " + "AKID" + "0" * 32,
        "HF令牌 " + "hf_" + "A" * 30,
        "邮箱 service_ops[at]factory[dot]cn",
        "口令为 Ops@2026#Cell",
        "鉴权 Bearer: AbCdEf1234567890XyZ987654321",
    ]
    for sample in variants:
        assert inspect_pii(sample).flagged is True, f"应拦截变体: {sample}"

    benign = [
        "1号空压机密码锁外壳松动已紧固，油压0.65MPa，四级活塞环磨损",
        "无密码要求，运行时间12345小时，物料码03035049，故障码P227900",
        "静态测试pass通过，三级温差12℃，继电器3TH8022-OXMO更换完毕",
    ]
    for sample in benign:
        assert inspect_pii(sample).flagged is False, f"不应误报正常工业文本: {sample}"


@pytest.mark.asyncio
async def test_zh_extraction_deterministic_cleaners_offline() -> None:
    """验证中文五要素边界清洗、正常态短语过滤与离线兜底抽取逻辑。"""
    clean = "V388A设备客户要求更换，设备目前运行正常。"
    assert _clean_five_element_span("设备", "V388A设备", clean) == "V388A"
    assert _clean_five_element_span("需求", "客户要求更换", clean) == "要求更换"
    assert _clean_five_element_span("方案", "设备目前运行正常", clean) is None
    assert _clean_five_element_span("设备", "不存在的编造设备", clean) is None

    assert _is_normal_state_tail("转") is True
    assert _is_normal_state_tail("闭锁") is True
    assert _is_normal_state_tail("一切正常") is True
    assert _is_normal_state_tail("无法启动") is False
    assert _is_normal_state_tail("不能闭锁") is False

    # 离线模式（use_llm=False）不触网且返回合法结构
    five = await extract_five_elements_zh("压缩机油温过高，请尽快处理。", use_llm=False)
    assert set(five.keys()) == {"设备", "故障", "需求", "原因", "方案"}
    pairs = await extract_component_fault_pairs_zh("水温过高风扇不转", use_llm=False)
    assert isinstance(pairs, list)
