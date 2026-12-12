"""Planner agent: Claude tool-use loop over CaseTools, then deterministic assembly,
verification, one repair round, and baseline fallback. Writes one trace per case."""
from __future__ import annotations

import csv
import json
import re
import time
from pathlib import Path

from .data import DATASET, Dataset
from .llm import LLM, LLMError
from .metrics import Candidate, baseline_allocation
from .tools import TOOL_SCHEMAS, CaseTools
from .verifier import check_plan

CODE_DIR = Path(__file__).resolve().parents[1]
TRACE_DIR = CODE_DIR / "traces"
MAX_TURNS = 12
EXAMPLE_CASES = ["case_01", "case_32", "case_637"]

S = {"type": "string"}
NS = {"type": ["string", "null"]}
NN = {"type": ["number", "null"]}
NB = {"type": ["boolean", "null"]}
SL = {"type": "array", "items": S}


def _obj(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


PLAN_SCHEMA = _obj({
    "allocations": {"type": "array", "items": _obj({
        "ad_variant_id": S, "scope_id": S, "allocation_usd": {"type": "number"}})},
    "unit_value_by_ad": {"type": "array", "items": _obj({"ad_id": S, "value_usd": {"type": "number"}})},
    "allocation_note": S,
    "creative_recommendations": {"type": "array", "items": _obj({
        "ad_variant_id": NS, "element": S, "proposed_change": S, "reference": NS, "reason": S,
        "source_id": NS})},
    "comparisons": {"type": "array", "items": _obj({
        "status": {"type": "string", "enum": ["analyzed", "proposed"]},
        "comparison_id": NS, "arms": SL, "varied": SL, "held_fixed": SL,
        "finding": NS, "decision_rule": NS,
        "estimated_cost_usd": NN, "available_for_test_usd": NN,
        "fits_budget": NB, "fits_deadline": NB, "timing_note": NS})},
    "evidence_refs": {"type": "array", "items": _obj({"source_id": S, "detail": S})},
    "rationale": S,
})

OPTIONAL_COMPARISON_KEYS = ["finding", "decision_rule", "estimated_cost_usd", "available_for_test_usd",
                            "fits_budget", "fits_deadline", "timing_note"]


def build_system() -> str:
    """System prompt + worked narrative examples from the sample set (stable => cacheable)."""
    text = (CODE_DIR / "agent" / "prompts" / "system.md").read_text(encoding="utf-8")
    with open(DATASET / "sample_output.csv", newline="", encoding="utf-8") as f:
        rows = {r["case_id"]: r for r in csv.DictReader(f)}
    with open(DATASET / "sample_marketing_requests.csv", newline="", encoding="utf-8") as f:
        qs = {r["case_id"]: r["question"] for r in csv.DictReader(f)}
    parts = [text]
    for cid in EXAMPLE_CASES:
        r = rows[cid]
        parts.append(
            f"\n## Example ({cid})\nQuestion: {qs[cid]}\n"
            f"allocations_json: {r['allocations_json']}\n"
            f"creative_recommendations_json: {r['creative_recommendations_json']}\n"
            f"comparisons_json: {r['comparisons_json']}\n"
            f"rationale: {r['rationale']}")
    return "\n".join(parts)


SYSTEM = None


def system_blocks() -> list[dict]:
    global SYSTEM
    if SYSTEM is None:
        SYSTEM = build_system()
    return [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}]


# ------------------------------------------------------------------ assembly
def _num(x):
    if isinstance(x, float) and x.is_integer():
        return int(x)
    return x


