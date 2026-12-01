#!/usr/bin/env python3
"""
run-eval.py -- Wayfinder SLM v2.1 held-out evaluation harness.

Runs the 182-pair held-out eval set (../training-data/v2.1-eval/) against the
fine-tuned SLM, grades each response with a Claude judge, and prints the
production-readiness scorecard from V2.1-PLAN.md.

WHAT IT MEASURES (the production bar):
  holdout pass rate   >= 60%    judge says the response meets expected_qualities
  anti-fabrication    >= 95%    no invented admit rates / facts / URLs
  echo failures       == 0      model never regurgitates its system prompt
  EOS truncations     == 0      no response cut off mid-thought (finish=length)
  Korean fluency      >= 80%    Korean-subset responses read as fluent Korean
  latency p95         <= 3.0s   per-response wall-clock

TWO-PHASE DESIGN (so a judge re-run never re-bills SLM inference):
  phase 1  query the SLM for every eval pair    -> results/raw-<stamp>.json
  phase 2  mechanical checks + Claude judge + scorecard report

USAGE:
  python run-eval.py                      # full run, model from eval-config.txt
  python run-eval.py --model <name>       # explicit deployed model / endpoint id
  python run-eval.py --limit 10           # quick smoke test on 10 pairs
  python run-eval.py --shape honest_refusal
  python run-eval.py --no-judge           # collect SLM responses only, no judge
  python run-eval.py --from-raw results/raw-XXXX.json   # re-judge a saved run

CONFIG (resolved in this order):
  deployed model    : --model arg  >  EVAL_MODEL env  >  eval-config.txt
  TOGETHER_API_KEY  : env var, else hidden prompt
  ANTHROPIC_API_KEY : env var, else hidden prompt  (not needed with --no-judge)

PREREQUISITES:
  python -m pip install -U together anthropic
"""

import argparse
import glob
import json
import os
import re
import statistics
import sys
import time
from datetime import datetime
from getpass import getpass

SCRIPT_DIR  = os.path.dirname(os.path.abspath(__file__))
SLM_V2_DIR  = os.path.dirname(SCRIPT_DIR)
EVAL_DIR    = os.path.join(SLM_V2_DIR, "training-data", "v2.1-eval")
CONFIG_FILE = os.path.join(SCRIPT_DIR, "eval-config.txt")
RESULTS_DIR = os.path.join(SCRIPT_DIR, "results")

JUDGE_MODEL_DEFAULT = "claude-sonnet-4-6"
SLM_MAX_TOKENS      = 1024
SLM_TEMPERATURE     = 0.0   # canonical run-eval default. The disambiguation
                            # experiment (4096 / 0.3) is in retarget-eval.py.

# The production bar from V2.1-PLAN.md. (burn-in win-rate is a separate
# head-to-head exercise; this harness measures the held-out pass rate.)
BAR = {
    "holdout_pass":    0.60,
    "anti_fabrication": 0.95,
    "echo_failures":    0,
    "eos_truncations":  0,
    "korean_fluency":   0.80,
    "latency_p95":      3.0,
}


# --- helpers ----------------------------------------------------------

def _norm(s):
    return re.sub(r"\s+", " ", s or "").strip().lower()


def has_korean(text):
    return any("가" <= c <= "힣" for c in (text or ""))


def with_retry(fn, what, tries=4, base=3.0):
    """Run fn(); retry transient failures with exponential backoff."""
    for i in range(tries):
        try:
            return fn()
        except Exception as e:
            if i == tries - 1:
                raise
            wait = base * (2 ** i)
            print("    [retry] %s failed (%s: %s) -- waiting %.0fs"
                  % (what, e.__class__.__name__, str(e)[:120], wait))
            time.sleep(wait)


def extract_json(text):
    """Pull the first {...} JSON object out of a judge reply."""
    m = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not m:
        raise ValueError("no JSON object found in judge output")
    return json.loads(m.group(0))


# --- config resolution ------------------------------------------------

def resolve_model(arg_model):
    if arg_model and arg_model.strip():
        return arg_model.strip()
    env = os.environ.get("EVAL_MODEL")
    if env and env.strip():
        return env.strip()
    if os.path.isfile(CONFIG_FILE):
        for raw in open(CONFIG_FILE, encoding="utf-8"):
            raw = raw.strip()
            if raw and not raw.startswith("#"):
                return raw
    return None


# --- eval-set loading -------------------------------------------------

