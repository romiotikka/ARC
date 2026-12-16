#!/usr/bin/env node
// PLK (PGE Polska Liga Koszykówki, Poland) schedule collector.
//
// Writes games + source_livestats_games for the FIBA LiveStats importer.
// plk.pl lists every game with teams, tip-off and final score, but never the
// LiveStats id. PLK creates a game's LiveStats id 0-3 days before tip-off and
// the feed is published (no longer 403) once the game is played, so ids are
// found by scanning: one Range request per id (home team + Last-Modified),
// then a full fetch of plausible candidates, accepted only with the same
// teams, the exact final score and an end time within 36h of tip-off.
//
// The scan starts a little before the oldest unmapped played game (from the
// ids of already mapped games) and ends at the LiveStats id frontier, so a
// daily run scans about two weeks of ids (~15-20k tiny requests).
//
// Usage:
//   node scripts/import/collect_plk_seasons.mjs
//   node scripts/import/collect_plk_seasons.mjs --scan-from 2912000 --scan-to 2970000
//   node scripts/import/collect_plk_seasons.mjs --dry-run

import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";
import { existingMappings, mappedMatchIds, upsertSeason, writeLiveStatsMapping } from "../core/livestats_collect.mjs";
import { fetchLiveStatsHead, fetchLiveStatsSummary, idRange, scanIds } from "../core/livestats_ids.mjs";
import { mappingIssues, matchGamesToSummaries, sameTeam } from "../core/livestats_matching.mjs";
import { fetchScheduleHtml, parseSchedule } from "../leagues/plk/schedule.mjs";
import { loadLeagues, upsertLeagues } from "../lib/leagues.mjs";

const __dirname = dirname(fileURLToPath(import.meta.url));
const rootDir = join(__dirname, "..", "..");
const databasePath = process.env.ARC_DATABASE_PATH ?? join(rootDir, "data", "arc2.db");

const LEAGUE_KEY = "plk";

// plkSeasonId is plk.pl's season number. firstMatchId is a LiveStats id just
// below the season's first game (Super Cup, 2026-09-26: 2913336); the scan
// never starts lower unless --scan-from says so.
const SEASONS = [
  { seasonId: 20262027, label: "2026-27", startYear: 2026, endYear: 2027, plkSeasonId: 29, firstMatchId: 2912000 },
];

const COMPETITIONS = new Map([
  ["PGE Polska Liga Koszykówki", "Regular Season"],
  ["Superpuchar Polski Mężczyzn", "Supercup"],
]);

// A played game not found by a scan that covered it, once it is this many
// days old, is marked games.status = source_unavailable (its feed was never
// published) so it stops holding the scan window open. --all-unmapped retries.
const GIVE_UP_DAYS = 21;
// Start the scan at the id of a game played this many days before the oldest
// unmapped one (PLK ids are created 0-3 days before tip-off).
const LEAD_DAYS = 7;
const FRONTIER_STEP = 1000;
const FRONTIER_SAMPLES = 40;

function parseArgs(argv) {
  const args = { dryRun: false, scanFrom: null, scanTo: null, allUnmapped: false };
  for (let index = 2; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === "--dry-run") args.dryRun = true;
    else if (arg === "--all-unmapped") args.allUnmapped = true;
    else if (arg === "--scan-from") args.scanFrom = Number(argv[++index]);
    else if (arg === "--scan-to") args.scanTo = Number(argv[++index]);
    else throw new Error(`Unknown argument ${arg}`);
  }
  return args;
}

function daysBefore(date, days) {
  return new Date(Date.parse(`${date}T00:00:00Z`) - days * 86_400_000).toISOString().slice(0, 10);
}

/**
 * First id block above `from` with no published game in a sample of it.
 * Ids above the frontier do not exist yet and return 403 like unplayed games,
 * but below the frontier about a third of every block is published.
 */
async function findFrontier(from) {
  let base = from;
  for (;;) {
    const sample = idRange(0, FRONTIER_SAMPLES - 1).map((i) => base + Math.floor((i * FRONTIER_STEP) / FRONTIER_SAMPLES));
    const { found } = await scanIds(sample, (id) => fetchLiveStatsHead(id), { concurrency: 8 });
    if (found.length === 0) return base + FRONTIER_STEP;
    base += FRONTIER_STEP;
  }
}

function scanStart(season, existing, oldestUnmappedDate) {
  const limit = daysBefore(oldestUnmappedDate, LEAD_DAYS);
  let start = season.firstMatchId;
  for (const { matchId, gameDate } of existing.values()) {
    if (gameDate && gameDate <= limit && matchId > start) start = matchId;
  }
  return start;
}

function markUnavailable(database, { leagueKey, leagueId, seasonId }, game) {
  const gameId = `${leagueKey}_${game.providerGameId}`;
  database.prepare(`
    INSERT INTO games (game_id, league_id, season_id, game_date, status, competition_type) VALUES (?, ?, ?, ?, 'source_unavailable', ?)
    ON CONFLICT (game_id) DO UPDATE SET status = 'source_unavailable'
    WHERE games.status NOT IN ('boxscore_imported', 'boxscore_imported_events_only')
  `).run(gameId, leagueId, seasonId, game.gameDate, COMPETITIONS.get(game.leagueName));
}

