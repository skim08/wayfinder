See README.md -- everything is documented there.
Quick start (after the fine-tune is deployed to an endpoint):
  python -m pip install -U together anthropic
  python run-eval.py --limit 5      (smoke test)
  python run-eval.py                (full run)
Then DELETE the Together dedicated endpoint so it stops billing.

======================================================================
PIPELINE EVAL (added 2026-10-14, after the SLM was retired)
======================================================================
This is now the main use of the eval set: it runs the 182 held-out pairs
through the REAL Wayfinder chat pipeline (input filter, scope classifier,
Korean translation, chatHaikuAdvisor with retrieval) and judges the answers
with the same judge and scorecard as run-eval.py. Use it before and after any
change to prompts, retrieval, the knowledge base or the chat model.

Needs: Node 18+ and Python 3 with `anthropic` installed. The Anthropic key is
read from ANTHROPIC_API_KEY, else from wayfinder/.env. Nothing is deployed.

Phase 1 -- answers (resumable; each run does up to --batch pairs):
  node run-pipeline-eval.mjs --out results/raw-pipeline-NAME.json --batch 100 --concurrency 14
  (run the same command again until it says saved 182/182)
  Options: --model claude-haiku-5-5   (sets CLAUDE_MODEL_ADVISOR and CLAUDE_MODEL_HAIKU)
           --plan free                (default pro)
           --only <text>              (only pair ids containing the text, for smoke tests)
  A/B a prompt rule: WAYFINDER_FIGURES_RULE=off node run-pipeline-eval.mjs ...

Phase 2 -- judge (resumable, parallel):
  python judge-resumable.py results/raw-pipeline-NAME.json --workers 12
  (run again until it prints DONE; the report is results/eval-report-raw-pipeline-NAME.md)

Reading results:
  - Run-to-run noise is about +/-4 points on pass rate. Compare several runs
    before trusting a small difference.
  - Each raw record also has "grounding": figures (%, $, dates) in the answer
    that were not in the context the model was given. Lower is better.
  - The 9 wayfinder_product_ecosystem pairs still have May answer keys, so the
    judge marks real features (Timeline Coach etc.) as invented. Refresh them
    before using that shape.
  - Cost: about $4-5 per Haiku 4.5 run plus about $3 for the judge.
