"""Deterministic evidence core: candidate table (R1–R6) and baseline allocation (R7).

A *candidate* is one (scope, ad) pair in a case. Deliveries of the same ad in the same
scope are pooled (summed spend, outcomes, and secondary counts) when every part is
settled at the cutoff; any pending part makes the pooled value pending.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict

from .data import Dataset

EPS = 1e-9


@dataclass
class Candidate:
    scope_id: str
    ad_id: str
    eligible: bool
    scope_cap: float | None
    ad_cap: float | None
    ad_limit_id: str | None
    delivery_ids: list[str]
    spend: float
    impressions: int
    clicks: int
    outcomes: int | None            # None = pending / missing at cutoff
    outcome_status: str             # confirmed | pending | unavailable
    outcome_settles_on: str | None
    sec_num: int | None
    sec_den: int | None
    sec_rate: float | None          # percent
    sec_status: str                 # confirmed | pending | unavailable
    sec_settles_on: str | None
    meets_limit: bool | None
    primary_value: float | None
    primary_status: str
    rank_key: float | None          # lower is better
    source_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def compare(value: float, op: str, limit: float) -> bool:
    """R5: inclusive operators pass on equality."""
    if op == "<=":
        return value <= limit + EPS
    if op == ">=":
        return value >= limit - EPS
    if op == "<":
        return value < limit - EPS
    if op == ">":
        return value > limit + EPS
    if op in ("=", "=="):
        return abs(value - limit) <= EPS
    raise ValueError(f"unknown operator {op!r}")


def unit_value(req: dict) -> float | None:
    v = req.get("outcome_value_usd")
    if v is None:
        return None
    return v - (req.get("incentive_cost_usd") or 0)


def primary(req: dict, spend: float, outcomes: int | None) -> tuple[float | None, float | None]:
    """Return (reported primary value, rank key where lower is better)."""
    if outcomes is None:
        return None, None
    obj = req["objective"]
    if obj == "net_value":
        uv = unit_value(req)
        if uv is not None:
            net = outcomes * uv - spend
            return round(net, 2), (-(outcomes * uv) / spend if spend else -math.inf)
        # Unit value only in question text: rank by cost per outcome until the planner supplies it.
    if obj == "max_confirmed_outcomes":
        return outcomes, (-(outcomes / spend) if spend else -math.inf)
    if outcomes == 0:
        return None, None
    cpo = spend / outcomes
    return round(cpo, 2), cpo


def candidates(ds: Dataset, case_id: str) -> list[Candidate]:
    req = ds.requests[case_id]
    as_of = req["as_of"]
    event, metric = req["success_event"], req["secondary_metric"]
    out: list[Candidate] = []
    for scope in ds.scopes_by_case[case_id]:
        sid = scope["scope_id"]
        by_ad: dict[str, list[dict]] = {}
        for d in ds.deliveries_by_scope[sid]:
            if d["delivery_date"] <= as_of:
                by_ad.setdefault(d["ad_id"], []).append(d)
        for ad_id, dels in sorted(by_ad.items()):
            src = [sid] + [d["delivery_id"] for d in dels]
            spend = sum(d["spend_usd"] for d in dels)
            o_status, outcomes, o_settle = "confirmed", 0, None
            s_status, num, den, s_settle = "confirmed", 0, 0, None
            for d in dels:
                o = ds.outcome_report(d["delivery_id"], event, as_of)
                if o is None:
                    o_status, outcomes = ("unavailable" if o_status != "pending" else o_status), None
                else:
                    src.append(o["report_id"])
                    if o["count"] is None:
                        o_status, outcomes, o_settle = "pending", None, o["settles_on"]
                    elif outcomes is not None:
                        outcomes += o["count"]
                s = ds.secondary_report(d["delivery_id"], metric, as_of)
                if s is None:
                    if s_status != "pending":
                        s_status = "unavailable"
                    num = den = None
                else:
                    src.append(s["report_id"])
                    if s["numerator"] is None:
                        s_status, num, s_settle = "pending", None, s["settles_on"]
                        den = None
                    elif num is not None:
                        num += s["numerator"]
                        den += s["denominator"]
            rate = meets = None
            if s_status == "confirmed":
                if den:
                    rate = num / den * 100
                    meets = compare(rate, req["secondary_operator"], req["secondary_limit_pct"])
                else:
                    s_status = "unavailable"
            lim = ds.ad_limit(sid, ad_id, as_of)
            if lim:
                src.append(lim["limit_id"])
            pval, rkey = primary(req, spend, outcomes if o_status == "confirmed" else None)
            out.append(Candidate(
                scope_id=sid, ad_id=ad_id, eligible=bool(scope["eligible"]),
                scope_cap=scope["max_spend_usd"],
                ad_cap=lim["max_spend_usd"] if lim else None,
                ad_limit_id=lim["limit_id"] if lim else None,
                delivery_ids=[d["delivery_id"] for d in dels], spend=spend,
                impressions=sum(d["impressions"] for d in dels),
                clicks=sum(d["clicks"] for d in dels),
                outcomes=outcomes if o_status == "confirmed" else None,
                outcome_status=o_status, outcome_settles_on=o_settle,
                sec_num=num, sec_den=den,
                sec_rate=round(rate, 2) if rate is not None else None,
                sec_status=s_status, sec_settles_on=s_settle, meets_limit=meets,
                primary_value=pval,
                primary_status="confirmed" if pval is not None else o_status if o_status != "confirmed" else "unavailable",
                rank_key=rkey, source_ids=src,
            ))
    return out


def fundable(c: Candidate) -> bool:
    return (c.eligible and c.meets_limit is True and c.rank_key is not None
            and (c.ad_cap is None or c.ad_cap > 0))


def baseline_allocation(ds: Dataset, case_id: str, cands: list[Candidate] | None = None) -> dict:
    """R7 greedy water-fill: best passing candidate first, whole dollars, three caps."""
    req = ds.requests[case_id]
    cands = cands if cands is not None else candidates(ds, case_id)
    budget_left = math.floor(req["budget_usd"] + EPS)
    scope_room: dict[str, float] = {}
    allocs = []
    for c in sorted(filter(fundable, cands), key=lambda c: (c.rank_key, c.scope_id, c.ad_id)):
        room = scope_room.setdefault(c.scope_id, c.scope_cap if c.scope_cap is not None else math.inf)
        amt = min(budget_left, room, c.ad_cap if c.ad_cap is not None else math.inf)
        amt = math.floor(amt + EPS)
        if amt <= 0:
            continue
        allocs.append({"ad_variant_id": c.ad_id, "scope": {"scope_id": c.scope_id},
                       "allocation_usd": amt})
        scope_room[c.scope_id] = room - amt
        budget_left -= amt
    total = sum(a["allocation_usd"] for a in allocs)
    unalloc = req["budget_usd"] - total
    return {"allocations": allocs,
            "unallocated_budget_usd": int(unalloc) if float(unalloc).is_integer() else round(unalloc, 2)}