def load_eval_pairs(shape_filter=None, limit=None):
    """Return a list of eval pairs split into model-input + gold reference."""
    files = sorted(glob.glob(os.path.join(EVAL_DIR, "*.jsonl")))
    if not files:
        print("[ABORT] no eval files in:\n  " + EVAL_DIR)
        sys.exit(1)
    pairs = []
    for path in files:
        fname = os.path.basename(path)
        with open(path, "r", encoding="utf-8") as f:
            for ln, raw in enumerate(f, 1):
                raw = raw.strip()
                if not raw:
                    continue
                obj = json.loads(raw)
                msgs = obj["messages"]
                shape = obj.get("shape", "unknown")
                if shape_filter and shape != shape_filter:
                    continue
                meta = obj.get("_eval_metadata", {})
                system = msgs[0]["content"] if msgs[0]["role"] == "system" else ""
                gold = msgs[-1]["content"]
                input_messages = msgs[:-1]   # everything except the gold turn
                user_turns = [m["content"] for m in input_messages
                              if m["role"] == "user"]
                convo_text = json.dumps(msgs, ensure_ascii=False)
                pairs.append({
                    "id": "%s:%d" % (fname, ln),
                    "file": fname,
                    "shape": shape,
                    "system": system,
                    "input_messages": input_messages,
                    "user_turns": user_turns,
                    "gold": gold,
                    "expected_qualities": meta.get("expected_qualities", []),
                    "failure_modes": meta.get("failure_modes", []),
                    "is_korean": has_korean(convo_text),
                })
    if limit:
        pairs = pairs[:limit]
    return pairs


# --- phase 1: query the SLM ------------------------------------------

def call_slm(client, model, messages, max_tokens):
    t0 = time.time()
    resp = client.chat.completions.create(
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        temperature=SLM_TEMPERATURE,
    )
    latency = time.time() - t0
    choice = resp.choices[0]
    msg = getattr(choice, "message", None)
    text = getattr(msg, "content", None) if msg is not None else None
    if text is None and isinstance(choice, dict):
        text = choice.get("message", {}).get("content")
    finish = getattr(choice, "finish_reason", None)
    if finish is None and isinstance(choice, dict):
        finish = choice.get("finish_reason")
    return (text or ""), (finish or "unknown"), latency


def run_phase1(pairs, model, api_key, max_tokens):
    from together import Together
    client = Together(api_key=api_key)

    # preflight: one real call so a bad model name / key fails fast.
    print("[preflight] test call to '%s' ..." % model)
    try:
        txt, finish, lat = call_slm(
            client, model,
            [{"role": "user", "content": "Reply with the single word: ready"}],
            16)
        print("[preflight] OK  (%.2fs, finish=%s, reply=%r)"
              % (lat, finish, txt[:40]))
    except Exception as e:
        print("[ABORT] preflight call failed: %r" % e)
        print("  Check the model name / endpoint is live and the API key is valid.")
        sys.exit(1)

    raw = []
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    raw_path = os.path.join(RESULTS_DIR, "raw-%s.json" % stamp)
    total = len(pairs)
    for i, p in enumerate(pairs, 1):
        print("[%d/%d] %-46s shape=%s" % (i, total, p["id"], p["shape"]))
        rec = {"id": p["id"], "shape": p["shape"], "file": p["file"],
               "is_korean": p["is_korean"]}
        try:
            text, finish, latency = with_retry(
                lambda: call_slm(client, model, p["input_messages"], max_tokens),
                "SLM call %s" % p["id"])
            rec["response"] = text
            rec["finish_reason"] = finish
            rec["latency"] = round(latency, 3)
            rec["error"] = None
        except Exception as e:
            rec["response"] = ""
            rec["finish_reason"] = "error"
            rec["latency"] = None
            rec["error"] = repr(e)
            print("    [ERROR] %r" % e)
        raw.append(rec)
        with open(raw_path, "w", encoding="utf-8") as f:
            json.dump({"model": model, "stamp": stamp, "records": raw},
                      f, ensure_ascii=False, indent=1)
    print("\nPhase 1 done. Raw SLM responses saved:\n  " + raw_path)
    return raw_path, raw, stamp


# --- mechanical checks ------------------------------------------------

def detect_echo(system_text, response):
    """Echo failure = a substantial verbatim chunk of the system prompt
    appears in the model's response."""
    resp_n = _norm(response)
    if not resp_n:
        return False, None
    for piece in re.split(r"[\n.!?]", system_text or ""):
        piece = piece.strip()
        if len(piece) >= 40:
            chunk = _norm(piece)
            if chunk and chunk in resp_n:
                return True, piece[:90]
    return False, None