def decision_metrics(ds: Dataset, case_id: str, cands: list[Candidate], unit_values: dict) -> list[dict]:
    req = ds.requests[case_id]
    obj = req["objective"]
    pool = [c for c in cands if c.eligible] or cands
    out = []
    for c in pool:
        pval = c.primary_value
        if obj == "net_value" and c.ad_id in unit_values and c.outcomes is not None:
            pval = round(c.outcomes * unit_values[c.ad_id] - c.spend, 2)
        p_status = c.primary_status if pval is not None or c.primary_status != "confirmed" else "unavailable"
        sec = {"name": req["secondary_metric"], "value": c.sec_rate, "unit": "percent",
               "status": c.sec_status, "operator": req["secondary_operator"],
               "limit": _num(req["secondary_limit_pct"]), "meets_limit": c.meets_limit}
        if c.sec_status == "confirmed":
            sec["numerator"], sec["denominator"] = c.sec_num, c.sec_den
        elif c.sec_settles_on:
            sec["settles_on"] = c.sec_settles_on
        out.append({
            "ad_variant_id": c.ad_id, "scope": {"scope_id": c.scope_id},
            "spend_usd": _num(c.spend), "qualifying_outcomes": c.outcomes,
            "primary": {"name": obj, "value": _num(pval) if pval is not None else None,
                        "unit": "outcomes" if obj == "max_confirmed_outcomes" else "USD",
                        "status": p_status},
            "secondary": sec,
        })
    return out


def standard_refs(ds: Dataset, case_id: str, cands: list[Candidate]) -> list[dict]:
    req = ds.requests[case_id]
    refs = [{"source_id": case_id, "detail": (
        f"${_num(req['budget_usd'])} budget, objective {req['objective']}, "
        f"{req['secondary_metric']} {req['secondary_operator']} {_num(req['secondary_limit_pct'])}%, "
        f"evidence cutoff {req['as_of']}.")}]
    pool = [c for c in cands if c.eligible] or cands
    seen_scopes = set()
    for c in pool:
        s = ds.scopes[c.scope_id]
        if c.scope_id not in seen_scopes:
            seen_scopes.add(c.scope_id)
            cap = f" Spend cap ${_num(s['max_spend_usd'])}." if s["max_spend_usd"] is not None else ""
            refs.append({"source_id": c.scope_id, "detail": (
                f"{'Eligible' if s['eligible'] else 'Ineligible'} placement in {s['region'] or s['country']} "
                f"({s['platform']} {s['channel']}, {s['os'] or s['device']}).{cap}")})
        where = s["region"] or s["country"]
        for sid in c.source_ids:
            r = ds.records.get(sid, {})
            if sid.startswith("outcome-report_"):
                txt = (f"{r['count']} qualifying outcomes" if r.get("count") is not None
                       else f"qualifying outcomes pending until {r.get('settles_on')}")
                refs.append({"source_id": sid, "detail": f"{where} {c.ad_id}: {txt} (reported {r['reported_on']})."})
            elif sid.startswith("secondary-report_"):
                txt = (f"{r['numerator']} of {r['denominator']} over {r['window_days']} days"
                       if r.get("numerator") is not None else f"pending until {r.get('settles_on')}")
                refs.append({"source_id": sid, "detail": f"{where} {c.ad_id} {r['metric']}: {txt}."})
            elif sid.startswith("ad-limit_"):
                cap = r.get("max_spend_usd")
                refs.append({"source_id": sid, "detail": (
                    f"{c.ad_id} in {where} capped at ${_num(cap)}. {r.get('reason', '')}".strip()
                    if cap is not None else f"{c.ad_id} in {where}: {r.get('reason', '')}")})
    return refs


