"""Campaign budget agent: CLI entry point.

  python3 code/main.py creatives            # one-time creative inspection -> code/cache/creatives.json
  python3 code/main.py run                  # 500 scored requests -> ./output.csv (+ code/traces/)
  python3 code/main.py run --split sample   # 37 sample requests -> code/sample_output.generated.csv
  python3 code/main.py run --cases case_01,case_13 --split sample
  python3 code/main.py run --dry-run        # no model calls: rule-based plans only
  python3 code/main.py usage                # rebuild evaluation/usage_report.md from traces

Credentials: `ant auth login`, or set ANTHROPIC_API_KEY. Model/effort via PLANNER_MODEL / PLANNER_EFFORT.
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent.data import REPO_ROOT, load  # noqa: E402
from agent.planner import TRACE_DIR, baseline_only, run_case  # noqa: E402
from agent.verifier import check_json_cells  # noqa: E402
from agent.writer import plan_to_row, write_csv  # noqa: E402

CODE_DIR = Path(__file__).resolve().parent


def cmd_creatives(args) -> None:
    from agent.creative import build_cache
    from agent.llm import LLM
    build_cache(load(), LLM(model=args.model or "claude-haiku-5-5", effort="low"),
                workers=args.workers, force=args.force)


def _out_path(split: str, dry: bool) -> Path:
    if split == "scored" and not dry:
        return REPO_ROOT / "output.csv"
    return CODE_DIR / f"{split}_output{'.dry' if dry else ''}.generated.csv"


def cmd_run(args) -> None:
    ds = load()
    ids = ds.case_ids(args.split)
    if args.cases:
        want = args.cases.split(",")
        ids = [c for c in ids if c in want]
    rows: dict[str, dict] = {}
    if args.dry_run:
        for cid in ids:
            rows[cid] = plan_to_row(cid, baseline_only(ds, cid))
    else:
        from agent.creative import load_cache
        from agent.llm import LLM
        llm = LLM(model=args.model) if args.model else LLM()
        cache = load_cache()
        if not cache["cards"]:
            print("warning: creative cache is empty; run `python3 code/main.py creatives` first")
        todo = []
        for cid in ids:
            tp = TRACE_DIR / f"{cid}.json"
            if args.resume and tp.exists():
                t = json.loads(tp.read_text(encoding="utf-8"))
                if not t.get("error") and t.get("model") == llm.model:
                    rows[cid] = plan_to_row(cid, t["final_plan"])
                    continue
            todo.append(cid)
        print(f"{len(ids)} requests, {len(ids) - len(todo)} resumed from traces, {len(todo)} to run "
              f"with {llm.model} (effort {llm.effort}), {args.workers} workers")
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = {ex.submit(run_case, ds, cid, llm, cache): cid for cid in todo}
            for i, fut in enumerate(as_completed(futs), 1):
                cid = futs[fut]
                t = fut.result()
                rows[cid] = plan_to_row(cid, t["final_plan"])
                cost = sum(u["cost_usd"] for u in t["usage"])
                flag = " FALLBACK" if t["fallback_used"] else ""
                print(f"[{i}/{len(todo)}] {cid} calls={len(t['usage'])} tools={len(t['tool_calls'])} "
                      f"repairs={t['repairs']} ${cost:.4f}{flag}{' ERROR ' + t['error'] if t['error'] else ''}")
    ordered = [rows[c] for c in ids if c in rows]
    bad = {r["case_id"]: e for r in ordered if (e := check_json_cells(r))}
    out = _out_path(args.split, args.dry_run)
    write_csv(out, ordered)
    print(f"wrote {len(ordered)} rows -> {out}" + (f"; JSON cell problems: {bad}" if bad else ""))


def cmd_usage(args) -> None:
    from agent.creative import load_cache
    from agent.usage import build_report
    ds = load()
    ids = ds.case_ids(args.split)
    traces = [json.loads((TRACE_DIR / f"{c}.json").read_text(encoding="utf-8"))
              for c in ids if (TRACE_DIR / f"{c}.json").exists()]
    report = build_report(traces, load_cache().get("usage", []), args.split)
    out = CODE_DIR / "evaluation" / "usage_report.md"
    out.write_text(report, encoding="utf-8")
    print(f"wrote {out} from {len(traces)} traces")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    c = sub.add_parser("creatives")
    c.add_argument("--workers", type=int, default=4)
    c.add_argument("--force", action="store_true")
    c.add_argument("--model")
    r = sub.add_parser("run")
    r.add_argument("--split", choices=["scored", "sample"], default="scored")
    r.add_argument("--cases")
    r.add_argument("--workers", type=int, default=6)
    r.add_argument("--resume", action="store_true", help="reuse finished traces from an earlier run")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--model")
    u = sub.add_parser("usage")
    u.add_argument("--split", choices=["scored", "sample"], default="scored")
    args = ap.parse_args()
    {"creatives": cmd_creatives, "run": cmd_run, "usage": cmd_usage}.get(args.cmd or "run", cmd_run)(
        args if args.cmd else ap.parse_args(["run"]))


if __name__ == "__main__":
    main()
