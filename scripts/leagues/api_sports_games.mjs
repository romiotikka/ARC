// API-Sports basketball game lists: a schedule source for any league and
// season it covers (date, teams, final score). Used for past seasons whose
// official site no longer lists games. Responses are cached in
// .cache/api_sports/ (one request per league season; the daily quota is 7500).

import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const cacheDir = join(rootDir, ".cache", "api_sports");

function apiKey() {
  if (process.env.API_SPORTS_KEY) return process.env.API_SPORTS_KEY;
  const envPath = join(rootDir, ".env");
  if (existsSync(envPath)) {
    const line = readFileSync(envPath, "utf8").split(/\r?\n/).find((l) => /^\s*API_SPORTS_KEY\s*=/.test(l));
    if (line) return line.split("=").slice(1).join("=").trim().replace(/^["']|["']$/g, "");
  }
  throw new Error("API_SPORTS_KEY missing (environment or .env)");
}

export function fetchApiSportsGames(league, season, options) {
  return apiSportsList("games", league, season, options);
}

export function fetchApiSportsTeams(league, season, options) {
  return apiSportsList("teams", league, season, options);
}

async function apiSportsList(endpoint, league, season, { refresh = false } = {}) {
  const cachePath = join(cacheDir, `${endpoint}_${league}_${season}.json`);
  if (!refresh && existsSync(cachePath)) return JSON.parse(readFileSync(cachePath, "utf8"));
  const response = await fetch(`https://v1.basketball.api-sports.io/${endpoint}?league=${league}&season=${season}`, {
    headers: { "x-apisports-key": apiKey() },
  });
  if (!response.ok) throw new Error(`API-Sports ${response.status} ${response.statusText}`);
  const payload = await response.json();
  const errors = payload.errors && Object.keys(payload.errors).length ? payload.errors : null;
  if (errors) throw new Error(`API-Sports error: ${JSON.stringify(errors)}`);
  mkdirSync(cacheDir, { recursive: true });
  writeFileSync(cachePath, JSON.stringify(payload.response));
  return payload.response;
}

const FINISHED = new Set(["FT", "AOT"]);

function localDate(iso, timeZone) {
  return new Intl.DateTimeFormat("en-CA", { timeZone, year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date(iso));
}

/** API-Sports game -> collector schedule game (gameTime in UTC). */
export function normalizeApiSportsGame(game, timeZone) {
  const utc = new Date(game.date).toISOString();
  return {
    providerGameId: `as${game.id}`,
    gameTime: `${utc.slice(0, 10)} ${utc.slice(11, 19)}`,
    gameDate: localDate(game.date, timeZone),
    status: FINISHED.has(game.status?.short) ? "finished" : (game.status?.short ?? "unknown"),
    stage: game.stage ?? game.week ?? null,
    home: { name: game.teams?.home?.name ?? null, code: null, score: game.scores?.home?.total ?? null },
    away: { name: game.teams?.away?.name ?? null, code: null, score: game.scores?.away?.total ?? null },
  };
}
