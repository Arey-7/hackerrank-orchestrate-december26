"""CSV writer for output.csv: exact header, UTF-8, LF, compact single-line JSON cells."""
from __future__ import annotations

import csv
import json
from pathlib import Path

HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def _j(v) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def plan_to_row(case_id: str, plan: dict) -> dict:
    return {
        "case_id": case_id,
        "allocations_json": _j(plan["allocations"]),
        "unallocated_budget_usd": _j(plan["unallocated_budget_usd"]),
        "decision_metrics_json": _j(plan["decision_metrics"]),
        "creative_recommendations_json": _j(plan["creative_recommendations"]),
        "comparisons_json": _j(plan["comparisons"]),
        "evidence_refs_json": _j(plan["evidence_refs"]),
        "rationale": " ".join(plan["rationale"].split()),
    }


def write_csv(path: Path, rows: list[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=HEADER, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow(r)
