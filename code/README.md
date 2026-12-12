# Campaign budget agent — "Are the Campaigns Working?"

An agent that recommends which ads to fund, in which eligible scopes, and how much, for
each client request, plus creative edits and A/B comparisons, with every number traced to
a source record visible at the request's `as_of` cutoff.

## Setup

```bash
python3 -m venv code/.venv
code/.venv/bin/pip install -r code/requirements.txt
ant auth login            # or: export ANTHROPIC_API_KEY=...   (see .env.example)
```

Requires Python 3.10+, `ffmpeg`/`ffprobe` (only for rebuilding the creative cache), and the
kickoff `dataset/` folder at the repository root (`code/` and `dataset/` side by side).

## Reproduce `output.csv`

```bash
code/.venv/bin/python code/main.py run            # 500 scored requests -> ./output.csv, traces -> code/traces/
code/.venv/bin/python code/main.py usage          # -> code/evaluation/usage_report.md
code/.venv/bin/python code/evaluation/main.py --split scored --judge   # -> code/evaluation/evaluation.md
```

Other commands:

| Command | What it does |
|---|---|
| `main.py creatives [--force]` | One-time vision inspection of every media file -> `code/cache/creatives.json` (shipped, so not needed to reproduce) |
| `main.py run --split sample` | Run the 37 sample requests -> `code/sample_output.generated.csv` |
| `main.py run --cases case_01,case_13 --split sample` | Run selected cases |
| `main.py run --resume` | Reuse finished traces (same model) and only run the rest |
| `main.py run --dry-run` | No model calls: rule-based plans only |
| `evaluation/main.py --split sample --judge` | Evaluate the sample run, including accuracy against the worked plans |
| `tools/diff_baseline.py` | Diff the rule-based allocation against the 37 worked plans |

Model and effort: `PLANNER_MODEL` (default `claude-haiku-5-5`) and `PLANNER_EFFORT` (default `medium`).

## Architecture

```
request ──► evidence pack (code, as_of-filtered) ──► planner (Claude, tool loop) ──► assemble + verify ──► CSV row + trace
                                                        ▲        │ violations
                                                        └────────┘ one repair round, then rule-based fallback
```

- `agent/data.py` loads all SQLite tables and request CSVs into memory. For every
  (delivery, event/metric) it uses the **latest report dated on or before `as_of`**; a
  report with a null count and a `settles_on` date is **pending**. Ad limits count only if
  both `reported_on` and `effective_on` are on or before the cutoff.
- `agent/metrics.py` builds one candidate per (scope, ad): deliveries of the same ad in a
  scope are pooled (pending if any part is pending), primary metric per objective
  (cost per outcome, net value = outcomes × unit value − spend ranked per dollar, or
  outcomes per dollar), secondary rate = numerator/denominator with inclusive operators.
  `baseline_allocation` is a greedy water-fill: best passing candidate first up to
  min(ad limit, scope room, budget left), whole dollars. It reproduces all 37 worked
  allocations and is used as the planner's starting point, the fallback, and a reference.
- `agent/tools.py` exposes as_of-bound tools to the model: `get_creative` (copy, CTA and
  cached visual card), `get_delivery`, `get_ab_test`, `get_video_segments`,
  `get_peer_benchmarks`, `get_report`, `what_if` (recompute the allocation under
  question-specific overrides such as per-ad unit values, ended scopes, a different budget)
  and `calc` (exact arithmetic). A record dated after the cutoff is refused.
- `agent/creative.py` inspects each of the 88 media files once with Claude vision. Videos are
  sampled once per second plus at every video-segment boundary and sent as timestamped
  frames; the card lists scenes with `mm:ss` ranges, on-screen text, when the product first
  appears, and the opening scene. Cards are cached, so per-request cost has no vision tokens.
- `agent/planner.py` runs the tool loop with a cached system prompt (rules, output
  guidance, three worked narrative examples from the sample set) and a strict JSON-schema
  response format. Code then assembles the row: `decision_metrics_json` and the standard
  evidence references (request, scopes, outcome/secondary reports, limits) are generated
  from the records, so their numbers are exact; the model supplies allocation overrides,
  creative recommendations, comparisons, extra citations and the rationale.
- `agent/verifier.py` enforces hard limits on every plan: scope belongs to the case and is
  eligible, the ad delivered there, ad and scope caps, budget, exact unallocated amount,
  confirmed passing secondary and confirmed primary for every funded pair, citations exist,
  belong to the case or campaign and are not after the cutoff, comparison structure,
  `fits_budget` consistency. Violations go back to the model once; anything still invalid
  is dropped (citations, comparisons) or replaced by the baseline allocation, and the trace
  records it.

## How comparisons are used

- Completed A/B tests are read with `get_ab_test`, which returns both arms' assignment,
  changed element, held-fixed list, deliveries, and pooled spend, outcomes, cost per
  outcome and secondary result at the cutoff (or "not available" if the readout is dated
  after it). The planner reports both arms on both metrics and credits a specific creative
  element only when the test isolates it; when several things changed it compares the full
  ads (e.g. case_32: flavor and cup count changed together, so a follow-up test isolates cup count).
- Proposed tests name the arms, what varies, what is held fixed, and a decision rule on both
  the primary metric and the secondary limit. When the request prices a test, the plan adds
  `estimated_cost_usd` (both arms plus fees), `available_for_test_usd` (budget left after the
  rollout) and `fits_budget`; with a result date, `fits_deadline` and a timing note. Test cost
  never enters `unallocated_budget_usd`.
- Video segment metrics and creative cards supply exact timestamps for opening-scene edits;
  segment engagement suggests what to test, qualifying outcomes decide what is funded.
  Peer ads are used as benchmarks only when goal, audience and window are comparable.

## How the evaluator reviews decisions (`evaluation/main.py`)

- **A. Hard checks (every case):** re-runs the verifier from scratch on the CSV row, checks
  the output contract, recomputes every decision metric from the raw records, checks from the
  trace that the agent retrieved what the question needs (A/B test, video segments, creative,
  peers), flags departures from the rule-based baseline and any fallback.
- **B. Sample accuracy (sample split):** allocation and unallocated match against the worked
  plans, and whether comparisons / creative recommendations appear where expected. The worked
  plans are only used for scoring and for three narrative style examples in the prompt; no
  scored answer is hardcoded.
- **C. LLM judge (`--judge`):** Claude Haiku scores evidence, reasoning and decision 1–5 with
  the evidence pack, the agent's tool calls, the hard-check results and the plan row.
- Verdict per case: **FAIL** on any hard error, **WARN** on a soft-check flag or a judge score
  of 3 or lower, otherwise **PASS**.

## Cost and nondeterminism

- Usage and cost for the submitted run are in `evaluation/usage_report.md` (per-call usage is
  recorded in each trace). The creative cache is a separate one-time cost.
- Model output is not deterministic (current models do not accept a sampling temperature).
  Allocations are stable because they come from the verified rule-based core unless the question
  forces an override, and every override is recomputed by code (`what_if`) and re-verified.
  Narrative wording, citations chosen and proposed tests can vary between runs. Traces in
  `traces/` record every tool call, model turn and verifier result, so a run can be audited.