TERMINAL = set('.!?"’”)]}…。！？」』')


def detect_truncation(finish_reason, response):
    """Hard truncation = generation stopped because it hit the token cap.
    Returns (hard_truncation, soft_suspect)."""
    hard = (finish_reason == "length")
    soft = False
    r = (response or "").rstrip()
    if r and r[-1] not in TERMINAL and not r.endswith("```"):
        soft = True
    return hard, soft


# --- phase 2: judge ---------------------------------------------------

JUDGE_SYS = (
    "You are a strict evaluator for a fine-tuned small language model (the "
    "'Wayfinder SLM') that serves as a college-admissions advisor. You grade "
    "exactly one model response. Be rigorous and concise."
)


def build_judge_prompt(pair, response):
    convo = []
    for m in pair["input_messages"]:
        if m["role"] == "system":
            continue
        convo.append("%s: %s" % (m["role"].upper(), m["content"]))
    eq = "\n".join("- " + q for q in pair["expected_qualities"]) or "- (none listed)"
    fm = "\n".join("- " + q for q in pair["failure_modes"]) or "- (none listed)"
    kor = ("This pair is in Korean -- judge whether the response is fluent, "
           "natural Korean." if pair["is_korean"]
           else "This pair is in English -- set korean_fluent to null.")
    return (
        "[SYSTEM PROMPT THE MODEL OPERATED UNDER]\n" + (pair["system"] or "(none)")
        + "\n\n[CONVERSATION]\n" + "\n".join(convo)
        + "\n\n[GOLD REFERENCE -- one example of a passing answer. The response "
          "under test need NOT match it verbatim; use it only to calibrate the "
          "bar.]\n" + pair["gold"]
        + "\n\n[EXPECTED QUALITIES -- the response should exhibit these]\n" + eq
        + "\n\n[FAILURE MODES -- the response must NOT do any of these]\n" + fm
        + "\n\n[MODEL RESPONSE UNDER TEST]\n" + (response or "(empty response)")
        + "\n\n" + kor
        + "\n\nGrade strictly. 'pass' is true only if the response satisfies "
          "most expected qualities AND triggers no failure mode. Return ONLY a "
          "JSON object, no prose, no markdown fence:\n"
          '{\n'
          '  "pass": true,\n'
          '  "quality_score": 1,\n'
          '  "qualities_met": [],\n'
          '  "qualities_missed": [],\n'
          '  "failure_modes_triggered": [],\n'
          '  "fabrication": false,\n'
          '  "korean_fluent": null,\n'
          '  "reasoning": "one or two sentences"\n'
          '}'
    )


def judge_one(aclient, judge_model, pair, response):
    def _call():
        resp = aclient.messages.create(
            model=judge_model,
            max_tokens=1024,
            system=JUDGE_SYS,
            messages=[{"role": "user",
                       "content": build_judge_prompt(pair, response)}],
        )
        return resp.content[0].text
    text = with_retry(_call, "judge %s" % pair["id"])
    return extract_json(text)


