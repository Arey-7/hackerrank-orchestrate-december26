# Orchestrate Dec-26 — "Are the Campaigns Working?" — Build Plan

Written for: Arey · Deadline: **Sun 7:30 AM ET** · Model: Anthropic API · Code lives in your local checkout

> **Watch out for the interview timing.** The AI interview opens as soon as you submit and stays open for **1 hour**: 30 minutes, camera on. Don't submit at 7:25 AM half-asleep. Aim to submit around **11 PM–midnight Sat** with the interview right after it, or wake up early and submit around 6 AM.

(Pasted from the claude.ai planning session into the repo by Claude Code on 2026-12-12.)

---

## 0. What the data actually says (verified against the 37 worked samples)

| # | Rule | Evidence |
|---|------|----------|
| R1 | **Cutoff.** Use a record only if `reported_on <= as_of`. For each `(delivery_id, event/metric)`, take the **latest** report on or before `as_of`. | case_01: Seattle ad_12's uninstall report is `None/28, settles 06-08` on 06-05. The settled `0/28` row is dated 06-08, after the cutoff, so the result is **pending**. |
| R2 | **Pending** = `count`/`numerator` is NULL and `settles_on` is set. Never fund on a pending secondary. Report `status:"pending"` and `meets_limit:null`, and say when it settles. | case_13: everything pending, so `allocations=[]` and `unallocated=200`. |
| R3 | **Eligibility.** Fund only `case_scopes` rows with `case_id = this case` and `eligible = 1`. Ineligible scopes and peer scopes (`case_id IS NULL`) are evidence only. | case_13: scope_60 and scope_112 have great numbers but `eligible=0`. |
| R4 | **Caps.** Spend per (scope, ad) ≤ `ad_limits.max_spend_usd` (if a limit is in effect: `effective_on <= as_of` and `reported_on <= as_of`). Total per scope ≤ `case_scopes.max_spend_usd`. Total ≤ `budget_usd`. A limit of `0` blocks the ad. | case_01: Boston cap $70, but the ad_12 limit is $55, so $55. |
| R5 | **Secondary.** rate = numerator/denominator × 100. `<=` and `>=` both **pass on equality**. A denominator of 0 makes it `unavailable` with `meets_limit:null`. | case_25: 47/50 = 94% passes `>= 94`. |
| R6 | **Primary.** `cost_per_outcome = spend / outcomes`. `net_value = outcomes × unit_value − spend` (case_12: 19×26−58 = 436); rank by net value **per dollar** when the question asks for it. `max_confirmed_outcomes = outcome count`. The unit value is sometimes only in the question text (case_36 gives per-ad $22 / $25). | case_12, case_27, case_36 |
| R7 | **Allocation is a greedy water-fill.** Rank passing (scope, ad) candidates by primary metric. Fund each up to min(ad limit, scope room, budget left). If an ad limit leaves scope room, the **next-best passing ad in the same scope** gets the rest. Amounts are whole dollars. `unallocated = budget − Σ allocations`. | case_16 and case_26 fund 2 ads in one scope. case_31: Northeast ($3.06) is filled first, and the West Coast gets the remaining $72. |
| R8 | **The question overrides the defaults.** "Twin Cities buy has ended", "only Boston", "book to the signed cap first", "treat equality as rejection, but apply the operator in the request", counting rules ("credit a household when 4 lines active…"). An LLM has to read these. | case_03, case_07, case_25, case_637 |
| R9 | **Test proposals.** If prices are given: cost = per-arm × 2 + fees. Compare it with the budget left **after** the rollout. Add `estimated_cost_usd`, `available_for_test_usd`, `fits_budget`. Timing = delivery days + reporting lag vs the date given. The test is never part of `unallocated`. | case_637: $50 vs $30, so `fits_budget:false` |
| R10 | Request `secondary_metric` names can differ from DB metric names. Map them by campaign and meaning, and output the **request's** name. | case_07 |

