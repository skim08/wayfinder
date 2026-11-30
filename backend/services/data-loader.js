/**
 * Shared data loader: the deploy's own copy first, GitHub (with a token) second,
 * the persistent disk last. In-memory TTL cache on top.
 *
 * History: on Render, backend/data/ is a persistent disk. A disk mounted over a
 * folder hides the copies of the data files each deploy ships, so new grinder
 * commits never reached production. The first fix fetched GitHub's public raw
 * URLs every 5 minutes. On 2026-10-13 the repo became private, those URLs began
 * returning 404, and every load fell through to the disk copy.
 *
 * Order now (2026-10-14 PRIVATE REPO FIX):
 *   1. In-memory cache with TTL (default 5 min).
 *   2. Production only: the copy shipped with this deploy. The build copies
 *      backend/data/scraped/ to seed-data/ (outside the disk mount), so it
 *      always matches the deployed commit, and every push to main redeploys.
 *   3. GitHub raw, only when WAYFINDER_GH_TOKEN / GITHUB_TOKEN / GH_TOKEN is set.
 *   4. Whatever is on the disk.
 * Data found in step 2 or 3 is also written to the disk (production only) so
 * code that reads the disk directly, such as the chat's curated search, sees it.
 */

import fs from 'fs';
import path from 'path';
import https from 'https';

const GH_RAW_BASE = 'https://raw.githubusercontent.com/miknad1496/wayfinder/main/backend';
const DEFAULT_TTL = 5 * 60 * 1000; // 5 minutes
const _caches = new Map(); // relPath -> { data, timestamp, source }

function _isProduction() {
  return process.env.NODE_ENV === 'production';
}

/** The GitHub token the server already uses for grinder-write, if any. */
export function githubToken() {
  return process.env.WAYFINDER_GH_TOKEN || process.env.GITHUB_TOKEN || process.env.GH_TOKEN || '';
}

/**
 * Request headers for a GitHub raw-file URL. The token is only ever attached
 * to raw.githubusercontent.com, never to a redirect target on another host.
 */
export function githubRawHeaders(url, userAgent = 'wayfinder-loader') {
  const headers = { 'User-Agent': userAgent };
  const tok = githubToken();
  if (tok && String(url).startsWith('https://raw.githubusercontent.com/')) {
    headers.Authorization = `token ${tok}`;
  }
  return headers;
}

function _fetchUrl(url, depth = 0) {
  return new Promise((resolve, reject) => {
    https.get(url, { headers: githubRawHeaders(url) }, (res) => {
      if ((res.statusCode === 301 || res.statusCode === 302) && res.headers.location && depth < 5) {
        res.resume();
        return resolve(_fetchUrl(res.headers.location, depth + 1));
      }
      if (res.statusCode !== 200) {
        res.resume();
        return reject(new Error(`HTTP ${res.statusCode}`));
      }
      const chunks = [];
      res.on('data', c => chunks.push(c));
      res.on('end', () => resolve(Buffer.concat(chunks)));
      res.on('error', reject);
    }).on('error', reject);
  });
}

/**
 * Path of the copy of a data/scraped/ file that the build shipped outside the
 * disk mount, or null. When several candidates exist, the newest one wins.
 */
export function shippedCopyPath(relPath, backendDir) {
  const rel = String(relPath || '').replace(/\\/g, '/');
  const prefix = 'data/scraped/';
  if (!rel.startsWith(prefix)) return null;
  const rest = rel.slice(prefix.length);
  if (!rest || rest.includes('..')) return null;
  const candidates = [
    path.join(backendDir, 'seed-data', rest),            // package.json build: cp -r backend/data/scraped backend/seed-data
    path.join(backendDir, 'seed-data', 'scraped', rest), // the same cp when seed-data/ already existed
    path.join(backendDir, '..', 'seed-data', rest),      // where services/data-sync.js looks
  ];
  let best = null;
  for (const p of candidates) {
    try {
      const st = fs.statSync(p);
      if (st.isFile() && st.size > 0 && (!best || st.mtimeMs > best.mtimeMs)) best = { p, mtimeMs: st.mtimeMs };
    } catch (_) { /* not there */ }
  }
  return best ? best.p : null;
}

function _writeDiskIfChanged(localPath, buf) {
  if (!_isProduction()) return;
  try {
    let same = false;
    try { same = fs.readFileSync(localPath).equals(buf); } catch (_) { /* no disk copy yet */ }
    if (!same) {
      fs.mkdirSync(path.dirname(localPath), { recursive: true });
      fs.writeFileSync(localPath, buf);
    }
  } catch (_) { /* disk write failed, but we have the data, so keep going */ }
}

/**
 * Load a JSON file: shipped copy (production), then GitHub with a token, then disk.
 * @param {string} relPath relative path from backend/, e.g. 'data/scraped/programs.json'
 * @param {string} backendDir absolute path to the backend dir (pass __dirname/..)
 * @param {number} ttlMs cache TTL in ms (default 5 minutes)
 * @returns {Promise<object|null>} parsed JSON, or null if no source worked
 */
export async function loadJsonFresh(relPath, backendDir, ttlMs = DEFAULT_TTL) {
  const cached = _caches.get(relPath);
  if (cached && (Date.now() - cached.timestamp) < ttlMs) return cached.data;

  const localPath = path.join(backendDir, relPath);

  // 1. The copy shipped with this deploy
  if (_isProduction()) {
    const shipped = shippedCopyPath(relPath, backendDir);
    if (shipped) {
      try {
        const buf = fs.readFileSync(shipped);
        const data = JSON.parse(buf.toString('utf8'));
        _caches.set(relPath, { data, timestamp: Date.now(), source: 'shipped' });
        _writeDiskIfChanged(localPath, buf);
        return data;
      } catch (e) {
        console.warn(`[loader] shipped copy unreadable for ${relPath}: ${e.message}`);
      }
    }
  }

  // 2. GitHub, only with a token (the repo is private since 2026-10-13)
  if (githubToken()) {
    try {
      const buf = await _fetchUrl(`${GH_RAW_BASE}/${relPath}`);
      const data = JSON.parse(buf.toString('utf8'));
      _caches.set(relPath, { data, timestamp: Date.now(), source: 'github' });
      _writeDiskIfChanged(localPath, buf);
      return data;
    } catch (ghErr) {
      console.warn(`[loader] GitHub fetch failed for ${relPath}: ${ghErr.message}; falling back to disk`);
    }
  }

  // 3. Disk
  try {
    const raw = fs.readFileSync(localPath, 'utf8');
    const data = JSON.parse(raw);
    _caches.set(relPath, { data, timestamp: Date.now(), source: 'disk' });
    return data;
  } catch (diskErr) {
    console.error(`[loader] disk fallback failed for ${relPath}: ${diskErr.message}`);
    return null;
  }
}

/**
 * Manually clear a cache entry (useful for admin endpoints / testing).
 */
export function clearCache(relPath) {
  if (relPath) _caches.delete(relPath);
  else _caches.clear();
}

/**
 * Get cache stats for diagnostics, including where each file came from.
 */
export function getCacheStats() {
  const out = [];
  for (const [k, v] of _caches.entries()) {
    out.push({ key: k, ageMs: Date.now() - v.timestamp, source: v.source || 'unknown' });
  }
  return out;
}
