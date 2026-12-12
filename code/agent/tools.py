"""Agent tools. Every tool is bound to one case and enforces its as_of cutoff, so the
model cannot read post-cutoff records. Results are compact JSON with source IDs."""
from __future__ import annotations

import ast
import json
import operator
from collections import defaultdict

from .creative import cards_for_ad
from .data import Dataset
from .metrics import Candidate, baseline_allocation, candidates, compare


def _mmss(ms: int) -> str:
    s = ms / 1000
    m, s = divmod(s, 60)
    return f"{int(m):02d}:{s:02.0f}" if float(s).is_integer() else f"{int(m):02d}:{s:04.1f}"


def _pct(n, d):
    return round(n / d * 100, 2) if d else None


# ---------------------------------------------------------------- safe calculator
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
        ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos}
_FUNCS = {"min": min, "max": max, "round": round, "abs": abs, "sum": lambda *a: sum(a)}


def safe_calc(expr: str) -> float:
    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FUNCS:
            return _FUNCS[n.func.id](*[ev(a) for a in n.args])
        raise ValueError("only numbers, + - * / // % **, min, max, round, abs, sum are allowed")
    if len(expr) > 300:
        raise ValueError("expression too long")
    return ev(ast.parse(expr, mode="eval"))


class CaseTools:
    def __init__(self, ds: Dataset, case_id: str, creative_cache: dict) -> None:
        self.ds = ds
        self.case_id = case_id
        self.req = ds.requests[case_id]
        self.as_of = self.req["as_of"]
        self.cache = creative_cache
        self.cands: list[Candidate] = candidates(ds, case_id)
        self.scope_ids = {s["scope_id"] for s in ds.scopes_by_case[case_id]}
        self.campaign_ads = {a["ad_id"] for a in ds.ads_by_campaign[self.req["campaign_id"]]}
        self.calls: list[dict] = []

    # ------------------------------------------------------------ evidence pack
    def scope_row(self, s: dict) -> dict:
        keys = ["scope_id", "country", "region", "audience", "platform", "channel", "device",
                "os", "language", "age_band", "eligible", "max_spend_usd"]
        return {k: s[k] for k in keys if s.get(k) is not None}

    def candidate_rows(self) -> list[dict]:
        rows = []
        for c in self.cands:
            rows.append({
                "scope_id": c.scope_id, "ad_id": c.ad_id, "eligible": c.eligible,
                "scope_cap_usd": c.scope_cap, "ad_cap_usd": c.ad_cap, "ad_limit_id": c.ad_limit_id,
                "delivery_ids": c.delivery_ids, "spend_usd": c.spend,
                "impressions": c.impressions, "clicks": c.clicks,
                "qualifying_outcomes": c.outcomes, "outcome_status": c.outcome_status,
                "outcome_settles_on": c.outcome_settles_on,
                "primary_value": c.primary_value, "primary_status": c.primary_status,
                **({"net_value_per_dollar_of_spend": round(c.primary_value / c.spend, 2)}
                   if self.req["objective"] == "net_value" and c.primary_value is not None and c.spend else {}),
                "secondary": f"{c.sec_num}/{c.sec_den}" if c.sec_status == "confirmed" else None,
                "secondary_pct": c.sec_rate, "secondary_status": c.sec_status,
                "secondary_settles_on": c.sec_settles_on, "meets_limit": c.meets_limit,
                "source_ids": c.source_ids,
            })
        return rows

    def limits_rows(self) -> list[dict]:
        out = []
        for (sid, ad), rows in self.ds.limits_by_scope_ad.items():
            if sid not in self.scope_ids:
                continue
            for r in rows:
                if r["reported_on"] > self.as_of:
                    continue  # not known at cutoff
                out.append({**r, "in_effect_at_as_of": r["effective_on"] <= self.as_of})
        return out

    def related_ab_tests(self) -> list[dict]:
        by_cmp = defaultdict(lambda: {"deliveries": set(), "in_case": False, "reported_on": None})
        case_dels = {d for c in self.cands for d in c.delivery_ids}
        for r in self.ds.ab_rows:
            d = self.ds.deliveries.get(r["delivery_id"])
            if not d or d["ad_id"] not in self.campaign_ads:
                continue
            e = by_cmp[r["comparison_id"]]
            e["deliveries"].add(r["delivery_id"])
            e["in_case"] |= r["delivery_id"] in case_dels
            e["reported_on"] = r["reported_on"]
        out = []
        for cid, e in sorted(by_cmp.items()):
            if not e["in_case"]:
                continue
            out.append({"comparison_id": cid, "reported_on": e["reported_on"],
                        "available_at_as_of": e["reported_on"] <= self.as_of,
                        "delivery_ids": sorted(e["deliveries"])})
        return out

    def video_deliveries(self) -> list[str]:
        return sorted({d for c in self.cands for d in c.delivery_ids
                       if any(s["reported_on"] <= self.as_of for s in self.ds.segments_by_delivery[d])})

    def ads_summary(self) -> list[dict]:
        ids = sorted({c.ad_id for c in self.cands})
        out = []
        for ad_id in ids:
            a = self.ds.ads[ad_id]
            media = [p for p in (a["media_path"] or "").split("\n") if p]
            out.append({"ad_id": ad_id, "brand": a["brand"], "ad_copy": a["ad_copy"], "cta": a["cta"],
                        "media": media})
        return out

    def peer_ads(self) -> list[str]:
        return sorted(a["ad_id"] for a in self.ds.ads_by_campaign[self.req["campaign_id"]]
                      if a["ad_source"] == "peer")

    def evidence_pack(self) -> dict:
        base = baseline_allocation(self.ds, self.case_id, self.cands)
        req = {k: v for k, v in self.req.items() if v not in (None, "")}
        return {
            "request": req,
            "campaign_brief": self.ds.brief(self.req["campaign_id"]),
            "scopes": [self.scope_row(s) for s in self.ds.scopes_by_case[self.case_id]],
            "candidates": self.candidate_rows(),
            "ad_limits_known_at_cutoff": self.limits_rows(),
            "ads": self.ads_summary(),
            "ab_tests_touching_this_case": self.related_ab_tests(),
            "deliveries_with_video_segments": self.video_deliveries(),
            "peer_ad_ids": self.peer_ads(),
            "baseline_allocation": base,
        }

    # ------------------------------------------------------------ drill-down tools
    def get_creative(self, ad_id: str) -> dict:
        a = self.ds.ads.get(ad_id)
        if not a:
            return {"error": f"unknown ad {ad_id}"}
        return {"ad_id": ad_id, "brand": a["brand"], "ad_source": a["ad_source"],
                "campaign_id": a["campaign_id"], "ad_copy": a["ad_copy"], "cta": a["cta"],
                "creative_cards": cards_for_ad(self.cache, self.ds, ad_id)}

    def delivery_metrics(self, delivery_id: str) -> dict:
        d = self.ds.deliveries.get(delivery_id)
        if not d:
            return {"error": f"unknown delivery {delivery_id}"}
        if d["delivery_date"] > self.as_of:
            return {"error": f"{delivery_id} ran after the cutoff"}
        req = self.req
        out = dict(d)
        o = self.ds.outcome_report(delivery_id, req["success_event"], self.as_of)
        out["qualifying_outcome"] = o and {k: o[k] for k in ("report_id", "count", "reported_on",
                                                             "settles_on", "measurement_definition")}
        out["funnel"] = [{k: f[k] for k in ("report_id", "event", "count", "reported_on", "settles_on")}
                         for f in self.ds.funnel_reports(delivery_id, self.as_of)]
        s = self.ds.secondary_report(delivery_id, req["secondary_metric"], self.as_of)
        if s:
            rate = _pct(s["numerator"], s["denominator"]) if s["numerator"] is not None else None
            out["secondary"] = {**{k: s[k] for k in ("report_id", "metric", "numerator", "denominator",
                                                     "window_days", "reported_on", "settles_on")},
                                "rate_pct": rate,
                                "meets_limit": (compare(rate, req["secondary_operator"],
                                                        req["secondary_limit_pct"])
                                                if rate is not None else None)}
        else:
            out["secondary"] = None
        if o and o["count"] is not None and o["count"] > 0:
            out["cost_per_outcome"] = round(d["spend_usd"] / o["count"], 2)
        out["scope"] = self.scope_row(self.ds.scopes[d["scope_id"]])
        return out

    def get_delivery(self, delivery_id: str) -> dict:
        return self.delivery_metrics(delivery_id)

    def get_ab_test(self, comparison_id: str) -> dict:
        rows = [r for r in self.ds.ab_rows if r["comparison_id"] == comparison_id]
        if not rows:
            return {"error": f"unknown comparison {comparison_id}"}
        if any(r["reported_on"] > self.as_of for r in rows):
            return {"comparison_id": comparison_id, "available_at_as_of": False,
                    "note": f"Test readout is dated {rows[0]['reported_on']}, after the {self.as_of} cutoff."}
        arms = defaultdict(list)
        for r in rows:
            arms[r["arm_id"]].append(r)
        out = {"comparison_id": comparison_id, "reported_on": rows[0]["reported_on"], "arms": []}
        for arm_id, rs in sorted(arms.items()):
            dels = [self.delivery_metrics(r["delivery_id"]) for r in rs]
            spend = sum(d.get("spend_usd", 0) for d in dels)
            outs = [d.get("qualifying_outcome") or {} for d in dels]
            pooled_out = (sum(o["count"] for o in outs) if all(o.get("count") is not None for o in outs)
                          else None)
            secs = [d.get("secondary") or {} for d in dels]
            if all(s.get("numerator") is not None for s in secs):
                num, den = sum(s["numerator"] for s in secs), sum(s["denominator"] for s in secs)
                rate = _pct(num, den)
            else:
                num = den = rate = None
            out["arms"].append({
                "arm_id": arm_id, "assignment_method": rs[0]["assignment_method"],
                "changed_element": rs[0]["changed_element"], "held_fixed": rs[0]["held_fixed"],
                "deliveries": dels, "pooled": {
                    "spend_usd": spend, "qualifying_outcomes": pooled_out,
                    "cost_per_outcome": round(spend / pooled_out, 2) if pooled_out else None,
                    "secondary": f"{num}/{den}" if num is not None else "pending or missing",
                    "secondary_pct": rate,
                    "meets_limit": (compare(rate, self.req["secondary_operator"],
                                            self.req["secondary_limit_pct"]) if rate is not None else None)}})
        return out

    def get_video_segments(self, delivery_id: str) -> dict:
        segs = sorted((s for s in self.ds.segments_by_delivery[delivery_id]
                       if s["reported_on"] <= self.as_of), key=lambda s: s["segment_start_ms"])
        d = self.ds.deliveries.get(delivery_id)
        if not segs:
            return {"delivery_id": delivery_id, "segments": [], "note": "no segment report at cutoff"}
        return {"delivery_id": delivery_id, "ad_id": d and d["ad_id"], "segments": [{
            "segment_report_id": s["segment_report_id"],
            "window": f"{_mmss(s['segment_start_ms'])}–{_mmss(s['segment_end_ms'])}",
            "start_ms": s["segment_start_ms"], "end_ms": s["segment_end_ms"],
            "playbacks_at_start": s["playbacks_at_start"], "playbacks_at_end": s["playbacks_at_end"],
            "retention_pct": _pct(s["playbacks_at_end"], s["playbacks_at_start"]),
            "cta_clicks": s["cta_clicks"],
            "cta_clicks_per_100_starts": _pct(s["cta_clicks"], s["playbacks_at_start"])
            if s["cta_clicks"] is not None else None,
            "reported_on": s["reported_on"]} for s in segs]}

    def get_peer_benchmarks(self) -> dict:
        out = []
        for ad_id in self.peer_ads():
            a = self.ds.ads[ad_id]
            dels = [self.delivery_metrics(d["delivery_id"]) for d in self.ds.deliveries_by_ad[ad_id]
                    if d["delivery_date"] <= self.as_of]
            out.append({"ad_id": ad_id, "brand": a["brand"], "ad_copy": a["ad_copy"], "cta": a["cta"],
                        "deliveries": dels, "outcome_events": sorted({
                            r["event"] + (f" ({r['measurement_definition']})" if r["measurement_definition"] else "")
                            for d in self.ds.deliveries_by_ad[ad_id]
                            for r in self.ds.outcomes_by_delivery[d["delivery_id"]]
                            if r["reported_on"] <= self.as_of})})
        return {"campaign_id": self.req["campaign_id"], "peer_ads": out,
                "note": "Use a peer as a benchmark only if goal, audience and measurement window are comparable."}

    def get_report(self, source_id: str) -> dict:
        r = self.ds.records.get(source_id)
        if not r:
            return {"error": f"unknown source {source_id}"}
        if r.get("reported_on") and r["reported_on"] > self.as_of:
            return {"error": f"{source_id} is dated {r['reported_on']}, after the cutoff"}
        if r.get("delivery_date") and r["delivery_date"] > self.as_of:
            return {"error": f"{source_id} ran after the cutoff"}
        return r

    def what_if(self, unit_value_by_ad: list | None = None, exclude_scope_ids: list | None = None,
                exclude_pairs: list | None = None, budget_usd: float | None = None,
                scope_cap_overrides: list | None = None, ad_cap_overrides: list | None = None) -> dict:
        """Recompute primary metrics and the water-fill under question-specific overrides."""
        req = dict(self.req)
        if budget_usd is not None:
            req["budget_usd"] = budget_usd
        uv = {x["ad_id"]: x["value_usd"] for x in (unit_value_by_ad or [])}
        ex_scopes = set(exclude_scope_ids or [])
        ex_pairs = {(p["scope_id"], p["ad_id"]) for p in (exclude_pairs or [])}
        scap = {x["scope_id"]: x["cap_usd"] for x in (scope_cap_overrides or [])}
        acap = {(x["scope_id"], x["ad_id"]): x["cap_usd"] for x in (ad_cap_overrides or [])}
        cands = []
        for c in self.cands:
            if c.scope_id in ex_scopes or (c.scope_id, c.ad_id) in ex_pairs:
                continue
            c2 = Candidate(**c.to_dict())
            if c2.scope_id in scap:
                c2.scope_cap = scap[c2.scope_id]
            if (c2.scope_id, c2.ad_id) in acap:
                c2.ad_cap = acap[(c2.scope_id, c2.ad_id)]
            if c2.ad_id in uv and c2.outcomes is not None and c2.spend:
                c2.primary_value = round(c2.outcomes * uv[c2.ad_id] - c2.spend, 2)
                c2.rank_key = -(c2.outcomes * uv[c2.ad_id]) / c2.spend
            cands.append(c2)
        saved = self.ds.requests[self.case_id]
        try:
            self.ds.requests[self.case_id] = req
            base = baseline_allocation(self.ds, self.case_id, cands)
        finally:
            self.ds.requests[self.case_id] = saved
        return {"allocation": base, "ranked_candidates": [
            {"scope_id": c.scope_id, "ad_id": c.ad_id, "primary_value": c.primary_value,
             "value_per_dollar": round(-c.rank_key, 4) if c.rank_key is not None and c.rank_key < 0 else None,
             "meets_limit": c.meets_limit, "eligible": c.eligible}
            for c in sorted(cands, key=lambda c: (c.rank_key is None, c.rank_key or 0))]}

    def calc(self, expression: str) -> dict:
        try:
            return {"expression": expression, "result": round(safe_calc(expression), 6)}
        except Exception as e:  # noqa: BLE001 - reported back to the model
            return {"error": str(e)}

    # ------------------------------------------------------------ dispatch
    def run(self, name: str, args: dict) -> str:
        fn = {"get_creative": self.get_creative, "get_delivery": self.get_delivery,
              "get_ab_test": self.get_ab_test, "get_video_segments": self.get_video_segments,
              "get_peer_benchmarks": self.get_peer_benchmarks, "get_report": self.get_report,
              "what_if": self.what_if, "calc": self.calc}.get(name)
        if fn is None:
            result = {"error": f"unknown tool {name}"}
        else:
            try:
                result = fn(**args)
            except TypeError as e:
                result = {"error": f"bad arguments: {e}"}
        text = json.dumps(result, ensure_ascii=False, default=str, separators=(",", ":"))
        self.calls.append({"tool": name, "args": args, "result_chars": len(text),
                           "error": result.get("error") if isinstance(result, dict) else None})
        return text


