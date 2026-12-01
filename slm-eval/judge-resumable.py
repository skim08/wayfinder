#!/usr/bin/env python3
"""
judge-resumable.py -- phase 2 of run-eval.py, but resumable and parallel
(added 2026-10-14). Same judge prompt, same checks, same scorecard: it calls
run-eval.py's own run_phase2 / aggregate / write_report for every record.

Use it when a run must be split across short sessions:
  python judge-resumable.py results/raw-pipeline-X.json            # judge until --budget seconds, then stop
  python judge-resumable.py results/raw-pipeline-X.json            # run again to continue
When every record is judged it writes results/eval-report-<stamp>.md and
results/results-<stamp>.json exactly like run-eval.py --from-raw.
ANTHROPIC_API_KEY: env var, else ../../wayfinder/.env.
"""
import importlib.util, json, os, sys, time, argparse
from concurrent.futures import ThreadPoolExecutor, as_completed

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("run_eval", os.path.join(HERE, "run-eval.py"))
RE = importlib.util.module_from_spec(spec); spec.loader.exec_module(RE)

ap = argparse.ArgumentParser()
ap.add_argument("raw")
ap.add_argument("--judge-model", default=RE.JUDGE_MODEL_DEFAULT)
ap.add_argument("--workers", type=int, default=8)
ap.add_argument("--budget", type=float, default=150.0, help="seconds before stopping (resumable)")
ap.add_argument("--approved-spend", action="store_true", help="required: confirms the account owner approved this paid run")
a = ap.parse_args()
# 2026-10-16 SPEND GUARD: judging bills the API key owner's Anthropic account (about $3-4 per 182 pairs).
if not a.approved_spend:
    sys.exit("REFUSING TO RUN: judging calls the paid Anthropic API (about $3-4 per full run). Confirm the spend with the account owner, then add --approved-spend.")

key = os.environ.get("ANTHROPIC_API_KEY")
if not key:
    envf = os.path.join(HERE, "..", ".env")
    for line in open(envf, encoding="utf-8"):
        if line.startswith("ANTHROPIC_API_KEY="):
            key = line.split("=", 1)[1].strip().strip("'\"")
if not key:
    sys.exit("no ANTHROPIC_API_KEY")

blob = json.load(open(a.raw, encoding="utf-8"))
model, stamp, records = blob.get("model", "(unknown)"), blob.get("stamp"), blob["records"]
pairs = RE.load_eval_pairs()
pairs_by_id = {p["id"]: p for p in pairs}
cache_path = os.path.join(RE.RESULTS_DIR, "judge-cache-%s.json" % stamp)
cache = json.load(open(cache_path, encoding="utf-8")) if os.path.exists(cache_path) else {}
cache = {k: v for k, v in cache.items() if not v.get("judge_error")}
todo = [r for r in records if r["id"] in pairs_by_id and r["id"] not in cache]
print("records=%d judged=%d todo=%d judge=%s" % (len(records), len(cache), len(todo), a.judge_model))

t0 = time.time()
def one(rec):
    return RE.run_phase2(pairs_by_id, [rec], a.judge_model, key)[0]
with ThreadPoolExecutor(max_workers=a.workers) as ex:
    futs = {}
    it = iter(todo)
    for _ in range(a.workers):
        r = next(it, None)
        if r: futs[ex.submit(one, r)] = r
    while futs:
        for f in as_completed(list(futs)):
            r = futs.pop(f)
            try:
                cache[r["id"]] = f.result()
            except Exception as e:
                print("  judge failed", r["id"], repr(e))
            json.dump(cache, open(cache_path, "w", encoding="utf-8"), ensure_ascii=False)
            if time.time() - t0 < a.budget:
                n = next(it, None)
                if n: futs[ex.submit(one, n)] = n
            break

left = [r for r in records if r["id"] in pairs_by_id and r["id"] not in cache]
if left:
    print("PAUSED: %d judged, %d left. Run again to continue." % (len(cache), len(left)))
    sys.exit(0)
order = {r["id"]: i for i, r in enumerate(records)}
results = sorted(cache.values(), key=lambda x: order.get(x["id"], 0))
agg = RE.aggregate(results)
report = RE.write_report(agg, results, model, a.judge_model, stamp, True)
open(os.path.join(RE.RESULTS_DIR, "eval-report-%s.md" % stamp), "w", encoding="utf-8").write(report)
json.dump({"model": model, "judge_model": a.judge_model, "stamp": stamp, "aggregate": agg, "results": results},
          open(os.path.join(RE.RESULTS_DIR, "results-%s.json" % stamp), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print("DONE. Report: results/eval-report-%s.md" % stamp)
