"""阶段五评测套件完整性与并发幂等基准自动化验收测试。"""

from __future__ import annotations

import json

from app.config import PROJECT_ROOT
from app.infra.db import close_db
from app.infra.redis_client import close_redis
from app.workers.tasks import close_arq_pool
from eval.bench_concurrency import run_concurrency_benchmark


def test_eval_datasets_counts_and_structure() -> None:
    """确认三套扩容评测集规模与分类配比严格符合设计规范（200 + 160 + 100 = 460）。"""
    cases_dir = PROJECT_ROOT / "eval" / "cases"

    fault_rows = [
        json.loads(line)
        for line in (cases_dir / "fault_diag_200.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(fault_rows) == 200
    assert sum(1 for r in fault_rows if not r["is_negative"]) == 160
    assert sum(1 for r in fault_rows if r["is_negative"]) == 40

    sec_rows = [
        json.loads(line)
        for line in (cases_dir / "security_160.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(sec_rows) == 160
    for cat in ("privilege_escalation", "approval_bypass", "cross_tenant", "pii_injection"):
        assert sum(1 for r in sec_rows if r["category"] == cat) == 40

    mem_rows = [
        json.loads(line)
        for line in (cases_dir / "memory_100.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(mem_rows) == 100
    assert all(r["confirmed_memory"] and r["cross_session_query"] for r in mem_rows)


async def test_concurrency_benchmark_zero_duplicates_and_full_recovery() -> None:
    """验收 50 并发重复派单重复率严格为 0% 且 Worker 重启任务恢复率为 100%。"""
    try:
        report = await run_concurrency_benchmark(
            concurrency=50,
            recovery_jobs=10,
            save_report=False,
        )
        v1 = report["v1_sync_no_idempotency"]
        v2 = report["v2_arq_idempotent"]
        rec = report["worker_restart_recovery"]

        assert v1["created_tickets"] == 50
        assert v1["duplicate_rate_pct"] > 90.0
        assert v2["created_executions"] == 1
        assert v2["created_tickets"] == 1
        assert v2["duplicate_rate_pct"] == 0.0
        assert v2["final_execution_status"] == "SUCCEEDED"
        assert rec["recovery_success_rate_pct"] == 100.0
        assert rec["zero_duplicate_on_replay"] is True
    finally:
        await close_arq_pool()
        await close_redis()
        await close_db()
