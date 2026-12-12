"""Evaluator for the campaign agent.

Reviews every case of a run from evidence retrieval to the final decision:
  A. Hard checks (deterministic, every case): re-runs the verifier from scratch on the CSV
     row; output contract; metric values recomputed from the records; whether the trace
     retrieved the evidence the question calls for (A/B test, video segments, creative,
     peers); departures from the rule-based baseline; fallbacks.
  B. Sample accuracy (sample split only): allocation, unallocated amount, and whether a
     comparison / creative recommendation was given where the worked plan has one.
     The worked plans are used only to score, never fed to the agent as answers.
  C. LLM judge (optional, --judge): a cheap model scores whether the rationale and claims
     follow from the cited evidence and whether proposed tests are well specified.

Usage:
  python3 code/evaluation/main.py --split sample [--judge]
  python3 code/evaluation/main.py --split scored --judge     # writes evaluation/evaluation.md
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE))

from agent.data import DATASET, REPO_ROOT, load  # noqa: E402
from agent.metrics import baseline_allocation, candidates  # noqa: E402
from agent.planner import TRACE_DIR  # noqa: E402
from agent.verifier import check_json_cells, check_plan  # noqa: E402
from agent.writer import HEADER  # noqa: E402

KW = {
    "ab": re.compile(r"\b(a/b|test|comparison|experiment|arm|arms|finished test|completed)\b", re.I),
    "video": re.compile(r"\b(timestamp|opening|second|seconds|segment|video|cut|scene|shot|playback)", re.I),
    "creative": re.compile(r"\b(creative|copy|headline|image|still|video|opening|cta|brief|edit|caption|visual)", re.I),
    "peer": re.compile(r"\b(peer|competitor|rival|benchmark)", re.I),
    "test_prices": re.compile(r"\$\s?\d+[^.]*\b(per arm|each arm|per-arm|fee)", re.I),
}


def read_csv(path: Path) -> dict[str, dict]:
    with open(path, newline="", encoding="utf-8") as f:
        r = csv.DictReader(f)
        if r.fieldnames != HEADER:
            raise SystemExit(f"{path}: header mismatch {r.fieldnames}")
        return {row["case_id"]: row for row in r}


def row_to_plan(row: dict) -> dict:
    return {"allocations": json.loads(row["allocations_json"]),
            "unallocated_budget_usd": json.loads(row["unallocated_budget_usd"]),
            "decision_metrics": json.loads(row["decision_metrics_json"]),
            "creative_recommendations": json.loads(row["creative_recommendations_json"]),
            "comparisons": json.loads(row["comparisons_json"]),
            "evidence_refs": json.loads(row["evidence_refs_json"]),
            "rationale": row["rationale"]}


def layer_a(ds, cid: str, row: dict, trace: dict | None) -> dict:
    req = ds.requests[cid]
    q = req["question"]
    errors, warnings, steps = [], [], []
    errors += check_json_cells(row)
    plan = row_to_plan(row)
    cands = candidates(ds, cid)
    base = baseline_allocation(ds, cid, cands)
    v = check_plan(ds, cid, cands, plan, base)
    errors += v["errors"]
    warnings += v["warnings"]

    # Metric values recomputed from records.
    by_pair = {(c.scope_id, c.ad_id): c for c in cands}
    for m in plan["decision_metrics"]:
        c = by_pair.get((m["scope"]["scope_id"], m["ad_variant_id"]))
        if not c:
            errors.append(f"decision metric for unknown pair {m['ad_variant_id']}@{m['scope']['scope_id']}")
            continue
        sec = m.get("secondary", {})
        if c.sec_rate is not None and (sec.get("value") is None or abs(sec["value"] - c.sec_rate) > 0.01):
            errors.append(f"secondary value mismatch for {c.ad_id}@{c.scope_id}")
        if sec.get("meets_limit") != c.meets_limit:
            errors.append(f"meets_limit mismatch for {c.ad_id}@{c.scope_id}")
        if req["objective"] == "cost_per_outcome" and c.primary_value is not None:
            if abs((m["primary"].get("value") or 0) - c.primary_value) > 0.01:
                errors.append(f"primary value mismatch for {c.ad_id}@{c.scope_id}")
    steps.append(f"metrics: {len(plan['decision_metrics'])} rows checked against records")

    # Evidence retrieval, from the trace.
    if trace is None:
        errors.append("no agent trace")
    else:
        called = {c["tool"] for c in trace.get("tool_calls", [])}
        steps.append("tools: " + (", ".join(sorted(called)) or "none (evidence pack only)"))
        tool_ab = [x for x in trace.get("tool_calls", []) if x["tool"] == "get_ab_test"]
        has_ab = trace.get("evidence_pack_keys", {}).get("ab_tests_touching_this_case", 0) > 0
        if has_ab and KW["ab"].search(q) and not tool_ab:
            warnings.append("question references a test and one touches this case, but get_ab_test was not called")
        has_vid = trace.get("evidence_pack_keys", {}).get("deliveries_with_video_segments", 0) > 0
        if has_vid and KW["video"].search(q) and "get_video_segments" not in called:
            warnings.append("question concerns video timing but segments were not retrieved")
        if plan["creative_recommendations"] and "get_creative" not in called:
            warnings.append("creative recommendation without inspecting the creative")
        if KW["peer"].search(q) and "get_peer_benchmarks" not in called:
            warnings.append("question mentions peers but peer benchmarks were not retrieved")
        if trace.get("fallback_used"):
            warnings.append("fallback used: " + "; ".join(trace.get("post_processing", [])))
        if trace.get("error"):
            errors.append(f"agent error: {trace['error']}")
        steps.append(f"model calls {len(trace.get('usage', []))}, repairs {trace.get('repairs', 0)}")

    # Reasoning completeness.
    for c in plan["comparisons"]:
        if c["status"] == "proposed":
            rule = (c.get("decision_rule") or "").lower()
            if not (re.search(r"\d", rule) or "limit" in rule):
                warnings.append("proposed test decision rule does not state a threshold on the secondary limit")
            if KW["test_prices"].search(q) and "estimated_cost_usd" not in c:
                warnings.append("request gives test prices but the proposal has no cost estimate")
    if re.search(r"\b(test|experiment|a/b)\b", q, re.I) and re.search(r"\b(propose|design|sketch|specify|follow-up|recommend)\b", q, re.I) \
            and not any(c["status"] == "proposed" for c in plan["comparisons"]):
        warnings.append("question asks for a test design but none was proposed")

    # Decision.
    steps.append(f"allocated ${sum(a['allocation_usd'] for a in plan['allocations'])} of "
                 f"${req['budget_usd']}, {len(plan['allocations'])} placements")
    return {"errors": errors, "warnings": warnings, "steps": steps}


def layer_b(cid: str, row: dict, exp: dict) -> dict:
    def aset(s):
        return sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in json.loads(s))
    got_c, exp_c = json.loads(row["comparisons_json"]), json.loads(exp["comparisons_json"])
    return {
        "alloc_match": aset(row["allocations_json"]) == aset(exp["allocations_json"]),
        "unalloc_match": abs(float(row["unallocated_budget_usd"]) - float(exp["unallocated_budget_usd"])) < 0.01,
        "analyzed_expected": sum(c["status"] == "analyzed" for c in exp_c),
        "analyzed_got": sum(c["status"] == "analyzed" for c in got_c),
        "proposed_expected": sum(c["status"] == "proposed" for c in exp_c),
        "proposed_got": sum(c["status"] == "proposed" for c in got_c),
        "creative_expected": len(json.loads(exp["creative_recommendations_json"])),
        "creative_got": len(json.loads(row["creative_recommendations_json"])),
    }


JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "evidence_score": {"type": "integer", "enum": [1, 2, 3, 4, 5]},
        "reasoning_score": {"type": "integer", "enum": [1, 2, 3, 4, 5]},
        "decision_score": {"type": "integer", "enum": [1, 2, 3, 4, 5]},
        "issues": {"type": "array", "items": {"type": "string"}},
        "one_line": {"type": "string"},
    },
    "required": ["evidence_score", "reasoning_score", "decision_score", "issues", "one_line"],
    "additionalProperties": False,
}

JUDGE_SYSTEM = """You audit a media-allocation plan against the evidence it was built from. Be strict and specific.
Score 1-5 each:
- evidence: did the plan use the right records (correct scope, visible at the cutoff) and cite them?
- reasoning: do the stated numbers and creative claims follow from the evidence? Does any A/B finding credit only what the test isolates? Does a proposed test say what varies, what is held fixed, and a decision rule on both the primary metric and the secondary limit, with cost/timing when the request gives prices or dates?
- decision: does the allocation follow the client's objective, eligibility, caps, budget and secondary limit, and does it answer what the question actually asked?
Allocation rules the plan must follow (do NOT flag a plan for following them):
- Amounts are booked against REMAINING budget and caps. Observed past spend is evidence of cost per outcome, not a cap: an allocation larger than a past delivery's spend is fine.
- Fund only eligible scopes of this case, only ads with a confirmed qualifying outcome and a confirmed secondary result that meets the limit (inclusive operators pass on equality). Pending, unavailable or failing results are not funded.
- Fill the best passing candidate first up to min(ad limit, scope cap room, budget left); the next passing ad in the same scope may take leftover room. Leaving budget unallocated is correct when caps or limits bind.
- Proposed test costs are not part of unallocated_budget_usd.
- Deterministic checks have already verified caps, eligibility, budget arithmetic and metric values; HARD_CHECKS below reports their result. Focus on whether the narrative, comparisons, creative claims and citations are accurate and answer the question.
List concrete issues (empty if none). one_line: a one-sentence verdict reason."""


def judge(llm, ds, cid: str, row: dict, trace: dict | None, hard: dict) -> dict:
    from agent.tools import CaseTools
    t = CaseTools(ds, cid, {"cards": {}})
    pack = t.evidence_pack()
    pack.pop("campaign_brief", None)
    extra = []
    if trace:
        for c in trace.get("tool_calls", [])[:8]:
            extra.append({"tool": c["tool"], "args": c["args"]})
    content = ("EVIDENCE (filtered to the cutoff):\n" + json.dumps(pack, default=str, separators=(",", ":"))
               + "\n\nTOOLS THE AGENT CALLED:\n" + json.dumps(extra)
               + "\n\nHARD_CHECKS:\n" + json.dumps({"errors": hard["errors"], "warnings": hard["warnings"]})
               + "\n\nPLAN ROW:\n" + json.dumps({k: row[k] for k in HEADER if k != "decision_metrics_json"},
                                                 ensure_ascii=False))
    out, usage = llm.structured(content, JUDGE_SCHEMA, purpose="judge", max_tokens=4000, system=JUDGE_SYSTEM)
    return {**out, "usage": usage}


def verdict(a: dict, j: dict | None) -> str:
    """FAIL only on deterministic hard errors (client limits, contract, cutoff, citations).
    Soft-check warnings or a judge score <= 3 give WARN for human review."""
    if a["errors"]:
        return "FAIL"
    if a["warnings"] or (j and min(j["evidence_score"], j["reasoning_score"], j["decision_score"]) <= 3):
        return "WARN"
    return "PASS"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=["sample", "scored"], default="scored")
    ap.add_argument("--csv", help="defaults to ./output.csv (scored) or code/sample_output.generated.csv")
    ap.add_argument("--judge", action="store_true")
    ap.add_argument("--judge-model", default="claude-haiku-5-5")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--out", help="defaults to code/evaluation/evaluation.md (scored) or evaluation_sample.md")
    args = ap.parse_args()

    ds = load()
    ids = ds.case_ids(args.split)
    path = Path(args.csv) if args.csv else (REPO_ROOT / "output.csv" if args.split == "scored"
                                            else CODE / "sample_output.generated.csv")
    rows = read_csv(path)
    missing = [c for c in ids if c not in rows]
    extra = [c for c in rows if c not in ids]
    traces = {c: json.loads((TRACE_DIR / f"{c}.json").read_text(encoding="utf-8"))
              for c in ids if (TRACE_DIR / f"{c}.json").exists()}
    present = [c for c in ids if c in rows]
    A = {c: layer_a(ds, c, rows[c], traces.get(c)) for c in present}

    B = {}
    if args.split == "sample":
        with open(DATASET / "sample_output.csv", newline="", encoding="utf-8") as f:
            exp = {r["case_id"]: r for r in csv.DictReader(f)}
        B = {c: layer_b(c, rows[c], exp[c]) for c in present if c in exp}

    J = {}
    judge_usage = []
    if args.judge:
        from agent.llm import LLM
        llm = LLM(model=args.judge_model, effort="low")
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = {c: ex.submit(judge, llm, ds, c, rows[c], traces.get(c), A[c]) for c in present}
            for c, f in futs.items():
                try:
                    J[c] = f.result()
                    judge_usage.append(J[c]["usage"])
                except Exception as e:  # noqa: BLE001 - recorded in the report
                    A[c]["warnings"].append(f"judge failed: {e}")

    V = {c: verdict(A[c], J.get(c)) for c in present}
    n = len(present)
    lines = [f"# Evaluation report ({args.split} split)", "",
             f"Run file: `{path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path}`. "
             f"Cases expected {len(ids)}, present {n}, missing {len(missing)}, unexpected {len(extra)}.", "",
             "## How each case is reviewed", "",
             "- **Evidence**: the trace's tool calls are checked against what the question needs (A/B test, video "
             "segments, creative, peers); every cited source must exist, belong to this case or campaign, and be "
             "reported on or before `as_of`.",
             "- **Reasoning**: decision metrics are recomputed from the raw records; analyzed comparisons must use a "
             "recorded test visible at the cutoff; proposed tests need arms, varied, held-fixed, a decision rule, and "
             "cost/budget fit when prices are given.",
             "- **Decision**: allocations are re-checked for eligibility, ad and scope caps, budget, exact "
             "unallocated amount, and a confirmed passing secondary metric; departures from the rule-based baseline "
             "are flagged for review." + (" An LLM judge also scores evidence, reasoning and decision 1-5." if args.judge else ""),
             "- **Verdict**: FAIL = a deterministic hard check failed; WARN = a soft check flagged something or the "
             "judge scored any dimension 3 or lower; PASS otherwise.", "",
             "## Summary", "",
             f"| Verdict | Cases |", "|---|---:|"]
    for k in ("PASS", "WARN", "FAIL"):
        lines.append(f"| {k} | {sum(v == k for v in V.values())} |")
    lines += ["", f"- Cases with hard errors: {sum(bool(A[c]['errors']) for c in present)}",
              f"- Cases with warnings: {sum(bool(A[c]['warnings']) for c in present)}",
              f"- Fallbacks used: {sum(1 for c in present if traces.get(c, {}).get('fallback_used'))}",
              f"- Departures from rule-based baseline: "
              f"{sum(any('baseline' in w for w in A[c]['warnings']) for c in present)}"]
    if J:
        for k in ("evidence_score", "reasoning_score", "decision_score"):
            vals = [J[c][k] for c in J]
            lines.append(f"- Judge mean {k.replace('_score', '')}: {sum(vals) / len(vals):.2f}")
        jc = sum(u["cost_usd"] for u in judge_usage)
        lines.append(f"- Judge cost: {len(judge_usage)} calls, ${jc:.4f} ({args.judge_model}); not part of the "
                     f"agent run in usage_report.md")
    if B:
        nb = len(B)
        lines += ["", "## Sample accuracy (worked plans)", "",
                  f"- Allocation exact match: {sum(b['alloc_match'] for b in B.values())}/{nb}",
                  f"- Unallocated match: {sum(b['unalloc_match'] for b in B.values())}/{nb}",
                  f"- Analyzed comparisons given where expected: "
                  f"{sum(b['analyzed_got'] >= b['analyzed_expected'] for b in B.values() if b['analyzed_expected'])}"
                  f"/{sum(1 for b in B.values() if b['analyzed_expected'])}",
                  f"- Proposed tests given where expected: "
                  f"{sum(b['proposed_got'] >= b['proposed_expected'] for b in B.values() if b['proposed_expected'])}"
                  f"/{sum(1 for b in B.values() if b['proposed_expected'])}",
                  f"- Creative recommendations given where expected: "
                  f"{sum(b['creative_got'] > 0 for b in B.values() if b['creative_expected'])}"
                  f"/{sum(1 for b in B.values() if b['creative_expected'])}",
                  f"- Extra comparisons/creative where the worked plan has none: "
                  f"{sum(1 for b in B.values() if (b['proposed_got'] + b['analyzed_got'] and not b['proposed_expected'] + b['analyzed_expected']) or (b['creative_got'] and not b['creative_expected']))}"]
    lines += ["", "## Verdicts", "", "| case_id | verdict | evidence | reasoning | decision | reason | steps |",
              "|---|---|---|---|---|---|---|"]
    for c in present:
        a, j = A[c], J.get(c)
        reason = "; ".join(a["errors"][:3] + a["warnings"][:3])
        if j:
            reason = (reason + " | " if reason else "") + j["one_line"]
            if j["issues"]:
                reason += " Issues: " + "; ".join(j["issues"][:2])
        if c in B:
            b = B[c]
            reason += f" | sample: alloc {'match' if b['alloc_match'] else 'MISMATCH'}"
        reason = (reason or "All checks passed.").replace("|", "/").replace("\n", " ")
        sc = (lambda k: str(j[k]) if j else "-")
        lines.append(f"| {c} | {V[c]} | {sc('evidence_score')} | {sc('reasoning_score')} | {sc('decision_score')} | "
                     f"{reason} | {'; '.join(a['steps'])} |")
    if missing:
        lines += ["", "Missing case_ids: " + ", ".join(missing)]
    out = Path(args.out) if args.out else CODE / "evaluation" / (
        "evaluation.md" if args.split == "scored" else "evaluation_sample.md")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:40]))
    print(f"... wrote {out}")


if __name__ == "__main__":
    main()
