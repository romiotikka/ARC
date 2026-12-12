// FIBA LiveStats match id discovery helpers, shared by collectors whose
// official site does not publish the LiveStats id for every game.
//
// LiveStats ids are global and sequential: an id is assigned when the game is
// created in the Genius system (often weeks before tip-off) and its data.json
// returns 403 until the game is played. A played game's data.json supports
// HTTP Range requests, so the first ~600 bytes (team 1 name, period) and the
// Last-Modified header (roughly the end of the game) cost one tiny request.

export const LIVESTATS_DATA_URL = (matchId) =>
  `https://fibalivestats.dcd.shared.geniussports.com/data/${matchId}/data.json`;

const HEADERS = { "User-Agent": "Mozilla/5.0 (ARC basketball data collector)" };

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function fetchWithRetry(url, init, fetchImpl, attempts = 3) {
  let lastError;
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    try {
      const response = await fetchImpl(url, init);
      // 403/404: not published (unplayed or unused id). Not worth retrying.
      if (response.status === 403 || response.status === 404) return response;
      if (response.status >= 500 || response.status === 429) {
        lastError = new Error(`HTTP ${response.status}`);
      } else {
        return response;
      }
    } catch (error) {
      lastError = error;
    }
    await sleep(400 * (attempt + 1));
  }
  throw lastError;
}

/**
 * Cheap probe of one id: { matchId, home, period, modified } for a published
 * game, null when the id is unpublished. Throws only on repeated network errors.
 */
export async function fetchLiveStatsHead(matchId, { fetchImpl = fetch, bytes = 1100 } = {}) {
  // ~1100 bytes reach the home team's name and code ("code" follows the logos).
  const response = await fetchWithRetry(
    LIVESTATS_DATA_URL(matchId),
    { headers: { ...HEADERS, Range: `bytes=0-${bytes}` } },
    fetchImpl,
  );
  if (response.status !== 206 && response.status !== 200) return null;
  const text = await response.text();
  const rawName = text.match(/"name":"((?:[^"\\]|\\.)*)"/)?.[1];
  let home = null;
  if (rawName !== undefined) {
    try {
      home = JSON.parse(`"${rawName}"`); // decode ł and friends
    } catch {
      home = rawName;
    }
  }
  return {
    matchId: Number(matchId),
    home,
    homeCode: text.match(/"code":"((?:[^"\\]|\\.)*)"/)?.[1] ?? null,
    period: Number(text.match(/"period":(\d+)/)?.[1] ?? NaN),
    modified: response.headers.get("last-modified"),
  };
}

function teamSummary(team) {
  if (!team) return null;
  return {
    name: team.name ?? team.nameInternational ?? null,
    shortName: team.shortName ?? null,
    code: team.code ?? null,
    score: Number.isFinite(Number(team.score)) ? Number(team.score) : null,
  };
}

/**
 * Full fetch of one id reduced to what schedule matching needs:
 * { matchId, home, away, modified, playerCount } or null when unpublished.
 */
export async function fetchLiveStatsSummary(matchId, { fetchImpl = fetch } = {}) {
  const response = await fetchWithRetry(LIVESTATS_DATA_URL(matchId), { headers: HEADERS }, fetchImpl);
  if (!response.ok) return null;
  let payload;
  try {
    payload = await response.json();
  } catch {
    return null;
  }
  const home = teamSummary(payload?.tm?.["1"]);
  const away = teamSummary(payload?.tm?.["2"]);
  if (!home || !away) return null;
  return {
    matchId: Number(matchId),
    home,
    away,
    modified: response.headers.get("last-modified"),
    pbpCount: Array.isArray(payload.pbp) ? payload.pbp.length : 0,
  };
}

/**
 * Run `probe(id)` over ids with a small worker pool. Returns the non-null
 * results sorted by id and the ids whose probe kept failing.
 */
export async function scanIds(ids, probe, { concurrency = 4, onProgress } = {}) {
  const queue = [...ids];
  const found = [];
  const failed = [];
  let done = 0;
  async function worker() {
    while (queue.length) {
      const id = queue.shift();
      try {
        const result = await probe(id);
        if (result) found.push(result);
      } catch {
        failed.push(id);
      }
      done += 1;
      if (onProgress && done % 2000 === 0) onProgress(done, ids.length);
    }
  }
  await Promise.all(Array.from({ length: Math.max(1, concurrency) }, worker));
  found.sort((a, b) => a.matchId - b.matchId);
  failed.sort((a, b) => a - b);
  return { found, failed };
}

export function idRange(from, to) {
  const ids = [];
  for (let id = from; id <= to; id += 1) ids.push(id);
  return ids;
}
