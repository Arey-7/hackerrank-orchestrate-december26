"""Builds evaluation/usage_report.md from the traces of a run and the creative cache."""
from __future__ import annotations

from collections import defaultdict

from .llm import PRICES

FIELDS = ["input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"]


def _agg(records: list[dict]) -> dict:
    by_model: dict[str, dict] = defaultdict(lambda: {"calls": 0, **{k: 0 for k in FIELDS}, "cost_usd": 0.0})
    for r in records:
        m = by_model[r["model"]]
        m["calls"] += 1
        for k in FIELDS:
            m[k] += r.get(k, 0)
        m["cost_usd"] += r.get("cost_usd", 0.0)
    return by_model


def _table(by_model: dict) -> list[str]:
    lines = ["| Provider | Model | Calls | Input (uncached) | Cache read | Cache write | Output | Total tokens | Est. cost (USD) |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    tot = {"calls": 0, **{k: 0 for k in FIELDS}, "cost_usd": 0.0}
    for model, m in sorted(by_model.items()):
        total = sum(m[k] for k in FIELDS)
        lines.append(f"| Anthropic | {model} | {m['calls']} | {m['input_tokens']:,} | {m['cache_read_input_tokens']:,} | "
                     f"{m['cache_creation_input_tokens']:,} | {m['output_tokens']:,} | {total:,} | {m['cost_usd']:.4f} |")
        for k in tot:
            tot[k] += m[k]
    total = sum(tot[k] for k in FIELDS)
    lines.append(f"| **All** | | **{tot['calls']}** | **{tot['input_tokens']:,}** | **{tot['cache_read_input_tokens']:,}** | "
                 f"**{tot['cache_creation_input_tokens']:,}** | **{tot['output_tokens']:,}** | **{total:,}** | **{tot['cost_usd']:.4f}** |")
    return lines, tot, total


def build_report(traces: list[dict], creative_usage: list[dict], split: str) -> str:
    n = len(traces)
    run_records = [u for t in traces for u in t.get("usage", [])]
    by_model = _agg(run_records)
    lines = [f"# Token usage and cost report", "",
             f"Run: `{split}` split, {n} requests. Source: per-call `usage` objects recorded in `traces/<case_id>.json`.",
             "Costs are estimates from list prices (USD per million tokens):", ""]
    for m, p in PRICES.items():
        lines.append(f"- `{m}`: input {p[0]}, output {p[1]}, cache read {p[2]}, cache write (5 min) {p[3]}")
    lines += ["", "## Per-request planner run", ""]
    t, tot, total = _table(by_model)
    lines += t
    if n:
        lines += ["", f"- Requests in run: **{n}**",
                  f"- Total tokens: **{total:,}** (average **{total / n:,.0f}** per request)",
                  f"- Model calls: **{tot['calls']}** (average **{tot['calls'] / n:.2f}** per request)",
                  f"- Estimated total cost: **${tot['cost_usd']:.4f}** (average **${tot['cost_usd'] / n:.5f}** per request)",
                  f"- Fallbacks to the rule-based allocation: {sum(1 for x in traces if x.get('fallback_used'))}",
                  f"- Repair rounds triggered by the verifier: {sum(x.get('repairs', 0) for x in traces)}"]
    lines += ["", "## One-time creative inspection (cached, shared by all requests)", ""]
    if creative_usage:
        t, ctot, ctotal = _table(_agg(creative_usage))
        lines += t
        lines += ["", f"Inspected once and cached in `cache/creatives.json`; amortized over {n} requests this adds "
                      f"${ctot['cost_usd'] / max(n, 1):.5f} per request."]
    else:
        lines.append("No creative inspection calls recorded.")
    if n and creative_usage:
        grand = tot["cost_usd"] + sum(u.get("cost_usd", 0) for u in creative_usage)
        lines += ["", "## Overall", "", f"- Estimated total including creative inspection: **${grand:.4f}** "
                  f"(**${grand / n:.5f}** per request)"]
    return "\n".join(lines) + "\n"
