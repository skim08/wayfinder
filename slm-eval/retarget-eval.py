#!/usr/bin/env python3
"""
retarget-eval.py -- re-query ONLY the pairs that hit issues in a prior
run-eval.py raw file, and merge them into a fresh raw file ready for judging.

PURPOSE: avoid re-running all 182 pairs when only ~35% need redoing
because of harness/sampling artifacts (max_tokens truncation, which
also catches repetition loops since loops always hit the token cap).

WHAT IT DOES:
  1. Loads the most-recent run-eval.py raw file (or one you pass as arg).
  2. Classifies each record: "needs redo" if error OR finish_reason=="length".
  3. Re-queries just those pairs against the SAME endpoint at higher
     max_tokens (4096) and a non-zero temperature (0.3) -- the two
     disambiguation knobs the post-run analysis identified.
  4. Writes a merged raw file with clean responses untouched and the
     re-queried ones replaced.
  5. Prints the exact `run-eval.py --from-raw` command to judge it.

PRECONDITION:
  - The Together dedicated endpoint must be Online.
  - eval-config.txt points at it (or pass --model).

USAGE:
  python retarget-eval.py                          # uses most-recent raw
  python retarget-eval.py results\\raw-<stamp>.json  # explicit raw file
  python retarget-eval.py --max-tokens 4096 --temperature 0.3
"""

import argparse
import glob
import json
import os
import sys
import time
from datetime import datetime
from getpass import getpass

SCRIPT_DIR  = os.path.dirname(os.path.abspath(__file__))
SLM_V2_DIR  = os.path.dirname(SCRIPT_DIR)
EVAL_DIR    = os.path.join(SLM_V2_DIR, "training-data", "v2.1-eval")
CONFIG_FILE = os.path.join(SCRIPT_DIR, "eval-config.txt")
RESULTS_DIR = os.path.join(SCRIPT_DIR, "results")

NEW_MAX_TOKENS  = 4096
NEW_TEMPERATURE = 0.3


