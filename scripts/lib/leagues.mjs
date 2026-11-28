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
