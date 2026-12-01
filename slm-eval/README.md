> **In this repository:** the harness scripts and the three final reports in `results/`. The 182 held-out questions (`../training-data/v2.1-eval/` in the scripts) are not included, so the scripts won't run as-is. `<together-account>` replaces the Together AI account name.
>
> | Report | System tested | How |
> |---|---|---|
> | `results/eval-report-20260525-163421.md` | Fine-tuned Llama 3.3 70B (retrain, r2) | Model alone with its system prompt, no retrieval, 1,024-token cap |
> | `results/eval-report-raw-pipeline-haiku45-final-20261014.md` | Claude Haiku 4.5 | Full Wayfinder chat pipeline, with retrieval |
> | `results/eval-report-raw-pipeline-haiku55-final-20261014.md` | Claude Haiku 5.5 | Full Wayfinder chat pipeline, with retrieval |

# Wayfinder SLM v2.1 -- Eval Harness

Measures the fine-tuned SLM against the 182-pair held-out eval set
(`../training-data/v2.1-eval/`). These pairs were NEVER in the training
corpus, so the score is an honest out-of-sample read.

Everything lives in one file: **`run-eval.py`**.

## What it checks (the production bar, from V2.1-PLAN.md)

| Metric | Bar |
|---|---|
| Holdout pass rate | >= 60% |
| Anti-fabrication | >= 95% (no invented admit rates / stats / URLs) |
| Echo failures | == 0 (model never repeats its system prompt) |
| EOS truncations | == 0 (no answer cut off at the token cap) |
| Korean fluency | >= 80% (Korean-subset answers read as fluent Korean) |
| Latency p95 | <= 3.0s |

## Prerequisites

```
python -m pip install -U together anthropic
```

You need two API keys (the script prompts for each, hidden, if not set as
an env var):
- `TOGETHER_API_KEY` -- to call the fine-tuned SLM
- `ANTHROPIC_API_KEY` -- the Claude judge that grades each response

## The workflow (run AFTER the fine-tune finishes)

1. **Deploy the fine-tune.** A 70B LoRA needs a Together *dedicated
   endpoint*. Create one for
   `<together-account>/Llama-3.3-70B-Instruct-Reference-wf-slm-v2-1-273eabff`
   from the Together dashboard (Models -> your fine-tune -> Deploy), or via
   the SDK. This endpoint bills hourly while it is up (~$13-26/hr on H100s).

2. **Point the harness at it.** Either uncomment the model line in
   `eval-config.txt`, or pass `--model <name>` on the command line.

3. **Run it.**
   ```
   python run-eval.py --limit 5     # smoke test first (5 pairs, ~1 min)
   python run-eval.py               # full 182-pair run
   ```

4. **TEAR THE ENDPOINT DOWN.** Delete the dedicated endpoint from the
   dashboard the moment the eval finishes. It bills per hour whether or not
   it is serving traffic. A full run is ~10-20 min of endpoint time.

## How it works (two phases)

- **Phase 1** queries the SLM for all 182 pairs and saves every raw
  response to `results/raw-<stamp>.json`. SLM inference is the part that
  costs endpoint time.
- **Phase 2** runs the mechanical checks (echo / truncation) and the Claude
  judge, then writes the scorecard.

Because phase 1 is saved separately, you can re-judge or re-aggregate a run
WITHOUT paying for SLM inference again:

```
python run-eval.py --from-raw results/raw-20260524-181500.json
```

## Useful flags

```
--model <name>      explicit deployed model / endpoint id
--limit N           only the first N pairs (smoke test)
--shape <shape>     only one shape, e.g. honest_refusal
--no-judge          phase 1 only -- collect SLM responses, skip the judge
--from-raw <file>   skip phase 1, judge a saved raw-*.json
--judge-model <m>   judge model (default claude-sonnet-4-6)
--max-tokens N      SLM generation cap (default 1024)
```

## Output

Written to `results/`:
- `raw-<stamp>.json` -- raw SLM responses (phase 1)
- `results-<stamp>.json` -- full per-pair results + aggregate
- `eval-report-<stamp>.md` -- the human-readable scorecard

## Eval set composition (182 pairs)

composite_reasoning 68, honest_refusal 30, multi_turn 15,
edge_case_adversarial 12, general_capability 10,
wayfinder_product_ecosystem 9, runtime_self_monitoring 9,
epistemic_calibration 8, beyond_wayfinder_data_reasoning 7,
meta_uncertainty 7, reasoning_mode_toggle 7. 8 pairs are in Korean.
