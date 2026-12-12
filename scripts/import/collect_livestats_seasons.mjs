#!/usr/bin/env node
// Universal past-season collector for any league in config/leagues.json:
// schedule from API-Sports, LiveStats ids from the LiveStats id index
// (build it first: node scripts/import/update_livestats_index.mjs).
//
// A pair is accepted only with the exact final score, an end time within 36h
// of tip-off, and both team names sharing a distinctive word; ambiguous and
// missing games are reported, never guessed. ARC game ids are
// <league_key>_as<API-Sports game id>.
//
// Usage:
//   node scripts/import/collect_livestats_seasons.mjs --league plk
//   node scripts/import/collect_livestats_seasons.mjs --league bnxt --season 20232024 --dry-run
// Seasons default to the league's seasons minus "collector_seasons" (those the
// league's own collector handles).

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";
import { mappedMatchIds, upsertSeason, writeLiveStatsMapping } from "../core/livestats_collect.mjs";
import { fetchLiveStatsSummary, scanIds } from "../core/livestats_ids.mjs";
import { indexRowsBetween, openLiveStatsIndex } from "../core/livestats_index.mjs";
import { looseSameTeam, mappingIssues, matchGamesToSummaries } from "../core/livestats_matching.mjs";
import { fetchApiSportsGames, normalizeApiSportsGame } from "../leagues/api_sports_games.mjs";
import { loadLeagues, upsertLeagues } from "../lib/leagues.mjs";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const databasePath = process.env.ARC_DATABASE_PATH ?? join(rootDir, "data", "arc2.db");
const mappingsPath = join(rootDir, "scripts", "identity", "providers", "api_sports_mappings.json");

const args = { league: null, seasons: [], dryRun: false, refresh: false };
for (let index = 2; index < process.argv.length; index += 1) {
  const arg = process.argv[index];
  if (arg === "--league") args.league = process.argv[++index];
  else if (arg === "--season") args.seasons.push(Number(process.argv[++index]));
  else if (arg === "--dry-run") args.dryRun = true;
  else if (arg === "--refresh") args.refresh = true;
  else throw new Error(`Unknown argument ${arg}`);
}
if (!args.league) throw new Error("--league <league_key> is required");

const league = loadLeagues().find((l) => l.league_key === args.league);
if (!league) throw new Error(`No league ${args.league} in config/leagues.json`);
const apiConfig = JSON.parse(readFileSync(mappingsPath, "utf8")).by_league?.[String(league.league_id)];
if (!apiConfig?.league) throw new Error(`No API-Sports league for ARC league ${league.league_id} (api_sports_mappings.json by_league)`);
const seasons = args.seasons.length ? args.seasons : league.seasons.filter((s) => !(league.collector_seasons ?? []).includes(s));

const hoursIso = (gameTime, hours) => new Date(Date.parse(`${gameTime.replace(" ", "T")}Z`) + hours * 3_600_000).toISOString();

