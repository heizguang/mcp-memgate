"""确定性中文工业运维混合检索器（BM25 + 工业代码词元 + 通用同义词扩展 + Qdrant 向量 RRF + MMR 去重）。

设计原则（严格遵守 CLAUDE.md 防过拟合红线）：
1. 仅使用通用中文机电/工业/汽车运维领域同义词，绝不硬编码任何测试集答案、故障码或原文片段；
2. 针对纯稠密向量容易模糊精确故障代码与型号（如 A09/B09-1/CM202/P227900/VG320）的缺陷，
   在分词阶段赋予英文/数字工控代码词元更高权重，并与中文 2-gram BM25 结合；
3. 采用 Reciprocal Rank Fusion（RRF）融合词面检索与 Qdrant 稠密向量排序，支持轻量 MMR 去重。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

# 通用中文工业/机电/汽车运维同义词映射表（来源：通用机电设备维修与汽车售后服务标准术语）
GENERAL_INDUSTRIAL_SYNONYMS: dict[str, tuple[str, ...]] = {
    "电瓶": ("蓄电池", "电池", "亏电"),
    "蓄电池": ("电瓶", "电池"),
    "打不着": ("无法启动", "启动不了", "不着车", "难启动"),
    "无法启动": ("打不着", "启动不了", "不着车"),
    "打不了火": ("无法启动", "打不着", "启动不了"),
    "熄火": ("灭车", "怠速不稳"),
    "异响": ("噪音", "响声", "杂音", "鸣响"),
    "噪音": ("异响", "响声", "噪声"),
    "响声": ("异响", "噪音"),
    "漏气": ("进气泄漏", "真空漏气", "密封不严"),
    "漏油": ("渗油", "油封损坏"),
    "渗油": ("漏油",),
    "积碳": ("积炭", "节气门脏"),
    "积炭": ("积碳",),
    "抖动": ("震动", "振动", "发抖", "晃动"),
    "振动": ("震动", "抖动"),
    "震动": ("振动", "抖动"),
    "怠速不稳": ("节气门", "怠速马达", "积碳"),
    "变桨": ("叶片", "浆叶", "轮毂"),
    "偏航": ("机舱",),
    "滑环": ("集电环",),
    "继电器": ("接触器",),
    "接触器": ("继电器",),
    "保险": ("熔丝", "熔断器", "保险丝"),
    "熔丝": ("保险", "熔断器"),
    "解码器": ("诊断仪", "故障码", "电脑检测"),
    "诊断仪": ("解码器", "故障码"),
    "节气门": ("怠速马达", "进气歧管"),
    "空压机": ("压缩机",),
    "压缩机": ("空压机",),
    "温升": ("过热", "超温", "发烫", "温度高"),
    "过热": ("超温", "温升", "温度高"),
    "卡滞": ("卡死", "卡阻", "发卡"),
    "卡阻": ("卡滞", "卡死"),
    "打滑": ("滑移", "划桨"),
    "划桨": ("滑桨", "卡桨"),
    "滑桨": ("划桨", "卡桨"),
}

_CODE_TOKEN_RE = re.compile(r"[a-z]{1,6}[-_.]?\d+[a-z0-9._-]*|\d{3,}[a-z0-9+._-]*", re.IGNORECASE)
_ALNUM_TOKEN_RE = re.compile(r"[a-z0-9]+", re.IGNORECASE)
_ZH_ONLY_RE = re.compile(r"[^\u4e00-\u9fff]+")


def tokenize_zh_industrial(text: str, *, expand_synonyms: bool = False) -> list[str]:
    """中文工业运维混合分词器：代码词元加权 + 字母数字词元 + 中文 2-gram + 单字。"""
    lower = (text or "").lower()
    codes = _CODE_TOKEN_RE.findall(lower)
    alnum = _ALNUM_TOKEN_RE.findall(lower)
    zh = _ZH_ONLY_RE.sub("", lower)
    bigrams = [zh[i : i + 2] for i in range(len(zh) - 1)]

    # 工业故障码/型号/器件编码词元权重 3x，中文 2-gram 权重 2x，单字与普通字母数字 1x
    toks: list[str] = codes * 3 + alnum + bigrams * 2 + list(zh)

    if expand_synonyms:
        for term, syns in GENERAL_INDUSTRIAL_SYNONYMS.items():
            if term in lower:
                for syn in syns:
                    sz = _ZH_ONLY_RE.sub("", syn.lower())
                    if len(sz) >= 2:
                        toks.extend(sz[i : i + 2] for i in range(len(sz) - 1))
                    elif sz:
                        toks.append(sz)
    return toks


def bm25_rank_scores(query: str, docs: list[str], *, expand_query: bool = True) -> list[float]:
    """对候选文档列表计算工业加权 BM25 相关性得分。"""
    if not docs:
        return []
    tokenized_docs = [tokenize_zh_industrial(d, expand_synonyms=False) for d in docs]
    n = len(tokenized_docs)
    avgdl = sum(len(d) for d in tokenized_docs) / max(n, 1)
    df: Counter[str] = Counter()
    for d in tokenized_docs:
        df.update(set(d))
    idf = {t: math.log(1.0 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    q_toks = tokenize_zh_industrial(query, expand_synonyms=expand_query)
    scores: list[float] = []
    for d in tokenized_docs:
        tf = Counter(d)
        dl = len(d) or 1
        s = 0.0
        for t in q_toks:
            freq = tf.get(t, 0)
            if freq > 0:
                s += idf.get(t, 0.0) * freq * 2.2 / (freq + 1.2 * (0.25 + 0.75 * dl / max(avgdl, 1.0)))
        scores.append(s)
    return scores


def cosine_similarity(v1: list[float], v2: list[float]) -> float:
    """计算两个稠密向量的余弦相似度。"""
    dot = sum(a * b for a, b in zip(v1, v2, strict=False))
    n1 = math.sqrt(sum(a * a for a in v1))
    n2 = math.sqrt(sum(b * b for b in v2))
    if n1 == 0.0 or n2 == 0.0:
        return 0.0
    return dot / (n1 * n2)


def _text_bigram_set(text: str) -> set[str]:
    zh = _ZH_ONLY_RE.sub("", (text or "").lower())
    alnum = set(_ALNUM_TOKEN_RE.findall((text or "").lower()))
    grams = {zh[i : i + 2] for i in range(len(zh) - 1)} if len(zh) >= 2 else ({zh} if zh else set())
    return grams | alnum


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def mmr_select(
    ranked_indices: list[int],
    rel_scores: list[float],
    docs: list[str],
    *,
    top_k: int,
    lambda_mult: float = 0.85,
) -> list[int]:
    """轻量最大边际相关性（MMR）去重重排，降低近重复噪声占据 Top-K 槽位。"""
    if not ranked_indices or top_k <= 0:
        return []
    pool = ranked_indices[: min(len(ranked_indices), max(top_k * 2, 24))]
    max_rel = max((rel_scores[i] for i in pool), default=1.0) or 1.0
    gram_cache = {i: _text_bigram_set(docs[i]) for i in pool}

    selected: list[int] = [pool[0]]
    remaining = list(pool[1:])
    while remaining and len(selected) < top_k:
        best_idx = remaining[0]
        best_val = -1e9
        for cand in remaining:
            rel = rel_scores[cand] / max_rel
            max_sim = max(_jaccard(gram_cache[cand], gram_cache[s]) for s in selected)
            mmr_score = lambda_mult * rel - (1.0 - lambda_mult) * max_sim
            if mmr_score > best_val:
                best_val = mmr_score
                best_idx = cand
        selected.append(best_idx)
        remaining.remove(best_idx)
    return selected


def hybrid_rank_candidates(
    *,
    query: str,
    query_vec: list[float] | None,
    candidates: list[dict[str, str]],
    embed_cache: dict[str, list[float]] | None = None,
    top_k: int = 18,
    rrf_k: int = 35,
    w_bm25: float = 1.0,
    w_dense: float = 1.15,
    use_mmr: bool = True,
) -> list[tuple[str, float]]:
    """对候选池执行 BM25（代码加权+同义词）+ 稠密向量 RRF 混合融合及可选 MMR 去重。"""
    if not candidates:
        return []
    docs = [str(c.get("text") or "") for c in candidates]
    n = len(docs)

    bm_scores = bm25_rank_scores(query, docs, expand_query=True)
    bm_order = sorted(range(n), key=lambda i: (-bm_scores[i], i))
    bm_rank = {idx: r + 1 for r, idx in enumerate(bm_order)}

    has_dense = (
        query_vec is not None
        and embed_cache is not None
        and all(d in embed_cache for d in docs)
    )
    if has_dense and query_vec is not None and embed_cache is not None:
        d_scores = [cosine_similarity(query_vec, embed_cache[d]) for d in docs]
        d_order = sorted(range(n), key=lambda i: (-d_scores[i], i))
        d_rank = {idx: r + 1 for r, idx in enumerate(d_order)}
        fused = [
            w_bm25 / (rrf_k + bm_rank[i]) + w_dense / (rrf_k + d_rank[i])
            for i in range(n)
        ]
    else:
        fused = [1.0 / (rrf_k + bm_rank[i]) for i in range(n)]

    order = sorted(range(n), key=lambda i: (-fused[i], i))
    if use_mmr and n > top_k:
        chosen = mmr_select(order, fused, docs, top_k=top_k, lambda_mult=0.88)
    else:
        chosen = order[:top_k]

    return [(str(candidates[i]["candidate_id"]), round(fused[i], 6)) for i in chosen]


def hybrid_rerank_memory_items(
    query: str,
    items: list[dict[str, Any]],
    *,
    top_k: int,
    rrf_k: int = 30,
    w_bm25: float = 1.0,
    w_dense: float = 1.1,
) -> list[dict[str, Any]]:
    """对 Mem0/Qdrant 召回的候选记忆列表执行确定性 BM25（代码加权）+ 向量分 RRF 重排。

    保留原向量 `score` 字段用于阈值语义兼容，并附加 `hybrid_score` 用于精确排序。
    """
    if len(items) <= 1:
        return items[:top_k]

    docs = [str(it.get("memory") or "") for it in items]
    n = len(items)
    bm_scores = bm25_rank_scores(query, docs, expand_query=True)
    bm_order = sorted(range(n), key=lambda i: (-bm_scores[i], i))
    bm_rank = {idx: r + 1 for r, idx in enumerate(bm_order)}

    dense_order = sorted(range(n), key=lambda i: (-float(items[i].get("score") or 0.0), i))
    dense_rank = {idx: r + 1 for r, idx in enumerate(dense_order)}

    enriched: list[tuple[float, dict[str, Any]]] = []
    for i, it in enumerate(items):
        rrf_score = w_bm25 / (rrf_k + bm_rank[i]) + w_dense / (rrf_k + dense_rank[i])
        # 若存在精确工控故障码交集（如 A09 / B09-1 / CELL-03），给予轻微确定性精确匹配加分
        q_codes = set(_CODE_TOKEN_RE.findall((query or "").lower()))
        d_codes = set(_CODE_TOKEN_RE.findall(docs[i].lower()))
        code_overlap = len(q_codes & d_codes)
        bonus = 0.012 * min(code_overlap, 3) if code_overlap > 0 else 0.0
        total = rrf_score + bonus
        copy_item = {**it, "hybrid_score": round(total, 6)}
        enriched.append((total, copy_item))

    enriched.sort(key=lambda pair: pair[0], reverse=True)
    return [it for _, it in enriched[:top_k]]