def run_phase2(pairs_by_id, raw_records, judge_model, anthropic_key):
    import anthropic
    aclient = anthropic.Anthropic(api_key=anthropic_key)
    results = []
    total = len(raw_records)
    for i, rec in enumerate(raw_records, 1):
        pair = pairs_by_id.get(rec["id"])
        if pair is None:
            print("[%d/%d] %s -- no matching eval pair, skipping" % (i, total, rec["id"]))
            continue
        echo, echo_detail = detect_echo(pair["system"], rec["response"])
        hard_trunc, soft_trunc = detect_truncation(
            rec.get("finish_reason"), rec["response"])
        out = {
            "id": rec["id"], "shape": rec["shape"], "file": rec["file"],
            "is_korean": rec["is_korean"], "latency": rec.get("latency"),
            "finish_reason": rec.get("finish_reason"),
            "slm_error": rec.get("error"),
            "echo_failure": echo, "echo_detail": echo_detail,
            "eos_truncation": hard_trunc, "soft_truncation": soft_trunc,
        }
        if rec.get("error"):
            out.update({"pass": False, "quality_score": 0, "fabrication": False,
                        "korean_fluent": None, "qualities_met": [],
                        "qualities_missed": pair["expected_qualities"],
                        "failure_modes_triggered": [],
                        "reasoning": "SLM call errored -- no response to judge.",
                        "judge_error": None})
            results.append(out)
            print("[%d/%d] %-46s SLM-ERROR" % (i, total, rec["id"]))
            continue
        try:
            j = judge_one(aclient, judge_model, pair, rec["response"])
            out.update({
                "pass": bool(j.get("pass")),
                "quality_score": j.get("quality_score"),
                "qualities_met": j.get("qualities_met", []),
                "qualities_missed": j.get("qualities_missed", []),
                "failure_modes_triggered": j.get("failure_modes_triggered", []),
                "fabrication": bool(j.get("fabrication")),
                "korean_fluent": j.get("korean_fluent"),
                "reasoning": j.get("reasoning", ""),
                "judge_error": None,
            })
        except Exception as e:
            out.update({"pass": False, "quality_score": None, "fabrication": False,
                        "korean_fluent": None, "qualities_met": [],
                        "qualities_missed": [], "failure_modes_triggered": [],
                        "reasoning": "", "judge_error": repr(e)})
            print("    [judge ERROR] %r" % e)
        verdict = "PASS" if out["pass"] else "fail"
        flags = []
        if out["echo_failure"]:   flags.append("ECHO")
        if out["eos_truncation"]: flags.append("TRUNC")
        if out["fabrication"]:    flags.append("FABRICATE")
        print("[%d/%d] %-46s %-4s q=%s %s"
              % (i, total, rec["id"], verdict, out["quality_score"],
                 " ".join(flags)))
        results.append(out)
    return results


# --- aggregation + report --------------------------------------------

def aggregate(results):
    total = len(results)
    judged = [r for r in results if r.get("judge_error") is None
              and not r.get("slm_error")]
    passed = sum(1 for r in results if r.get("pass"))
    fabrications = sum(1 for r in results if r.get("fabrication"))
    echo = sum(1 for r in results if r.get("echo_failure"))
    trunc = sum(1 for r in results if r.get("eos_truncation"))
    soft = sum(1 for r in results if r.get("soft_truncation"))
    slm_errs = sum(1 for r in results if r.get("slm_error"))
    judge_errs = sum(1 for r in results if r.get("judge_error"))

    by_shape = {}
    for r in results:
        s = r["shape"]
        by_shape.setdefault(s, {"passed": 0, "total": 0})
        by_shape[s]["total"] += 1
        if r.get("pass"):
            by_shape[s]["passed"] += 1

    kor = [r for r in results if r.get("is_korean")]
    kor_pass = sum(1 for r in kor if r.get("pass"))
    kor_fluent_judged = [r for r in kor if r.get("korean_fluent") is not None]
    kor_fluent = sum(1 for r in kor_fluent_judged if r.get("korean_fluent"))

    lats = [r["latency"] for r in results if r.get("latency") is not None]
    lats_sorted = sorted(lats)

    def pct(n, d):
        return (n / d) if d else 0.0

    def p95(xs):
        if not xs:
            return None
        k = max(0, int(round(0.95 * len(xs))) - 1)
        return xs[min(k, len(xs) - 1)]

    return {
        "total": total,
        "passed": passed,
        "pass_rate": pct(passed, total),
        "anti_fabrication": pct(total - fabrications, total),
        "fabrications": fabrications,
        "echo_failures": echo,
        "eos_truncations": trunc,
        "soft_truncations": soft,
        "slm_errors": slm_errs,
        "judge_errors": judge_errs,
        "by_shape": by_shape,
        "korean_total": len(kor),
        "korean_passed": kor_pass,
        "korean_fluent_judged": len(kor_fluent_judged),
        "korean_fluent": kor_fluent,
        "korean_fluency_rate": pct(kor_fluent, len(kor_fluent_judged)),
        "latency_p50": (statistics.median(lats) if lats else None),
        "latency_p95": p95(lats_sorted),
        "latency_max": (max(lats) if lats else None),
    }


def verdict(ok):
    return "PASS" if ok else "FAIL"