async function collectSeason(database, league, season, args) {
  const games = parseSchedule(await fetchScheduleHtml(), season.plkSeasonId)
    .filter((game) => COMPETITIONS.has(game.leagueName));
  const existing = existingMappings(database, league.league_id, season.seasonId);
  const scope = { leagueKey: LEAGUE_KEY, leagueId: league.league_id, seasonId: season.seasonId };
  const today = new Date().toISOString().slice(0, 10);
  const stats = { season: season.label, scheduleGames: games.length, finished: 0, alreadyMapped: 0, mappedFromScan: 0,
    scheduled: 0, missing: 0, unavailable: 0, review: 0 };
  const label = (game) => `${LEAGUE_KEY}_${game.providerGameId} (${game.gameDate} ${game.home.name} - ${game.away.name} ${game.home.score ?? ""}-${game.away.score ?? ""})`;
  const write = (game, matchId) => {
    if (args.dryRun) return true;
    const result = writeLiveStatsMapping(database, scope, game, matchId, "scheduled_or_import_pending", COMPETITIONS.get(game.leagueName));
    if (result.issue) {
      stats.review += 1;
      console.warn(`review ${label(game)}: ${result.issue}`);
    }
    return result.ok;
  };

  const unavailable = new Set(database.prepare(
    "SELECT game_id FROM games WHERE league_id = ? AND season_id = ? AND status = 'source_unavailable'",
  ).all(league.league_id, season.seasonId).map((row) => row.game_id));
  const toScan = [];
  for (const game of games) {
    if (game.status !== "finished") {
      stats.scheduled += 1;
      continue;
    }
    stats.finished += 1;
    const known = existing.get(game.providerGameId);
    if (known) {
      write(game, known.matchId);
      stats.alreadyMapped += 1;
    } else if (unavailable.has(`${LEAGUE_KEY}_${game.providerGameId}`) && !args.allUnmapped) {
      stats.unavailable += 1;
    } else {
      toScan.push(game);
    }
  }
  if (!toScan.length) return stats;

  const oldest = toScan.reduce((min, game) => (game.gameDate < min ? game.gameDate : min), toScan[0].gameDate);
  const from = args.scanFrom ?? scanStart(season, existing, oldest);
  const to = args.scanTo ?? await findFrontier(Math.max(from, ...[...existing.values()].map((e) => e.matchId)));
  const taken = mappedMatchIds(database);
  const ids = idRange(from, to).filter((id) => !taken.has(id));
  console.log(`${season.label}: scanning LiveStats ids ${from}-${to} (${ids.length}) for ${toScan.length} unmapped played game(s) since ${oldest}`);
  const started = Date.now();
  const heads = await scanIds(ids, (id) => fetchLiveStatsHead(id), {
    concurrency: 8,
    onProgress: (done, total) => process.stdout.write(`  ${done}/${total} ids\r`),
  });

  // Full fetch only for published ids whose home team and end time fit some unmapped game.
  const candidates = heads.found.filter((head) => toScan.some((game) => {
    if (!sameTeam(game.home, { name: head.home })) return false;
    const hours = (Date.parse(head.modified) - Date.parse(`${game.gameTime.replace(" ", "T")}Z`)) / 3_600_000;
    return hours > -3 && hours < 36;
  }));
  const summaries = await scanIds(candidates.map((head) => head.matchId), (id) => fetchLiveStatsSummary(id), { concurrency: 4 });
  const failed = [...heads.failed, ...summaries.failed];
  console.log(`${season.label}: ${heads.found.length} published, ${candidates.length} candidate(s), ${Math.round((Date.now() - started) / 1000)}s`);
  if (failed.length) console.warn(`${season.label}: ${failed.length} id(s) could not be fetched (rerun to retry): ${failed.slice(0, 10).join(",")}`);

  const { matched, ambiguous, missing } = matchGamesToSummaries(toScan, summaries.found);
  for (const { game, summary } of matched) {
    if (write(game, summary.matchId)) stats.mappedFromScan += 1;
  }
  for (const { game, candidates: ids2 } of ambiguous) {
    stats.review += 1;
    console.warn(`review ${label(game)}: ambiguous_livestats_ids_${ids2.join("|")}`);
  }
  for (const game of missing) {
    // Same teams and time but another score: an incomplete or uncorrected feed.
    // Never mapped automatically; named so a person can decide.
    const nearMiss = summaries.found.filter((s) => mappingIssues(game, s).join() === "score_mismatch")
      .map((s) => `${s.matchId} has ${s.home.score}-${s.away.score}`).join(", ");
    if (nearMiss) console.warn(`review ${label(game)}: LiveStats score differs from official result: ${nearMiss}`);
    if (game.gameDate < daysBefore(today, GIVE_UP_DAYS)) {
      stats.unavailable += 1;
      console.warn(`unavailable ${label(game)}: no published LiveStats game in ${from}-${to} after ${GIVE_UP_DAYS} days; marked source_unavailable`);
      if (!args.dryRun) markUnavailable(database, scope, game);
    } else {
      stats.missing += 1;
      console.warn(`missing ${label(game)}: no published LiveStats game in ${from}-${to} yet`);
    }
  }
  return stats;
}

const args = parseArgs(process.argv);
const league = loadLeagues().find((l) => l.league_key === LEAGUE_KEY);
if (!league) throw new Error(`config/leagues.json has no league_key "${LEAGUE_KEY}"`);

const database = new DatabaseSync(databasePath);
database.exec("PRAGMA foreign_keys = ON;");
try {
  if (!args.dryRun) upsertLeagues(database, [league]);
  for (const season of SEASONS.filter((s) => league.seasons.includes(s.seasonId))) {
    if (!args.dryRun) upsertSeason(database, season);
    database.exec("BEGIN;");
    try {
      const stats = await collectSeason(database, league, season, args);
      database.exec(args.dryRun ? "ROLLBACK;" : "COMMIT;");
      console.log(Object.entries(stats).map(([k, v]) => `${k}=${v}`).join(", "));
    } catch (error) {
      database.exec("ROLLBACK;");
      throw error;
    }
  }
  if (args.dryRun) console.log("dry run: nothing written");
} finally {
  database.close();
}