async function collectSeason(database, index, seasonId) {
  const apiSeason = apiConfig.seasons?.[String(seasonId)];
  if (!apiSeason) {
    console.warn(`${seasonId}: no API-Sports season mapping; skipped`);
    return null;
  }
  const startYear = Math.floor(seasonId / 10000);
  const season = { seasonId, label: `${startYear}-${String(startYear + 1).slice(2)}`, startYear, endYear: startYear + 1 };
  const all = (await fetchApiSportsGames(apiConfig.league, apiSeason, { refresh: args.refresh }))
    .map((g) => normalizeApiSportsGame(g, league.timezone ?? "UTC"));
  const finished = all.filter((g) => g.status === "finished" && g.home.score !== null);
  const stats = { season: season.label, apiGames: all.length, finished: finished.length, alreadyMapped: 0, mapped: 0, ambiguous: 0, missing: 0, noIndex: 0 };

  const mapped = new Set(database.prepare("SELECT provider_game_id FROM source_livestats_games WHERE league_id = ? AND season_id = ?")
    .all(league.league_id, seasonId).map((r) => String(r.provider_game_id)));
  const taken = mappedMatchIds(database);
  const pending = [];
  for (const game of finished) {
    if (mapped.has(game.providerGameId)) stats.alreadyMapped += 1;
    else pending.push(game);
  }

  // API-Sports club name -> LiveStats names/codes, learned from matched games.
  const aliases = new Map();
  const learn = (apiName, live) => {
    const set = aliases.get(apiName) ?? new Set();
    for (const value of [live.name, live.shortName, live.code]) if (value) set.add(String(value));
    aliases.set(apiName, set);
  };
  const teamMatch = (scheduleTeam, liveTeam) => looseSameTeam(scheduleTeam, liveTeam)
    || [liveTeam?.name, liveTeam?.shortName, liveTeam?.code].some((v) => v && aliases.get(scheduleTeam?.name)?.has(String(v)));
  const options = { teamMatch, allowOneTeamMismatch: true };
  const summaries = new Map();
  const result = { matched: [], ambiguous: [], missing: [] };
  let toMatch = pending;
  stats.noIndex = 0;
  for (const pass of [1, 2]) {
    const candidateIds = new Set();
    const inIndex = [];
    for (const game of toMatch) {
      const rows = indexRowsBetween(index, hoursIso(game.gameTime, -3), hoursIso(game.gameTime, 36));
      if (!rows.length) {
        if (pass === 1) stats.noIndex += 1;
        continue;
      }
      inIndex.push(game);
      for (const row of rows) {
        if (!taken.has(row.match_id) && !summaries.has(row.match_id)
          && teamMatch(game.home, { name: row.home_name, shortName: row.home_code, code: row.home_code })) candidateIds.add(row.match_id);
      }
    }
    const fetched = await scanIds([...candidateIds], (id) => fetchLiveStatsSummary(id), { concurrency: 6 });
    if (fetched.failed.length) console.warn(`${season.label}: ${fetched.failed.length} feed(s) could not be fetched; rerun to retry`);
    for (const summary of fetched.found) summaries.set(summary.matchId, summary);
    const usable = [...summaries.values()].filter((s) => !result.matched.some((m) => m.summary.matchId === s.matchId));
    const passResult = matchGamesToSummaries(inIndex, usable, options);
    result.matched.push(...passResult.matched);
    for (const { game, summary } of passResult.matched) {
      learn(game.home.name, summary.home);
      learn(game.away.name, summary.away);
    }
    if (pass === 2) {
      result.ambiguous = passResult.ambiguous;
      result.missing = passResult.missing;
    }
    toMatch = [...passResult.missing, ...passResult.ambiguous.map((a) => a.game)];
  }
  if (stats.noIndex) console.warn(`${season.label}: ${stats.noIndex} played game(s) fall outside the LiveStats index; run update_livestats_index.mjs`);
  const found = [...summaries.values()];
  if (!args.dryRun) upsertSeason(database, season);
  const scope = { leagueKey: league.league_key, leagueId: league.league_id, seasonId };
  for (const { game, summary } of result.matched) {
    if (args.dryRun) {
      stats.mapped += 1;
      continue;
    }
    const written = writeLiveStatsMapping(database, scope, game, summary.matchId, "scheduled_or_import_pending", null);
    if (written.issue) console.warn(`review ${league.league_key}_${game.providerGameId}: ${written.issue}`);
    if (written.ok) stats.mapped += 1;
  }
  for (const { game, candidates } of result.ambiguous) {
    stats.ambiguous += 1;
    console.warn(`review ${league.league_key}_${game.providerGameId} (${game.gameDate} ${game.home.name}-${game.away.name}): ambiguous ${candidates.join("|")}`);
  }
  for (const game of result.missing) {
    stats.missing += 1;
    const near = found.filter((s) => mappingIssues(game, s, { teamMatch }).join() === "score_mismatch")
      .map((s) => `${s.matchId} has ${s.home.score}-${s.away.score}`);
    console.warn(`missing ${league.league_key}_${game.providerGameId} (${game.gameDate} ${game.home.name}-${game.away.name} ${game.home.score}-${game.away.score})${near.length ? `: score differs in ${near.join(", ")}` : ""}`);
  }
  return stats;
}

const database = new DatabaseSync(databasePath);
database.exec("PRAGMA foreign_keys = ON;");
const index = openLiveStatsIndex();
try {
  if (!args.dryRun) upsertLeagues(database, [league]);
  for (const seasonId of seasons) {
    database.exec("BEGIN;");
    try {
      const stats = await collectSeason(database, index, seasonId);
      database.exec(args.dryRun ? "ROLLBACK;" : "COMMIT;");
      if (stats) console.log(Object.entries(stats).map(([k, v]) => `${k}=${v}`).join(", "));
    } catch (error) {
      database.exec("ROLLBACK;");
      throw error;
    }
  }
  if (args.dryRun) console.log("dry run: nothing written");
} finally {
  index.close();
  database.close();
}