def resolve_model(arg_model):
    if arg_model and arg_model.strip():
        return arg_model.strip()
    env = os.environ.get("EVAL_MODEL")
    if env and env.strip():
        return env.strip()
    if os.path.isfile(CONFIG_FILE):
        for line in open(CONFIG_FILE, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#"):
                return line
    return None


def find_latest_raw():
    cands = sorted(glob.glob(os.path.join(RESULTS_DIR, "raw-*.json")))
    cands = [c for c in cands if "retargeted" not in os.path.basename(c)]
    return cands[-1] if cands else None


def load_pair_inputs():
    """pair id -> input_messages (all turns except the final gold assistant)."""
    inputs = {}
    for path in sorted(glob.glob(os.path.join(EVAL_DIR, "*.jsonl"))):
        fname = os.path.basename(path)
        with open(path, encoding="utf-8") as f:
            for ln, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                msgs = obj["messages"]
                inputs["%s:%d" % (fname, ln)] = msgs[:-1]
    return inputs


def with_retry(fn, what, tries=4, base=3.0):
    for i in range(tries):
        try:
            return fn()
        except Exception as e:
            if i == tries - 1:
                raise
            wait = base * (2 ** i)
            print("    [retry] %s failed (%s) -- waiting %.0fs"
                  % (what, e.__class__.__name__, wait))
            time.sleep(wait)


def call_slm(client, model, messages, max_tokens, temperature):
    t0 = time.time()
    resp = client.chat.completions.create(
        model=model, messages=messages,
        max_tokens=max_tokens, temperature=temperature,
    )
    latency = time.time() - t0
    choice = resp.choices[0]
    msg = getattr(choice, "message", None)
    text = getattr(msg, "content", None) if msg is not None else None
    finish = getattr(choice, "finish_reason", None) or "unknown"
    return (text or ""), finish, latency


def main():
    ap = argparse.ArgumentParser(
        description="Re-query only the bad pairs from a prior raw file.")
    ap.add_argument("raw_file", nargs="?",
                    help="prior raw-*.json (default: most recent)")
    ap.add_argument("--model",
                    help="deployed endpoint model id (default: eval-config.txt)")
    ap.add_argument("--max-tokens", type=int, default=NEW_MAX_TOKENS)
    ap.add_argument("--temperature", type=float, default=NEW_TEMPERATURE)
    args = ap.parse_args()

    raw_file = args.raw_file or find_latest_raw()
    if not raw_file or not os.path.isfile(raw_file):
        print("[ABORT] no raw file. Pass one or run run-eval.py first.")
        sys.exit(1)

    with open(raw_file, encoding="utf-8") as f:
        blob = json.load(f)
    records = blob["records"]
    print("Loaded %d records from %s" % (len(records), raw_file))

    redo = [r for r in records
            if r.get("error") or r.get("finish_reason") == "length"]
    print("Clean (reuse): %d   Needs redo: %d"
          % (len(records) - len(redo), len(redo)))
    if not redo:
        print("Nothing to redo. The existing raw is already complete.")
        sys.exit(0)

    inputs = load_pair_inputs()
    missing = [r["id"] for r in redo if r["id"] not in inputs]
    if missing:
        print("[ABORT] eval pair inputs not found for: %s" % missing[:5])
        sys.exit(1)

    model = resolve_model(args.model)
    if not model:
        print("[ABORT] no model. Set in eval-config.txt or pass --model.")
        sys.exit(1)

    try:
        from together import Together
    except ImportError:
        print("[ABORT] 'together' not installed. Run:")
        print("        python -m pip install -U together")
        sys.exit(1)

    api_key = os.environ.get("TOGETHER_API_KEY") or getpass(
        "Enter your TOGETHER_API_KEY (hidden): ").strip()
    if not api_key:
        print("[ABORT] no API key.")
        sys.exit(1)
    client = Together(api_key=api_key)

    print("\n--- Re-querying %d pairs ---" % len(redo))
    print("    model        : %s" % model)
    print("    max_tokens   : %d" % args.max_tokens)
    print("    temperature  : %s\n" % args.temperature)

    # preflight
    try:
        txt, _, lat = call_slm(
            client, model,
            [{"role": "user", "content": "Reply with the single word: ready"}],
            16, 0.0)
        print("[preflight] OK  (%.2fs, reply=%r)" % (lat, txt[:40]))
    except Exception as e:
        print("[ABORT] preflight failed: %r" % e)
        print("        Confirm the endpoint Status is Online on Together.")
        sys.exit(1)

    by_id = {r["id"]: r for r in records}
    succeeded = errored = 0
    for i, r in enumerate(redo, 1):
        was = "ERROR" if r.get("error") else ("TRUNC" if r.get("finish_reason") == "length" else "?")
        print("[%d/%d] %-46s (was: %s)" % (i, len(redo), r["id"], was))
        try:
            text, finish, latency = with_retry(
                lambda: call_slm(client, model, inputs[r["id"]],
                                 args.max_tokens, args.temperature),
                "re-query " + r["id"])
            rec = by_id[r["id"]]
            rec["response"] = text
            rec["finish_reason"] = finish
            rec["latency"] = round(latency, 3)
            rec["error"] = None
            rec["retargeted"] = True
            succeeded += 1
        except Exception as e:
            print("    [ERROR] %r" % e)
            by_id[r["id"]]["retarget_error"] = repr(e)
            errored += 1

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = os.path.join(RESULTS_DIR, "raw-retargeted-%s.json" % stamp)
    blob["records"] = list(by_id.values())
    blob["retargeted_stamp"] = stamp
    blob["retarget_settings"] = {
        "max_tokens": args.max_tokens,
        "temperature": args.temperature,
        "source_raw": raw_file,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(blob, f, ensure_ascii=False, indent=1)

    print("\n" + "=" * 60)
    print(" Retargeting complete.")
    print(" re-queried   : %d" % len(redo))
    print("   succeeded  : %d" % succeeded)
    print("   errored    : %d" % errored)
    print(" merged file  : " + out_path)
    print("=" * 60)
    print("\nNext -- judge the merged raw (no endpoint needed):")
    rel = os.path.relpath(out_path, SCRIPT_DIR)
    print("  python run-eval.py --from-raw " + rel)


if __name__ == "__main__":
    main()
