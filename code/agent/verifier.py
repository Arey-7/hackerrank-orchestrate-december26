"""Deterministic checks on a plan. Used by the planner (repair loop + fallback) and the
evaluator (re-run from scratch on the final CSV row).

Errors are hard violations of the client's limits or the output contract; warnings are
things a reviewer should look at (e.g. the plan departs from the rule-based baseline).
"""
from __future__ import annotations

import json
import re

from .data import Dataset
from .metrics import EPS, Candidate

NON_RECORD_PREFIXES = ("case_", "campaign_", "ab-test_", "arm_")


def _source_ok(ds: Dataset, case_id: str, sid: str, as_of: str, scope_ids: set,
               campaign_ads: set) -> str | None:
    if sid == case_id or sid == ds.requests[case_id]["campaign_id"]:
        return None
    if sid.startswith("ab-test_"):
        rows = [r for r in ds.ab_rows if r["comparison_id"] == sid]
        if not rows:
            return f"unknown comparison {sid}"
        if rows[0]["reported_on"] > as_of:
            return f"{sid} reported {rows[0]['reported_on']} after cutoff {as_of}"
        return None
    if sid.startswith(("case_", "campaign_")):
        return f"{sid} belongs to a different request"
    r = ds.records.get(sid)
    if r is None:
        return f"unknown source_id {sid}"
    if r.get("reported_on") and r["reported_on"] > as_of:
        return f"{sid} reported {r['reported_on']} after cutoff {as_of}"
    if r.get("delivery_date") and r["delivery_date"] > as_of:
        return f"{sid} delivered after cutoff"
    # Ownership: the record must trace to this case's scopes or this campaign's ads (peers included).
    did = r.get("delivery_id")
    if "scope_id" in r and "case_id" in r:  # a scope row
        if r["case_id"] not in (case_id, None):
            return f"{sid} is a scope of another case"
    elif did:
        d = ds.deliveries.get(did)
        if d and d["scope_id"] not in scope_ids and d["ad_id"] not in campaign_ads:
            return f"{sid} belongs to another campaign"
    elif "ad_id" in r and "campaign_id" in r and r["ad_id"] not in campaign_ads:
        return f"{sid} is an ad from another campaign"
    elif "limit_id" in r and r["scope_id"] not in scope_ids:
        return f"{sid} is a limit for another case"
    return None