def _obj(props: dict, required: list | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or list(props),
            "additionalProperties": False}


TOOL_SCHEMAS = [
    {"name": "get_creative", "description": "Ad copy, CTA and the cached visual inspection card(s) for an ad: subjects, on-image text, video scenes with mm:ss timestamps, when the product first appears.",
     "input_schema": _obj({"ad_id": {"type": "string"}})},
    {"name": "get_delivery", "description": "One delivery with its as_of-filtered qualifying outcome, funnel counts, secondary report and scope dimensions.",
     "input_schema": _obj({"delivery_id": {"type": "string"}})},
    {"name": "get_ab_test", "description": "A completed comparison: each arm's assignment, changed element, held-fixed list, deliveries, and pooled primary/secondary results at the cutoff.",
     "input_schema": _obj({"comparison_id": {"type": "string"}})},
    {"name": "get_video_segments", "description": "Timestamp windows for a video delivery (measured from the start of the original video) with playbacks, retention and CTA clicks.",
     "input_schema": _obj({"delivery_id": {"type": "string"}})},
    {"name": "get_peer_benchmarks", "description": "Peer (competitor) ads for this campaign with their deliveries, results and outcome definitions.",
     "input_schema": _obj({})},
    {"name": "get_report", "description": "Raw record for any source ID (scope, delivery, outcome/secondary report, ad limit, ad, video segment) if it is visible at the cutoff.",
     "input_schema": _obj({"source_id": {"type": "string"}})},
    {"name": "what_if", "description": "Recompute primary metrics and the deterministic water-fill allocation under overrides the question requires: per-ad unit values (net_value), excluded scopes or scope/ad pairs, a different budget, or different caps. Use it instead of doing allocation arithmetic yourself.",
     "input_schema": _obj({
         "unit_value_by_ad": {"type": "array", "items": _obj({"ad_id": {"type": "string"}, "value_usd": {"type": "number"}})},
         "exclude_scope_ids": {"type": "array", "items": {"type": "string"}},
         "exclude_pairs": {"type": "array", "items": _obj({"scope_id": {"type": "string"}, "ad_id": {"type": "string"}})},
         "budget_usd": {"type": ["number", "null"]},
         "scope_cap_overrides": {"type": "array", "items": _obj({"scope_id": {"type": "string"}, "cap_usd": {"type": "number"}})},
         "ad_cap_overrides": {"type": "array", "items": _obj({"scope_id": {"type": "string"}, "ad_id": {"type": "string"}, "cap_usd": {"type": "number"}})},
     }, required=[])},
    {"name": "calc", "description": "Exact arithmetic: numbers, + - * / // % **, min, max, round, abs, sum. Use for every derived number you state.",
     "input_schema": _obj({"expression": {"type": "string"}})},
]
