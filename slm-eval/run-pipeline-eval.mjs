#!/usr/bin/env node
// run-pipeline-eval.mjs -- phase 1 of the held-out eval, run through the REAL
// Wayfinder chat pipeline instead of a raw model endpoint (added 2026-10-14,
// when the SLM was retired).
//
// For each eval pair it does what routes/chat.js does for a paid user:
//   input filter (SS-01) -> scope classifier (SS-04) -> intl detection +
//   translation -> chatHaikuAdvisor (Haiku + BM25 retrieval + curated DB +
//   critical facts + frameworks).
// It writes results/raw-pipeline-<stamp>.json in the same format run-eval.py
// reads, so phase 2 (mechanical checks + Claude judge) is unchanged.
//
// Resumable: re-run with --out <same file> and it skips pairs already done.
// Each invocation stops after --batch pairs so it fits a short shell window.
//
// USAGE (from this folder):
//   node run-pipeline-eval.mjs --out results/raw-pipeline-X.json --batch 30 --concurrency 6
//   node run-pipeline-eval.mjs --model claude-haiku-5-5 ...   (overrides CLAUDE_MODEL_HAIKU)
//   python run-eval.py --from-raw results/raw-pipeline-X.json
// ANTHROPIC_API_KEY comes from the environment, else from ../../wayfinder/.env.
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const EVAL_DIR = path.join(HERE, '..', 'training-data', 'v2.1-eval');
const BACKEND = path.join(HERE, '..', 'backend');

const args = process.argv.slice(2);
const arg = (name, dflt) => { const i = args.indexOf('--' + name); return i >= 0 ? args[i + 1] : dflt; };
const OUT = path.resolve(HERE, arg('out', 'results/raw-pipeline-' + new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14) + '.json'));
const BATCH = parseInt(arg('batch', '1000'), 10);
const CONC = parseInt(arg('concurrency', '4'), 10);
const LIMIT = arg('limit') ? parseInt(arg('limit'), 10) : null;
const PLAN = arg('plan', 'pro');
const ONLY = arg('only', null); // substring filter on pair id, for smoke tests
// 2026-10-16 SPEND GUARD: every run bills Dan's Anthropic account (about $4-5 per full
// Haiku 4.5 run). Never run without his explicit OK for that run.
if (!args.includes('--approved-spend')) {
  console.error('REFUSING TO RUN: this calls the Anthropic API on Dan\'s account (about $4-5 per full Haiku 4.5 run, plus about $3-4 for judging).');
  console.error('Get Dan\'s explicit OK for this run, then add --approved-spend.');
  process.exit(2);
}
if (arg('model')) { process.env.CLAUDE_MODEL_HAIKU = arg('model'); process.env.CLAUDE_MODEL_ADVISOR = arg('model'); }

