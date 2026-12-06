#!/usr/bin/env python3
"""交班凭证复查验收脚本：用现有样本先签发、再订正规程、回读这张单子的结论。

用法（在仓库根目录）：

    PYTHONPATH=src python3 scripts/recheck_handover_scenario.py [--state-dir DIR] [--json]

流程与四条台账纪律一一对应：
  1. 用 sample_data/interlock_fault_turns.json 的 ZPW-2000A 多轮样本签发凭证；
  2. 交班复查：原签发条文逐指纹比对，未变 -> CARRY_FORWARD（可沿用）；
  3. 晚到补证只追加留痕，不改写原签发依据；
  4. 同一 recheck_id 超时重试返回同一结论，不新增结论；
  5. 复查进行中提交规程订正（同 rule_id 改原文 + 乐观锁版本递增），
     中途结论被判 STALE_DURING_REVIEW（无效）；
  6. 回读原 CARRY_FORWARD 结论：订正后已失效，现行裁决为 RECHECK_REQUIRED；
  7. 新纪元下发起新复查 -> RECHECK_REQUIRED（须按订正后依据重新换据）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from railway_signal_rag.pipeline import SignalRagEngine  # noqa: E402
from railway_signal_rag.signal_rag_journal import VERDICT_LABELS_ZH  # noqa: E402


def _print_human(report: dict) -> None:
    print("=" * 78)
    print("排障台账 · 接班凭证复查演练（现有样本：DLG-ZPW-MULTITURN-01）")
    print("=" * 78)
    for chk in report["checks"]:
        mark = "PASS" if chk["passed"] else "FAIL"
        print(f"[{mark}] {chk['name']}")
        if chk["detail"]:
            print(f"       {chk['detail']}")

    voucher = report["voucher"]
    rb = report["readback_after_correction"]
    print("-" * 78)
    print(f"单子编号(凭证) : {voucher['voucher_id']}")
    print(f"签发引用条文   : {voucher['cited_rule_ids']}")
    print(f"订正规程目标   : {voucher['target_rule_id']}")
    print(f"签发纪元哈希   : {voucher['issued_revision_epoch_hash'][:24]}…")
    print(f"订正后纪元哈希 : {report['epochs']['after_correction']['revision_epoch_hash'][:24]}…")
    print("-" * 78)
    print("回读这张单子的结论（订正规程之后，按当前纪元实时裁决）：")
    print(f"  现行有效裁决 : {rb['effective_verdict']} —— {VERDICT_LABELS_ZH.get(rb['effective_verdict'], '')}")
    print(f"  允许直接沿用 : {rb['carry_forward_allowed']}")
    state_labels = {
        "UNCHANGED": "一致",
        "TEXT_CORRECTED": "原文已订正",
        "VERSION_CHANGED": "版本已变更",
        "ABOLISHED": "已废止",
        "WINDOW_CLOSED": "窗口已关闭",
        "MISSING": "条文缺失",
    }
    for chk in rb["basis_checks"]:
        label = state_labels.get(chk["state"], chk["state"])
        print(f"  - {chk['rule_id']}: {label}（reusable={chk['reusable']}）")
    print("  历史复查结论回读状态：")
    for st in rb["conclusion_states"]:
        c = st["conclusion"]
        print(
            f"  * recheck={c['recheck_id']} verdict={c['verdict']} "
            f"结论自身有效={c['valid']} 回读当前有效={st['currently_valid']} "
            f"现行投影={st['effective_verdict']}"
        )
    print("=" * 78)
    print(f"演练总判定 scenario_passed = {report['scenario_passed']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Voucher handover recheck acceptance scenario")
    parser.add_argument("--project-root", default=str(ROOT))
    parser.add_argument("--state-dir", default=None, help="SQLite WAL state directory（默认临时目录）")
    parser.add_argument("--json", action="store_true", help="Print full JSON report")
    args = parser.parse_args(argv)

    import tempfile

    state_dir = args.state_dir or tempfile.mkdtemp(prefix="railway_recheck_scenario_")
    engine = SignalRagEngine(project_root=args.project_root, state_dir=state_dir)
    report = engine.run_handover_recheck_scenario()

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)
        print(f"state_dir={state_dir}")
    return 0 if report["scenario_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
