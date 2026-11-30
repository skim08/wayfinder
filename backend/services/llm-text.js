// llm-text.js -- 2026-10-14
// Helpers for reading Claude API responses safely across model generations.
//
// textOf(resp): joins every text block in a Messages API response. Newer models
// (claude-haiku-5-5 and other 5.x models) can return a thinking block before the
// text block, so the old `resp.content[0].text` pattern returns '' for them. For
// older models the result is identical to content[0].text.
//
// maxTokensFor(model, n): models that think before answering spend part of
// max_tokens on the thinking. For 5.x models this adds headroom so the answer
// itself isn't cut off. Older models get n unchanged.

export function textOf(resp) {
  const blocks = resp && Array.isArray(resp.content) ? resp.content : [];
  return blocks
    .filter(b => b && b.type === 'text' && typeof b.text === 'string')
    .map(b => b.text)
    .join('');
}

export function modelGeneration(model) {
  const m = /claude-(?:haiku|sonnet|opus|fable)-(\d+)/i.exec(String(model || ''));
  return m ? Number(m[1]) : 0;
}

export function maxTokensFor(model, maxTokens) {
  const n = Number(maxTokens) || 0;
  if (modelGeneration(model) < 5) return n;
  return Math.min(Math.max(n * 2, n + 2048), 32000);
}

// ungroundedNumbers(answer, context): a cheap, log-only grounding check. Finds the
// specific figures in an answer (percentages, dollar amounts, month + day dates)
// and returns the ones that don't appear in the context the model was given. Pass
// the system prompt plus the USER turns only, so a figure the model made up in an
// earlier reply doesn't count as grounded. A hit doesn't prove the figure is wrong
// (it may be common knowledge), but the rate shows where the knowledge base has gaps.
const _MONTH_NAMES = ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november', 'december'];
const _MONTH_RE = '(?:january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)';
const _DATE_RE = new RegExp('\\b(' + _MONTH_RE + ')\\.?\\s+(\\d{1,2})(?:st|nd|rd|th)?(?![\\d,])', 'gi');
const _ISO_DATE_RE = /\b\d{4}-(\d{2})-(\d{2})\b/g;
const _MONEY_RE = /\$\s?(\d[\d,]*(?:\.\d+)?)(\s?(?:k|m|million|billion)\b)?/gi;
const _PCT_RE = /(?<![\d.])(\d{1,3}(?:\.\d+)?)\s?(?:%|percent\b)/gi;
const _NUM_RE = /(?<![\d.])(\d[\d,]*(?:\.\d+)?)(\s?(?:k|m|million|billion)\b)?/gi;

function _num(digits, unit) {
  let v = parseFloat(String(digits).replace(/,/g, ''));
  if (!isFinite(v)) return null;
  const u = String(unit || '').trim().toLowerCase();
  if (u === 'k') v *= 1e3; else if (u === 'm' || u === 'million') v *= 1e6; else if (u === 'billion') v *= 1e9;
  return Math.round(v * 100) / 100;
}
function _monthIndex(word) {
  const w = String(word).toLowerCase().slice(0, 3);
  return _MONTH_NAMES.findIndex(m => m.startsWith(w));
}

export function ungroundedNumbers(answer, context) {
  const ctx = String(context || '');
  const ctxNums = new Set();
  const ctxPcts = new Set();
  const ctxDates = new Set();
  for (const m of ctx.matchAll(_NUM_RE)) { const v = _num(m[1], m[2]); if (v !== null) ctxNums.add(v); }
  for (const m of ctx.matchAll(_PCT_RE)) { const v = _num(m[1]); if (v !== null) ctxPcts.add(v); }
  for (const m of ctx.matchAll(_DATE_RE)) ctxDates.add(_monthIndex(m[1]) + '-' + Number(m[2]));
  for (const m of ctx.matchAll(_ISO_DATE_RE)) ctxDates.add((Number(m[1]) - 1) + '-' + Number(m[2]));

  const text = String(answer || '');
  const out = [];
  const seen = new Set();
  let checked = 0;
  const consider = (key, raw, grounded) => {
    if (seen.has(key)) return;
    seen.add(key);
    checked++;
    if (!grounded) out.push(raw.trim());
  };
  for (const m of text.matchAll(_MONEY_RE)) {
    const v = _num(m[1], m[2]);
    if (v !== null) consider('$' + v, m[0], ctxNums.has(v));
  }
  for (const m of text.matchAll(_PCT_RE)) {
    const v = _num(m[1]);
    if (v !== null) consider(v + '%', m[0], ctxPcts.has(v));
  }
  for (const m of text.matchAll(_DATE_RE)) {
    const key = _monthIndex(m[1]) + '-' + Number(m[2]);
    consider('d' + key, m[0], ctxDates.has(key));
  }
  return { checked, ungrounded: out };
}