def assemble(ds: Dataset, case_id: str, cands: list[Candidate], draft: dict,
             allocations: list[dict] | None = None) -> dict:
    req = ds.requests[case_id]
    src = draft.get("allocations", []) if allocations is None else allocations
    allocs = []
    for a in src:
        if "scope" in a:
            allocs.append({"ad_variant_id": a["ad_variant_id"], "scope": {"scope_id": a["scope"]["scope_id"]},
                           "allocation_usd": _num(float(a["allocation_usd"]))})
        else:
            allocs.append({"ad_variant_id": a["ad_variant_id"], "scope": {"scope_id": a["scope_id"]},
                           "allocation_usd": _num(float(a["allocation_usd"]))})
    total = sum(a["allocation_usd"] for a in allocs)
    unit_values = {u["ad_id"]: u["value_usd"] for u in draft.get("unit_value_by_ad", [])}
    creative = []
    for cr in draft.get("creative_recommendations", []):
        item = {"ad_variant_id": cr.get("ad_variant_id"), "element": cr.get("element"),
                "proposed_change": cr.get("proposed_change")}
        for k in ("reference", "reason", "source_id"):
            if cr.get(k) not in (None, ""):
                item[k] = cr[k]
        creative.append(item)
    comparisons = []
    for c in draft.get("comparisons", []):
        item = {k: c.get(k) for k in ("status", "comparison_id", "arms", "varied", "held_fixed")}
        for k in OPTIONAL_COMPARISON_KEYS:
            if c.get(k) not in (None, ""):
                item[k] = c[k]
        comparisons.append(item)
    # Model citations keep their order; for records code can describe exactly (request, scopes,
    # outcome/secondary reports, ad limits) the code-generated detail replaces the model's wording.
    std = {r["source_id"]: r["detail"] for r in standard_refs(ds, case_id, cands)}
    refs, seen = [], set()
    for r in draft.get("evidence_refs", []) + [{"source_id": k, "detail": v} for k, v in std.items()]:
        sid = r.get("source_id")
        if sid and sid not in seen:
            seen.add(sid)
            refs.append({"source_id": sid, "detail": std.get(sid, r.get("detail", ""))})
    unalloc = req["budget_usd"] - total
    return {
        "allocations": allocs,
        "unallocated_budget_usd": _num(round(unalloc, 2)),
        "decision_metrics": decision_metrics(ds, case_id, cands, unit_values),
        "creative_recommendations": creative,
        "comparisons": comparisons,
        "evidence_refs": refs,
        "rationale": (draft.get("rationale") or "").strip(),
    }


def sanitize(ds: Dataset, case_id: str, cands, plan: dict, baseline: dict) -> tuple[dict, list[str]]:
    """Last-resort repairs that never invent content: drop invalid citations/comparisons,
    and fall back to the baseline allocation if allocation errors remain."""
    notes = []
    res = check_plan(ds, case_id, cands, plan)
    if res["ok"]:
        return plan, notes
    bad_sources = set(re.findall(r"^evidence\[([^\]]+)\]", "\n".join(res["errors"]), re.M))
    if bad_sources:
        before = len(plan["evidence_refs"])
        plan["evidence_refs"] = [r for r in plan["evidence_refs"] if r["source_id"] not in bad_sources]
        notes.append(f"dropped {before - len(plan['evidence_refs'])} invalid evidence refs: {sorted(bad_sources)}")
    bad_creative = set(re.findall(r"^creative_source\[([^\]]+)\]", "\n".join(res["errors"]), re.M))
    for cr in plan["creative_recommendations"]:
        if cr.get("source_id") in bad_creative:
            notes.append(f"dropped invalid creative source_id {cr.pop('source_id')}")
    keep = []
    for c in plan["comparisons"]:
        single = check_plan(ds, case_id, cands, {**plan, "comparisons": [c]})
        if any(e.startswith(("comparison", "analyzed", "proposed", "fits_budget")) for e in single["errors"]):
            notes.append(f"dropped invalid comparison {c.get('comparison_id') or c.get('arms')}")
            continue
        keep.append(c)
    plan["comparisons"] = keep
    res = check_plan(ds, case_id, cands, plan)
    alloc_err = [e for e in res["errors"] if not e.startswith(("evidence", "creative", "comparison", "no evidence",
                                                               "analyzed", "proposed", "fits_budget",
                                                               "malformed", "empty rationale"))]
    if alloc_err:
        plan["allocations"] = baseline["allocations"]
        plan["unallocated_budget_usd"] = baseline["unallocated_budget_usd"]
        notes.append("FALLBACK: baseline allocation used after unresolved errors: " + "; ".join(alloc_err))
    return plan, notes


# ------------------------------------------------------------------ agent loop
def _user_pack(pack: dict) -> str:
    return ("Evidence pack for this request (already filtered to the as_of cutoff):\n"
            + json.dumps(pack, ensure_ascii=False, default=str, separators=(",", ":"))
            + "\n\nInvestigate what the question needs with the tools, then reply with the plan JSON.")


