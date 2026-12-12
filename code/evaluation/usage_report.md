# Token usage and cost report

Run: `scored` split, 500 requests. Source: per-call `usage` objects recorded in `traces/<case_id>.json`.
Costs are estimates from list prices (USD per million tokens):

- `claude-sonnet-5-5`: input 2.0, output 10.0, cache read 0.1, cache write (5 min) 2.5
- `claude-opus-5-5`: input 4.0, output 20.0, cache read 0.2, cache write (5 min) 5.0
- `claude-haiku-5-5`: input 0.1, output 0.5, cache read 0.01, cache write (5 min) 0.125
- `claude-sonnet-5`: input 2.0, output 10.0, cache read 0.2, cache write (5 min) 2.5

## Per-request planner run

| Provider | Model | Calls | Input (uncached) | Cache read | Cache write | Output | Total tokens | Est. cost (USD) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| Anthropic | claude-haiku-5-5 | 1243 | 3,554 | 13,187,959 | 3,140,157 | 1,828,763 | 18,160,433 | 1.4391 |
| **All** | | **1243** | **3,554** | **13,187,959** | **3,140,157** | **1,828,763** | **18,160,433** | **1.4391** |

- Requests in run: **500**
- Total tokens: **18,160,433** (average **36,321** per request)
- Model calls: **1243** (average **2.49** per request)
- Estimated total cost: **$1.4391** (average **$0.00288** per request)
- Fallbacks to the rule-based allocation: 0
- Repair rounds triggered by the verifier: 34

## One-time creative inspection (cached, shared by all requests)

| Provider | Model | Calls | Input (uncached) | Cache read | Cache write | Output | Total tokens | Est. cost (USD) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| Anthropic | claude-haiku-5-5 | 88 | 477,355 | 0 | 0 | 85,290 | 562,645 | 0.0904 |
| **All** | | **88** | **477,355** | **0** | **0** | **85,290** | **562,645** | **0.0904** |

Inspected once and cached in `cache/creatives.json`; amortized over 500 requests this adds $0.00018 per request.

## Overall

- Estimated total including creative inspection: **$1.5295** (**$0.00306** per request)
