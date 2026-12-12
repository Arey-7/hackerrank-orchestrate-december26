"""Data access: loads the kickoff dataset into memory and applies the as_of cutoff.

All tables are small (a few thousand rows), so everything is loaded once and indexed
by the keys the agent joins on. Every as_of-sensitive lookup goes through
`latest_on_or_before`, so post-cutoff records never leak into a plan.
"""
from __future__ import annotations

import csv
import sqlite3
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DATASET = REPO_ROOT / "dataset"

TABLES = {
    "case_scopes": "case_scopes",
    "delivery_report": "delivery_report",
    "outcome_reports": "outcome_reports",
    "secondary_reports": "secondary_reports",
    "ad_limits": "ad_limits",
    "ads": "ads",
    "ab_tests": "ab_tests",
    "video_segment_metrics": "video_segment_metrics",
}


def _load_table(db: str, table: str) -> list[dict]:
    con = sqlite3.connect(f"file:{DATASET / (db + '.sqlite')}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{table}"')]
    finally:
        con.close()


def _num(v: str):
    if v is None or v == "":
        return None
    f = float(v)
    return int(f) if f.is_integer() else f


class Dataset:
    def __init__(self) -> None:
        t = {name: _load_table(db, name) for name, db in TABLES.items()}
        self.scopes = {r["scope_id"]: r for r in t["case_scopes"]}
        self.scopes_by_case: dict[str, list[dict]] = defaultdict(list)
        for r in t["case_scopes"]:
            if r["case_id"]:
                self.scopes_by_case[r["case_id"]].append(r)

        self.deliveries = {r["delivery_id"]: r for r in t["delivery_report"]}
        self.deliveries_by_scope: dict[str, list[dict]] = defaultdict(list)
        self.deliveries_by_ad: dict[str, list[dict]] = defaultdict(list)
        for r in t["delivery_report"]:
            self.deliveries_by_scope[r["scope_id"]].append(r)
            self.deliveries_by_ad[r["ad_id"]].append(r)

        self.outcomes_by_delivery: dict[str, list[dict]] = defaultdict(list)
        for r in t["outcome_reports"]:
            self.outcomes_by_delivery[r["delivery_id"]].append(r)
        self.secondary_by_delivery: dict[str, list[dict]] = defaultdict(list)
        for r in t["secondary_reports"]:
            self.secondary_by_delivery[r["delivery_id"]].append(r)
        self.segments_by_delivery: dict[str, list[dict]] = defaultdict(list)
        for r in t["video_segment_metrics"]:
            self.segments_by_delivery[r["delivery_id"]].append(r)

        self.limits_by_scope_ad: dict[tuple, list[dict]] = defaultdict(list)
        for r in t["ad_limits"]:
            self.limits_by_scope_ad[(r["scope_id"], r["ad_id"])].append(r)

        self.ads = {r["ad_id"]: r for r in t["ads"]}
        self.ads_by_campaign: dict[str, list[dict]] = defaultdict(list)
        for r in t["ads"]:
            self.ads_by_campaign[r["campaign_id"]].append(r)

        self.ab_rows = t["ab_tests"]
        self.ab_by_delivery: dict[str, list[dict]] = defaultdict(list)
        for r in t["ab_tests"]:
            self.ab_by_delivery[r["delivery_id"]].append(r)

        # Every record that can be cited, keyed by its source ID.
        self.records: dict[str, dict] = {}
        for name, key in [
            ("case_scopes", "scope_id"), ("delivery_report", "delivery_id"),
            ("outcome_reports", "report_id"), ("secondary_reports", "report_id"),
            ("ad_limits", "limit_id"), ("ads", "ad_id"),
            ("video_segment_metrics", "segment_report_id"),
        ]:
            for r in t[name]:
                self.records[r[key]] = r

        self.requests: dict[str, dict] = {}
        self.split: dict[str, str] = {}
        for split, fname in [("sample", "sample_marketing_requests.csv"),
                             ("scored", "marketing_requests.csv")]:
            with open(DATASET / fname, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    for k in ("budget_usd", "outcome_value_usd", "incentive_cost_usd",
                              "secondary_limit_pct"):
                        row[k] = _num(row[k])
                    self.requests[row["case_id"]] = row
                    self.split[row["case_id"]] = split

    # ---- request / brief -------------------------------------------------
    def case_ids(self, split: str) -> list[str]:
        return [c for c, s in self.split.items() if s == split]

    def brief(self, campaign_id: str) -> str:
        for p in (DATASET / "campaign_briefs").glob("*.md"):
            text = p.read_text(encoding="utf-8")
            if f"`{campaign_id}`" in text:
                return text
        return ""

    # ---- as_of helpers ---------------------------------------------------
    @staticmethod
    def latest_on_or_before(rows: list[dict], as_of: str, date_key: str = "reported_on"):
        """Latest row with date <= as_of, or None (R1)."""
        best = None
        for r in rows:
            if r[date_key] <= as_of and (best is None or r[date_key] > best[date_key]):
                best = r
        return best

    # Outcome reports whose definition says they are not the qualifying measure.
    NON_QUALIFYING_PREFIXES = ("Operational dashboard export",)

    def outcome_report(self, delivery_id: str, event: str, as_of: str):
        """Latest qualifying report on or before as_of. Operational exports (rolling windows,
        repeat submissions) are context, never the qualifying count."""
        rows = [r for r in self.outcomes_by_delivery[delivery_id] if r["event"] == event
                and not (r["measurement_definition"] or "").startswith(self.NON_QUALIFYING_PREFIXES)]
        return self.latest_on_or_before(rows, as_of)

    def funnel_reports(self, delivery_id: str, as_of: str) -> list[dict]:
        by_event = defaultdict(list)
        for r in self.outcomes_by_delivery[delivery_id]:
            if r["stage"] == "funnel":
                by_event[r["event"]].append(r)
        out = [self.latest_on_or_before(v, as_of) for v in by_event.values()]
        return [r for r in out if r]

    def secondary_report(self, delivery_id: str, metric: str, as_of: str):
        rows = [r for r in self.secondary_by_delivery[delivery_id] if r["metric"] == metric]
        return self.latest_on_or_before(rows, as_of)

    def ad_limit(self, scope_id: str, ad_id: str, as_of: str):
        """Limit in effect at as_of: both reported and effective on or before the cutoff."""
        rows = [r for r in self.limits_by_scope_ad[(scope_id, ad_id)]
                if r["reported_on"] <= as_of and r["effective_on"] <= as_of]
        if not rows:
            return None
        return max(rows, key=lambda r: (r["effective_on"], r["reported_on"]))


@lru_cache(maxsize=1)
def load() -> Dataset:
    return Dataset()
