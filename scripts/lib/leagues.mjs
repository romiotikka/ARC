import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
export const leaguesConfigPath = process.env.ARC_LEAGUES_CONFIG ?? join(rootDir, "config", "leagues.json");

const REQUIRED = ["league_id", "league_key", "name", "game_source", "seasons"];

/** Load and validate the competition registry (config/leagues.json). */
export function loadLeagues(path = leaguesConfigPath) {
  const parsed = JSON.parse(readFileSync(path, "utf8"));
  const leagues = Array.isArray(parsed?.leagues) ? parsed.leagues : [];
  const ids = new Set();
  const keys = new Set();
  for (const league of leagues) {
    for (const field of REQUIRED) {
      if (league[field] === undefined || league[field] === null) {
        throw new Error(`${path}: league ${JSON.stringify(league.league_key ?? league.league_id)} is missing ${field}`);
      }
    }
    if (!Number.isInteger(league.league_id) || league.league_id < 1) {
      throw new Error(`${path}: league_id must be a positive integer (${league.league_key})`);
    }
    if (!/^[a-z0-9]+$/.test(league.league_key)) {
      throw new Error(`${path}: league_key must be lowercase letters/digits (${league.league_key})`);
    }
    if (ids.has(league.league_id) || keys.has(league.league_key)) {
      throw new Error(`${path}: duplicate league ${league.league_id}/${league.league_key}`);
    }
    if (league.game_source !== "fiba_livestats") {
      throw new Error(`${path}: ${league.league_key} uses unsupported game_source ${league.game_source}`);
    }
    ids.add(league.league_id);
    keys.add(league.league_key);
  }
  return leagues;
}

/** Insert or update the registry's league rows (reference data, not sources). */
export function upsertLeagues(database, leagues) {
  const statement = database.prepare(`
    INSERT INTO leagues (league_id, name, country, region) VALUES (?, ?, ?, ?)
    ON CONFLICT (league_id) DO UPDATE SET name = excluded.name, country = excluded.country, region = excluded.region
  `);
  for (const league of leagues) {
    statement.run(league.league_id, league.name, league.country ?? null, league.region ?? null);
  }
}

export const teamsConfigPath = process.env.ARC_TEAMS_CONFIG ?? join(rootDir, "config", "teams.json");

/** Case-, accent-, spacing- and punctuation-insensitive team name key. */
export function teamNameKey(value) {
  return String(value ?? "")
    .normalize("NFKD")
    .replace(/[̀-ͯ]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "");
}

let teamRegistryCache = null;

/** Load config/teams.json: Map<leagueId, [{key,name,code,matchers:[{key,seasons}]}]>. */
export function loadTeamRegistry(path = teamsConfigPath) {
  if (teamRegistryCache?.path === path) return teamRegistryCache.registry;
  const registry = new Map();
  let parsed = { leagues: {} };
  try {
    parsed = JSON.parse(readFileSync(path, "utf8"));
  } catch (error) {
    if (error.code !== "ENOENT") throw new Error(`${path}: ${error.message}`);
  }
  for (const [leagueId, clubs] of Object.entries(parsed.leagues ?? {})) {
    const keys = new Set();
    const codes = new Set();
    const list = clubs.map((club) => {
      if (!club.key || !club.name || !club.code) throw new Error(`${path}: league ${leagueId} club needs key, name and code`);
      if (keys.has(club.key) || codes.has(club.code)) throw new Error(`${path}: duplicate club key/code ${club.key}/${club.code} in league ${leagueId}`);
      keys.add(club.key);
      codes.add(club.code);
      const matchers = [club.name, ...(club.names ?? [])].map((entry) => (typeof entry === "string"
        ? { key: teamNameKey(entry), seasons: null }
        : { key: teamNameKey(entry.name), seasons: entry.seasons ? new Set(entry.seasons.map(Number)) : null }));
      // A bare canonical name must not reintroduce a season-limited matcher.
      const limited = new Set(matchers.filter((m) => m.seasons).map((m) => m.key));
      return { ...club, matchers: matchers.filter((m) => m.seasons || !limited.has(m.key)) };
    });
    registry.set(Number(leagueId), list);
  }
  teamRegistryCache = { path, registry };
  return registry;
}

/** The registered club for a LiveStats team name in a league season, or null. */
export function findRegisteredClub(leagueId, seasonId, teamName) {
  const clubs = loadTeamRegistry().get(Number(leagueId)) ?? [];
  const key = teamNameKey(teamName);
  const hits = clubs.filter((club) => club.matchers.some(
    (matcher) => matcher.key === key && (!matcher.seasons || matcher.seasons.has(Number(seasonId))),
  ));
  if (hits.length > 1) throw new Error(`config/teams.json: '${teamName}' matches ${hits.map((c) => c.key).join(", ")} in season ${seasonId}`);
  return hits[0] ?? null;
}