if (!process.env.ANTHROPIC_API_KEY) {
  const envFile = path.join(BACKEND, '..', '.env');
  const line = fs.readFileSync(envFile, 'utf8').split(/\r?\n/).find(l => l.startsWith('ANTHROPIC_API_KEY='));
  if (!line) { console.error('ANTHROPIC_API_KEY not set and not in wayfinder/.env'); process.exit(1); }
  process.env.ANTHROPIC_API_KEY = line.slice('ANTHROPIC_API_KEY='.length).trim().replace(/^['"]|['"]$/g, '');
}

// Same pair IDs as run-eval.py: sorted *.jsonl, "<file>:<line number>".
function loadPairs() {
  const pairs = [];
  for (const fname of fs.readdirSync(EVAL_DIR).filter(f => f.endsWith('.jsonl')).sort()) {
    const lines = fs.readFileSync(path.join(EVAL_DIR, fname), 'utf8').split('\n');
    lines.forEach((raw, i) => {
      raw = raw.trim();
      if (!raw) return;
      const obj = JSON.parse(raw);
      const msgs = obj.messages;
      const input = msgs.slice(0, -1).filter(m => m.role !== 'system');
      const last = input[input.length - 1];
      pairs.push({ id: `${fname}:${i + 1}`, file: fname, shape: obj.shape || 'unknown',
        history: input.slice(0, -1), userMessage: last ? last.content : '',
        is_korean: /[가-힣]/.test(JSON.stringify(msgs)) });
    });
  }
  const f = ONLY ? pairs.filter(p => p.id.includes(ONLY)) : pairs;
  return LIMIT ? f.slice(0, LIMIT) : f;
}

process.chdir(BACKEND);
const { chatHaikuAdvisor } = await import(path.join(BACKEND, 'services', 'claude.js'));
const { checkInjection, getInjectionRefusal } = await import(path.join(BACKEND, 'services', 'input_filter.js'));
const { classifyScope, getScopeRefusal } = await import(path.join(BACKEND, 'services', 'scope_classifier.js'));
const { detectLanguage, langToCountry, detectCountryFromQuery, buildIntlContext } = await import(path.join(BACKEND, 'services', 'intl-brain.js'));
const { buildIntlSlmBrief } = await import(path.join(BACKEND, 'services', 'intl-slm-enrichment.js'));

async function runOne(p) {
  const t0 = Date.now();
  const msg = p.userMessage;
  const sessionContext = { plan: PLAN, userPlan: PLAN };
  const inj = checkInjection(msg);
  if (inj.blocked) return { response: getInjectionRefusal(), finish_reason: 'stop', mode: 'blocked', sources: [] , t0 };
  const scope = await classifyScope(msg);
  if (scope.label === 'out_of_scope') return { response: getScopeRefusal(scope.domain), finish_reason: 'stop', mode: 'out_of_scope', sources: [], t0 };
  const lang = detectLanguage(msg);
  const country = langToCountry(lang) || detectCountryFromQuery(msg);
  const opts = { scopeLabel: scope.label };
  if (country) {
    opts.intlLang = lang; opts.intlCountry = country;
    try { opts.intlContext = await buildIntlContext(country, msg, lang); } catch (_) { opts.intlContext = ''; }
    try { const e = await buildIntlSlmBrief(msg, sessionContext, {}); if (e && e.englishIntent) opts.retrievalQuery = e.englishIntent; } catch (_) {}
  }
  const r = await chatHaikuAdvisor(p.history, msg, sessionContext, opts);
  const finish = r.stopReason === 'max_tokens' ? 'length' : (r.stopReason === 'end_turn' ? 'stop' : (r.stopReason || 'unknown'));
  return { response: r.response, finish_reason: finish, mode: r.mode, model: r.model, sources: (r.retrievedSources || []).map(s => s.source || s), grounding: r.groundingCheck || null, t0 };
}

const pairs = loadPairs();
const MODEL_LABEL = 'wayfinder-pipeline/haiku-advisor/' + (process.env.CLAUDE_MODEL_HAIKU || 'claude-haiku-4-5-20251001');
let out = { model: MODEL_LABEL, stamp: path.basename(OUT, '.json'), records: [] };
if (fs.existsSync(OUT)) out = JSON.parse(fs.readFileSync(OUT, 'utf8'));
const done = new Set(out.records.filter(r => !r.error).map(r => r.id));
out.records = out.records.filter(r => !r.error);
const todo = pairs.filter(p => !done.has(p.id)).slice(0, BATCH);
console.log(`pairs=${pairs.length} done=${done.size} this-batch=${todo.length} concurrency=${CONC} haiku=${process.env.CLAUDE_MODEL_HAIKU || 'default'}`);
const save = () => {
  const order = new Map(pairs.map((p, i) => [p.id, i]));
  out.records.sort((a, b) => order.get(a.id) - order.get(b.id));
  fs.writeFileSync(OUT, JSON.stringify(out, null, 1));
};
let next = 0;
async function worker() {
  while (next < todo.length) {
    const p = todo[next++];
    const rec = { id: p.id, shape: p.shape, file: p.file, is_korean: p.is_korean };
    try {
      const r = await runOne(p);
      Object.assign(rec, { response: r.response, finish_reason: r.finish_reason, latency: Math.round((Date.now() - r.t0)) / 1000, error: null, mode: r.mode, sources: r.sources, grounding: r.grounding || null });
    } catch (e) {
      Object.assign(rec, { response: '', finish_reason: 'error', latency: null, error: String(e && e.message || e) });
    }
    out.records.push(rec);
    save();
    process.stdout.write(`  ${rec.error ? 'ERR' : 'ok '} ${rec.id} ${rec.latency ?? ''}s ${rec.mode || ''}\n`);
  }
}
await Promise.all(Array.from({ length: Math.max(1, CONC) }, worker));
save();
console.log(`saved ${out.records.length}/${pairs.length} -> ${OUT}`);
process.exit(0);