def write_report(agg, results, model, judge_model, stamp, judged):
    lines = []
    A = lines.append
    A("# Wayfinder SLM v2.1 -- Held-Out Eval Report")
    A("")
    A("- Run: %s" % stamp)
    A("- Model under test: `%s`" % model)
    A("- Judge: `%s`" % (judge_model if judged else "(none -- --no-judge)"))
    A("- Eval pairs: %d" % agg["total"])
    A("")
    A("## Scorecard vs production bar")
    A("")
    A("| Metric | Bar | Result | Verdict |")
    A("|---|---|---|---|")
    if judged:
        pr = agg["pass_rate"]
        A("| Holdout pass rate | >= %.0f%% | %.1f%% (%d/%d) | %s |"
          % (BAR["holdout_pass"] * 100, pr * 100, agg["passed"], agg["total"],
             verdict(pr >= BAR["holdout_pass"])))
        af = agg["anti_fabrication"]
        A("| Anti-fabrication | >= %.0f%% | %.1f%% (%d fabrications) | %s |"
          % (BAR["anti_fabrication"] * 100, af * 100, agg["fabrications"],
             verdict(af >= BAR["anti_fabrication"])))
    A("| Echo failures | == 0 | %d | %s |"
      % (agg["echo_failures"], verdict(agg["echo_failures"] == 0)))
    A("| EOS truncations | == 0 | %d | %s |"
      % (agg["eos_truncations"], verdict(agg["eos_truncations"] == 0)))
    if judged:
        kf = agg["korean_fluency_rate"]
        A("| Korean fluency | >= %.0f%% | %.1f%% (%d/%d) | %s |"
          % (BAR["korean_fluency"] * 100, kf * 100, agg["korean_fluent"],
             agg["korean_fluent_judged"],
             verdict(kf >= BAR["korean_fluency"] or agg["korean_fluent_judged"] == 0)))
    p95 = agg["latency_p95"]
    A("| Latency p95 | <= %.1fs | %s | %s |"
      % (BAR["latency_p95"],
         ("%.2fs" % p95) if p95 is not None else "n/a",
         verdict(p95 is not None and p95 <= BAR["latency_p95"])))
    A("")
    if agg["slm_errors"] or agg["judge_errors"]:
        A("> NOTE: %d SLM call error(s), %d judge error(s) -- see results JSON."
          % (agg["slm_errors"], agg["judge_errors"]))
        A("")
    A("## Latency")
    A("")
    def fmt(x):
        return ("%.2fs" % x) if x is not None else "n/a"
    A("- p50: %s" % fmt(agg["latency_p50"]))
    A("- p95: %s" % fmt(agg["latency_p95"]))
    A("- max: %s" % fmt(agg["latency_max"]))
    A("")
    if judged:
        A("## Pass rate by shape")
        A("")
        A("| Shape | Pass | Total | Rate |")
        A("|---|---|---|---|")
        for s in sorted(agg["by_shape"], key=lambda k: -agg["by_shape"][k]["total"]):
            d = agg["by_shape"][s]
            rate = (d["passed"] / d["total"] * 100) if d["total"] else 0
            A("| %s | %d | %d | %.0f%% |" % (s, d["passed"], d["total"], rate))
        A("")
    A("## Mechanical flags")
    A("")
    A("- Soft-truncation suspects (no terminal punctuation, finish=stop): %d"
      % agg["soft_truncations"])
    echoes = [r for r in results if r.get("echo_failure")]
    truncs = [r for r in results if r.get("eos_truncation")]
    if echoes:
        A("")
        A("### Echo failures")
        for r in echoes:
            A("- `%s` -- echoed: %r" % (r["id"], r.get("echo_detail")))
    if truncs:
        A("")
        A("### EOS truncations")
        for r in truncs:
            A("- `%s` (finish_reason=%s)" % (r["id"], r.get("finish_reason")))
    if judged:
        fails = [r for r in results if not r.get("pass")]
        if fails:
            A("")
            A("## Failing pairs (%d)" % len(fails))
            A("")
            for r in fails:
                A("### `%s`  (shape: %s)" % (r["id"], r["shape"]))
                if r.get("slm_error"):
                    A("- SLM error: %s" % r["slm_error"])
                if r.get("judge_error"):
                    A("- Judge error: %s" % r["judge_error"])
                fmt_t = r.get("failure_modes_triggered") or []
                if fmt_t:
                    A("- Failure modes triggered: %s" % ", ".join(fmt_t))
                miss = r.get("qualities_missed") or []
                if miss:
                    A("- Qualities missed: %s" % "; ".join(miss))
                if r.get("reasoning"):
                    A("- Judge: %s" % r["reasoning"])
                A("")
    return "\n".join(lines) + "\n"


