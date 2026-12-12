// plk.pl (PGE Polska Liga Koszykówki) schedule.
//
// https://plk.pl/terminarz is a Next.js page whose React Server Components
// payload embeds every game of the current season as JSON objects
// ({"id":"223461","seasonId":"29","league":{...},"homeTeamName":...}),
// inside escaped strings. plk.pl does not publish LiveStats ids.

const SCHEDULE_URL = "https://plk.pl/terminarz";
const HEADERS = { "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ARC basketball data collector" };

export async function fetchScheduleHtml({ fetchImpl = fetch } = {}) {
  let lastError;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      const response = await fetchImpl(SCHEDULE_URL, { headers: HEADERS });
      if (response.ok) return response.text();
      lastError = new Error(`plk.pl ${response.status} ${response.statusText}`);
    } catch (error) {
      lastError = error;
    }
    await new Promise((resolve) => setTimeout(resolve, 1000 * (attempt + 1)));
  }
  throw lastError;
}

/** The balanced JSON object that starts at text[start] ('{'), or null. */
function objectAt(text, start) {
  let depth = 0;
  let inString = false;
  for (let index = start; index < text.length; index += 1) {
    const char = text[index];
    if (inString) {
      if (char === "\\") index += 1;
      else if (char === "\"") inString = false;
    } else if (char === "\"") {
      inString = true;
    } else if (char === "{") {
      depth += 1;
    } else if (char === "}") {
      depth -= 1;
      if (depth === 0) return text.slice(start, index + 1);
    }
  }
  return null;
}

/**
 * Every distinct game object of one plk.pl season in the page.
 * Returns normalised games; the same game appears several times in the page.
 */
export function parseSchedule(html, plkSeasonId) {
  // The payload sits in JS string literals: unescape one level of quotes.
  const text = html.replace(/\\\\/g, "\u0000").replace(/\\"/g, "\"").replace(/\u0000/g, "\\");
  const marker = new RegExp(`\\{"id":"\\d+","seasonId":"${plkSeasonId}",`, "g");
  const games = new Map();
  for (const match of text.matchAll(marker)) {
    if (games.has(match[0])) continue;
    const json = objectAt(text, match.index);
    if (!json) continue;
    let raw;
    try {
      raw = JSON.parse(json);
    } catch {
      continue;
    }
    if (!raw.homeTeamName || !raw.guestTeamName) continue;
    const game = normalizePlkGame(raw);
    if (!games.has(game.providerGameId)) games.set(game.providerGameId, game);
  }
  return [...games.values()].sort((a, b) => (a.gameTime ?? "").localeCompare(b.gameTime ?? "") || a.providerGameId.localeCompare(b.providerGameId));
}

export function normalizePlkGame(raw) {
  const score = (value) => (Number.isFinite(Number(value)) && value !== null ? Number(value) : null);
  return {
    providerGameId: String(raw.id),
    leagueName: raw.league?.name ?? null,
    roundName: raw.round?.name ?? null,
    gameTime: raw.dateLocal ? `${raw.dateLocal}:00` : null, // local (Europe/Warsaw) "YYYY-MM-DD HH:MM:SS"
    gameDate: raw.dateLocal?.slice(0, 10) ?? null,
    utcTime: raw.date ?? null,
    status: raw.isFinished ? "finished" : "scheduled",
    slug: raw.slug ?? null,
    home: { teamId: raw.homeTeam?.id ?? null, name: raw.homeTeamName, code: null, score: score(raw.resultHome) },
    away: { teamId: raw.guestTeam?.id ?? null, name: raw.guestTeamName, code: null, score: score(raw.resultGuest) },
  };
}