Open item: `ad_limits.remaining_capacity` (18 rows) is a **unit** cap. Test whether it should become a spend cap (capacity × the ad's observed CPO), or whether it only matters when the question asks for it.

Data shape: 500 requests (418 `cost_per_outcome`, 52 `net_value`, 30 `max_confirmed_outcomes`) across 30 campaigns. About 195 mention a test, 55 "A/B", 30 a timestamp, 19 peers. 221 ads (14 peer, 8 without media), ~40 media files.

---

## 1. Architecture: deterministic evidence, LLM judgment, deterministic guardrails

```
request row
   │
   ▼
[1] Evidence builder (deterministic, as_of-filtered)  ──► candidate table + raw records
   ▼
[2] Planner agent (Claude, tool-use loop)  ──► draft plan JSON
   ▼
[3] Verifier (deterministic)  ──► violations? ──yes──► re-prompt planner once with errors
   │                                         └─still bad──► safe fallback (R7 baseline)
   ▼
[4] Writer  ──► output.csv row  +  traces/<case_id>.json (every tool call, tokens)
```

Numbers come from code (reproducible, auditable); judgment comes from the model (reading the question, picking evidence, creative insight, test design). The verifier enforces hard client limits whatever the model says.

### Folder layout (`code/`)
```
code/
  main.py                 # CLI: python3 code/main.py [--split sample|scored] [--cases ...] [--workers 6]
  requirements.txt
  README.md
  .env.example
  agent/
    data.py               # sqlite loaders, brief loader, as_of filter helpers
    tools.py              # tool functions + JSON schemas exposed to the model
    metrics.py            # candidate table, primary/secondary calc, R1–R7
    creative.py           # one-time creative cards (vision), cached
    planner.py            # Claude tool-use loop, prompt, JSON output
    verifier.py           # hard checks + repair loop + baseline fallback
    writer.py             # CSV (compact JSON, LF, UTF-8, exact header)
    usage.py              # token/cost accounting per call
    prompts/system.md
  cache/creatives.json
  traces/
  evaluation/
    main.py
    evaluation.md
    usage_report.md
```

---

## 2. Component specs

### 2.1 Tools
Every tool takes `case_id` and enforces `as_of` internally. Return compact JSON with source IDs on every number.

| Tool | Returns |
|---|---|
| `get_request(case_id)` | Request row |
| `get_brief(campaign_id)` | Markdown brief |
| `get_candidates(case_id)` | One row per (scope, ad) with dims, eligibility, caps, spend, funnel, outcomes, primary, secondary status, source IDs |
| `get_scope(scope_id)` | Full scope dims |
| `get_ab_test` / `list_ab_tests` | Arms, deliveries, changed element, held fixed (as_of filtered) |
| `get_video_segments(delivery_id)` | Windows (mm:ss), retention %, CTA clicks |
| `get_creative(ad_id)` | Copy, CTA, media path + cached creative card |
| `get_peer_benchmarks(campaign_id)` | Peer ads, scopes, results, measurement definition |
| `get_report(report_id)` | One raw record |
| `calc(expression)` | Safe arithmetic |

### 2.2 `metrics.py`
Implement R1–R7 exactly, plus `baseline_allocation(case)` (pure-rule water-fill) used for: first sample score, verifier fallback, evaluator reference.

### 2.3 `creative.py`
Inspect each image/video once with Claude vision (ffmpeg frames for video incl. segment boundaries) and cache structured cards in `cache/creatives.json`. One-time cost reported separately.

### 2.4 `planner.py`
Sonnet-class (or Haiku for routine cases), prompt caching of system prompt + schema + worked samples, evidence pack preloaded, `submit_plan` tool with JSON schema. Prompt must state R1–R10, numbers only from tools/`calc`, cite source_ids, credit elements only when isolated, check copy + audience language, peers only when comparable, test cost not in unallocated.

### 2.5 `verifier.py`
1. Allocation scopes eligible/in-case, ad delivered in that scope. 2. Caps and exact unallocated. 3. Funded pairs have confirmed passing secondary (unless question overrides). 4. Metric values match metrics.py ±0.01. 5. source_ids exist and are ≤ as_of. 6. JSON shape. One repair round, then baseline fallback.

### 2.6 Traces
`traces/<case_id>.json`: request, tool calls, model turns, token usage, verifier results, fallback flag, final row.

---

## 3. Evaluator
A. Hard checks on all 500. B. Sample accuracy on 37 (tuning only, never hardcoded). C. LLM judge (Haiku) on all or stratified 100. `evaluation.md`: summary table + one line per case_id. `usage_report.md`: per-model calls/tokens/cost, totals, per-request averages, one-time creative cost separate.

## 4. Timeline (ET)
12:00–12:45 data.py · 12:45–2:30 metrics + baseline + sample diff · 2:30–3:30 creatives · 3:30–6:30 planner/verifier/writer · 7:00–8:30 evaluator · 8:30–10:00 full run · 10:00–11:00 packaging · ~11 PM submit + interview.
Cut order: LLM judge → 100 cases, then video frames. Never drop verifier/evaluator.

## 5. Submission checklist
output.csv at root (exact header, 500 rows, compact JSON, LF, UTF-8, never hand-edited); code.zip (code/ incl. traces, evaluation reports, README, requirements, prompts; no .venv/dataset/.env); chat_transcript.zip = log.txt + agent-trace.zip; `grep -r "sk-ant" code/` before zipping.

## 6. Interview prep
Why hybrid · as_of handling · how comparisons are used · water-fill allocation · token efficiency · evaluator design · how AI was used (2 correction examples) · nondeterminism.