def check_plan(ds: Dataset, case_id: str, cands: list[Candidate], plan: dict,
               baseline: dict | None = None) -> dict:
    """plan: {"allocations": [...], "unallocated_budget_usd", "creative_recommendations",
    "comparisons", "evidence_refs", "rationale"} in output-contract shape."""
    req = ds.requests[case_id]
    as_of = req["as_of"]
    errors: list[str] = []
    warnings: list[str] = []
    by_pair = {(c.scope_id, c.ad_id): c for c in cands}
    scope_ids = {s["scope_id"] for s in ds.scopes_by_case[case_id]}
    campaign_ads = {a["ad_id"] for a in ds.ads_by_campaign[req["campaign_id"]]}

    # 1-3. allocations
    allocs = plan.get("allocations") or []
    per_scope: dict[str, float] = {}
    seen = set()
    total = 0.0
    for a in allocs:
        ad = a.get("ad_variant_id")
        sid = (a.get("scope") or {}).get("scope_id")
        amt = a.get("allocation_usd")
        if not isinstance(amt, (int, float)) or amt <= 0:
            errors.append(f"allocation {ad}@{sid} has non-positive or non-numeric amount {amt!r}")
            continue
        if (sid, ad) in seen:
            errors.append(f"duplicate allocation {ad}@{sid}")
        seen.add((sid, ad))
        total += amt
        per_scope[sid] = per_scope.get(sid, 0) + amt
        if sid not in scope_ids:
            errors.append(f"{sid} is not a scope of {case_id}")
            continue
        c = by_pair.get((sid, ad))
        if c is None:
            errors.append(f"{ad} has no delivery in {sid} by the cutoff")
            continue
        if not c.eligible:
            errors.append(f"{sid} is not eligible for funding")
        if c.ad_cap is not None and amt > c.ad_cap + EPS:
            errors.append(f"{ad}@{sid} ${amt} exceeds ad limit ${c.ad_cap} ({c.ad_limit_id})")
        if c.meets_limit is not True:
            errors.append(f"{ad}@{sid} funded but secondary is {c.sec_status}"
                          f"{' and fails the limit' if c.meets_limit is False else ''}")
        if c.primary_status != "confirmed":
            errors.append(f"{ad}@{sid} funded but primary outcome is {c.primary_status}")
        if not float(amt).is_integer():
            warnings.append(f"{ad}@{sid} amount ${amt} is not whole dollars")
    for sid, amt in per_scope.items():
        cap = ds.scopes[sid]["max_spend_usd"] if sid in ds.scopes else None
        if cap is not None and amt > cap + EPS:
            errors.append(f"{sid} total ${amt} exceeds scope cap ${cap}")
    if total > req["budget_usd"] + EPS:
        errors.append(f"allocations ${total} exceed budget ${req['budget_usd']}")
    unalloc = plan.get("unallocated_budget_usd")
    if not isinstance(unalloc, (int, float)) or abs(unalloc - (req["budget_usd"] - total)) > 0.005:
        errors.append(f"unallocated {unalloc!r} != budget {req['budget_usd']} - {total}")

    if baseline is not None:
        b = sorted((x["ad_variant_id"], x["scope"]["scope_id"], float(x["allocation_usd"]))
                   for x in baseline["allocations"])
        p = sorted((x.get("ad_variant_id"), (x.get("scope") or {}).get("scope_id"),
                    float(x.get("allocation_usd") or 0)) for x in allocs)
        if b != p:
            warnings.append("allocation differs from the rule-based baseline; rationale must explain why")

    # 4. citations
    refs = plan.get("evidence_refs") or []
    if not refs:
        errors.append("no evidence_refs")
    for r in refs:
        sid = r.get("source_id") if isinstance(r, dict) else None
        if not sid:
            errors.append(f"evidence ref without source_id: {r!r}")
            continue
        msg = _source_ok(ds, case_id, sid, as_of, scope_ids, campaign_ads)
        if msg:
            errors.append(f"evidence[{sid}]: {msg}")
    for cr in plan.get("creative_recommendations") or []:
        sid = cr.get("source_id")
        if sid:
            msg = _source_ok(ds, case_id, sid, as_of, scope_ids, campaign_ads)
            if msg:
                errors.append(f"creative_source[{sid}]: {msg}")
        ad = cr.get("ad_variant_id")
        if ad and ad not in ds.ads:
            errors.append(f"creative recommendation names unknown ad {ad}")

    # 5. comparisons
    for cmp_ in plan.get("comparisons") or []:
        st = cmp_.get("status")
        for k in ("arms", "varied", "held_fixed"):
            if not isinstance(cmp_.get(k), list) or not cmp_.get(k):
                errors.append(f"comparison missing non-empty list '{k}'")
        if st == "analyzed":
            cid = cmp_.get("comparison_id")
            msg = _source_ok(ds, case_id, cid or "", as_of, scope_ids, campaign_ads) if cid else "missing comparison_id"
            if msg:
                errors.append(f"analyzed comparison: {msg}")
            if not cmp_.get("finding"):
                errors.append("analyzed comparison without finding")
        elif st == "proposed":
            if cmp_.get("comparison_id") is not None:
                errors.append("proposed comparison must have null comparison_id")
            if not cmp_.get("decision_rule"):
                errors.append("proposed comparison without decision_rule")
            if "estimated_cost_usd" in cmp_ and "available_for_test_usd" in cmp_:
                avail = req["budget_usd"] - total
                if abs((cmp_["available_for_test_usd"] or 0) - avail) > 0.005:
                    warnings.append(f"available_for_test_usd {cmp_['available_for_test_usd']} != "
                                    f"budget left after rollout {avail}")
                if cmp_.get("fits_budget") is not None and cmp_["estimated_cost_usd"] is not None:
                    if cmp_["fits_budget"] != (cmp_["estimated_cost_usd"] <= avail + EPS):
                        errors.append("fits_budget contradicts estimated_cost_usd vs budget left")
        else:
            errors.append(f"comparison status must be analyzed or proposed, got {st!r}")

    # 6. timestamps cited in creative references must be well-formed
    for cr in plan.get("creative_recommendations") or []:
        ref = cr.get("reference") or ""
        for ts in re.findall(r"\b\d{1,2}:\d{2}(?:\.\d+)?\b", ref):
            mm, ss = ts.split(":")
            if float(ss) >= 60:
                errors.append(f"malformed timestamp {ts}")
    if not (plan.get("rationale") or "").strip():
        errors.append("empty rationale")

    return {"errors": errors, "warnings": warnings, "ok": not errors}


def check_json_cells(row: dict) -> list[str]:
    """Output contract: every *_json cell is a JSON array of objects."""
    errs = []
    for k, v in row.items():
        if not k.endswith("_json"):
            continue
        try:
            val = json.loads(v)
        except json.JSONDecodeError as e:
            errs.append(f"{k}: invalid JSON ({e})")
            continue
        if not isinstance(val, list) or any(not isinstance(x, dict) for x in val):
            errs.append(f"{k}: not an array of objects")
        if "\n" in v:
            errs.append(f"{k}: not single-line JSON")
    return errs