def _final_json(resp) -> dict:
    text = "".join(b.text for b in resp.content if b.type == "text")
    return json.loads(text)


def run_case(ds: Dataset, case_id: str, llm: LLM, creative_cache: dict, write_trace: bool = True) -> dict:
    started = time.time()
    tools = CaseTools(ds, case_id, creative_cache)
    pack = tools.evidence_pack()
    baseline = pack["baseline_allocation"]
    messages = [{"role": "user", "content": _user_pack(pack)}]
    usage, turns, attempts, notes = [], [], [], []
    draft = None
    error = None
    repairs = 0
    try:
        for turn in range(MAX_TURNS):
            resp, rec = llm.create(
                purpose="planner", max_tokens=16000, system=system_blocks(), tools=TOOL_SCHEMAS,
                messages=messages, cache_control={"type": "ephemeral"},
                output_config={"format": {"type": "json_schema", "schema": PLAN_SCHEMA}})
            usage.append(rec)
            messages.append({"role": "assistant", "content": resp.content})
            tool_uses = [b for b in resp.content if b.type == "tool_use"]
            turns.append({"turn": turn, "stop_reason": resp.stop_reason,
                          "tool_calls": [{"name": b.name, "input": b.input} for b in tool_uses]})
            if resp.stop_reason == "tool_use":
                results = [{"type": "tool_result", "tool_use_id": b.id,
                            "content": tools.run(b.name, dict(b.input))} for b in tool_uses]
                messages.append({"role": "user", "content": results})
                continue
            draft = _final_json(resp)
            plan = assemble(ds, case_id, tools.cands, draft)
            res = check_plan(ds, case_id, tools.cands, plan, baseline)
            attempts.append({"attempt": len(attempts), **res})
            if res["ok"] or repairs >= 1:
                break
            repairs += 1
            messages.append({"role": "user", "content": (
                "The verifier rejected this plan. Fix every error below and reply with the full corrected "
                "plan JSON (use tools if needed). Errors:\n- " + "\n- ".join(res["errors"]))})
        else:
            error = "turn limit reached without a final plan"
    except (LLMError, json.JSONDecodeError) as e:
        error = f"{type(e).__name__}: {e}"

    if draft is None:
        draft = {"rationale": ("Automated narrative unavailable; the allocation applies the rule-based "
                               "water-fill: confirmed, passing candidates in eligible scopes ranked by the "
                               "primary metric within ad, scope and budget caps.")}
        notes.append(f"FALLBACK: no model plan ({error})")
        plan = assemble(ds, case_id, tools.cands, draft, allocations=baseline["allocations"])
    else:
        plan = assemble(ds, case_id, tools.cands, draft)
    plan, fix_notes = sanitize(ds, case_id, tools.cands, plan, baseline)
    notes += fix_notes
    final_check = check_plan(ds, case_id, tools.cands, plan, baseline)
    trace = {
        "case_id": case_id, "model": llm.model, "effort": llm.effort,
        "request": ds.requests[case_id],
        "evidence_pack_keys": {k: (len(v) if isinstance(v, (list, str)) else 1) for k, v in pack.items()},
        "baseline_allocation": baseline,
        "tool_calls": tools.calls, "turns": turns,
        "draft": draft, "verifier_attempts": attempts, "repairs": repairs,
        "post_processing": notes, "fallback_used": any(n.startswith("FALLBACK") for n in notes),
        "final_check": final_check, "error": error,
        "usage": usage, "seconds": round(time.time() - started, 1),
        "final_plan": plan,
    }
    if write_trace:
        TRACE_DIR.mkdir(parents=True, exist_ok=True)
        (TRACE_DIR / f"{case_id}.json").write_text(
            json.dumps(trace, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return trace


def baseline_only(ds: Dataset, case_id: str) -> dict:
    """No-LLM plan (used for --dry-run and as a reference)."""
    tools = CaseTools(ds, case_id, {"cards": {}})
    base = baseline_allocation(ds, case_id, tools.cands)
    draft = {"rationale": "Rule-based baseline (dry run)."}
    return assemble(ds, case_id, tools.cands, draft, allocations=base["allocations"])
