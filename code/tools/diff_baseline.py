"""Diff the deterministic baseline allocation against dataset/sample_output.csv.

Usage: python3 code/tools/diff_baseline.py [--verbose] [--cases case_01,case_13]
The sample plans are used only to measure the baseline; nothing here feeds answers back.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.data import DATASET, load  # noqa: E402
from agent.metrics import baseline_allocation, candidates  # noqa: E402


def alloc_set(allocs):
    return sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in allocs)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--verbose", "-v", action="store_true")
    ap.add_argument("--cases")
    args = ap.parse_args()
    ds = load()
    want = set(args.cases.split(",")) if args.cases else None
    with open(DATASET / "sample_output.csv", newline="", encoding="utf-8") as f:
        expected = {r["case_id"]: r for r in csv.DictReader(f)}
    exact = unalloc_ok = 0
    misses = []
    by_obj: dict[str, list[int]] = {}
    for cid, exp in expected.items():
        if want and cid not in want:
            continue
        req = ds.requests[cid]
        cands = candidates(ds, cid)
        got = baseline_allocation(ds, cid, cands)
        e_alloc = alloc_set(json.loads(exp["allocations_json"]))
        g_alloc = alloc_set(got["allocations"])
        ok = e_alloc == g_alloc
        u_ok = abs(float(exp["unallocated_budget_usd"]) - float(got["unallocated_budget_usd"])) < 0.01
        exact += ok
        unalloc_ok += u_ok
        stats = by_obj.setdefault(req["objective"], [0, 0])
        stats[0] += ok
        stats[1] += 1
        if not ok:
            misses.append(cid)
        if not ok or args.verbose:
            print(f"{'OK  ' if ok else 'MISS'} {cid} [{req['objective']}] budget={req['budget_usd']}")
            if not ok:
                print(f"     expected: {e_alloc} unalloc={exp['unallocated_budget_usd']}")
                print(f"     baseline: {g_alloc} unalloc={got['unallocated_budget_usd']}")
                print(f"     Q: {req['question'][:300]}")
                if args.verbose:
                    for c in cands:
                        print(f"       {c.scope_id:9} {c.ad_id:6} elig={int(c.eligible)} cap={c.scope_cap} "
                              f"adcap={c.ad_cap} spend={c.spend} out={c.outcomes}({c.outcome_status}) "
                              f"prim={c.primary_value} sec={c.sec_num}/{c.sec_den}={c.sec_rate}"
                              f"({c.sec_status}) meets={c.meets_limit}")
    n = sum(v[1] for v in by_obj.values())
    print(f"\nExact allocation match: {exact}/{n}   unallocated match: {unalloc_ok}/{n}")
    for obj, (k, t) in sorted(by_obj.items()):
        print(f"  {obj}: {k}/{t}")
    print("Misses:", ", ".join(misses) or "none")


if __name__ == "__main__":
    main()