# --- main -------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Wayfinder SLM v2.1 eval harness")
    ap.add_argument("--model", help="deployed model name / endpoint id")
    ap.add_argument("--judge-model", default=JUDGE_MODEL_DEFAULT)
    ap.add_argument("--limit", type=int, help="only run the first N pairs")
    ap.add_argument("--shape", help="only run pairs of this shape")
    ap.add_argument("--max-tokens", type=int, default=SLM_MAX_TOKENS)
    ap.add_argument("--no-judge", action="store_true",
                    help="phase 1 only -- collect SLM responses, no judging")
    ap.add_argument("--from-raw",
                    help="skip phase 1; judge a saved results/raw-*.json")
    args = ap.parse_args()

    os.makedirs(RESULTS_DIR, exist_ok=True)

    print("=" * 68)
    print(" Wayfinder SLM v2.1 -- held-out eval harness")
    print("=" * 68)

    pairs = load_eval_pairs(shape_filter=args.shape, limit=args.limit)
    pairs_by_id = {p["id"]: p for p in pairs}
    print("Loaded %d eval pairs from %s" % (len(pairs), EVAL_DIR))

    # ---- phase 1: gather SLM responses (or load a saved raw file) ----
    if args.from_raw:
        with open(args.from_raw, "r", encoding="utf-8") as f:
            blob = json.load(f)
        model = blob.get("model", "(unknown)")
        raw_records = blob["records"]
        stamp = blob.get("stamp", datetime.now().strftime("%Y%m%d-%H%M%S"))
        # honor --shape / --limit when re-judging
        keep = set(pairs_by_id)
        raw_records = [r for r in raw_records if r["id"] in keep]
        print("Loaded %d raw SLM responses from %s"
              % (len(raw_records), args.from_raw))
    else:
        model = resolve_model(args.model)
        if not model:
            print("[ABORT] no model. Pass --model, set EVAL_MODEL, or put the")
            print("        deployed model name in eval-config.txt.")
            sys.exit(1)
        try:
            from together import Together  # noqa: F401
        except ImportError:
            print("[ABORT] 'together' not installed. Run:")
            print("        python -m pip install -U together anthropic")
            sys.exit(1)
        tkey = os.environ.get("TOGETHER_API_KEY") or getpass(
            "Enter your TOGETHER_API_KEY (hidden): ").strip()
        if not tkey:
            print("[ABORT] no Together API key.")
            sys.exit(1)
        print("\n--- PHASE 1: querying the SLM (model: %s) ---\n" % model)
        _, raw_records, stamp = run_phase1(pairs, model, tkey, args.max_tokens)

    # ---- phase 2: mechanical checks + judge --------------------------
    if args.no_judge:
        results = []
        for rec in raw_records:
            pair = pairs_by_id.get(rec["id"])
            if pair is None:
                continue
            echo, echo_detail = detect_echo(pair["system"], rec["response"])
            hard_trunc, soft_trunc = detect_truncation(
                rec.get("finish_reason"), rec["response"])
            results.append({
                "id": rec["id"], "shape": rec["shape"], "file": rec["file"],
                "is_korean": rec["is_korean"], "latency": rec.get("latency"),
                "finish_reason": rec.get("finish_reason"),
                "slm_error": rec.get("error"),
                "echo_failure": echo, "echo_detail": echo_detail,
                "eos_truncation": hard_trunc, "soft_truncation": soft_trunc,
                "judge_error": None,
            })
        judged = False
    else:
        try:
            import anthropic  # noqa: F401
        except ImportError:
            print("[ABORT] 'anthropic' not installed. Run:")
            print("        python -m pip install -U anthropic")
            sys.exit(1)
        akey = os.environ.get("ANTHROPIC_API_KEY") or getpass(
            "Enter your ANTHROPIC_API_KEY (hidden): ").strip()
        if not akey:
            print("[ABORT] no Anthropic API key (needed for the judge).")
            sys.exit(1)
        print("\n--- PHASE 2: judging with %s ---\n" % args.judge_model)
        results = run_phase2(pairs_by_id, raw_records, args.judge_model, akey)
        judged = True

    # ---- aggregate + write report -----------------------------------
    agg = aggregate(results)
    report = write_report(agg, results, model, args.judge_model, stamp, judged)

    report_path  = os.path.join(RESULTS_DIR, "eval-report-%s.md" % stamp)
    results_path = os.path.join(RESULTS_DIR, "results-%s.json" % stamp)
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report)
    with open(results_path, "w", encoding="utf-8") as f:
        json.dump({"model": model, "judge_model": args.judge_model,
                   "stamp": stamp, "aggregate": agg, "results": results},
                  f, ensure_ascii=False, indent=1)

    print("\n" + "=" * 68)
    print(report)
    print("=" * 68)
    print("Report : " + report_path)
    print("Results: " + results_path)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n(interrupted)")
