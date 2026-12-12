#!/usr/bin/env node
// BNXT League (Belgium/Netherlands) schedule collector.
//
// Writes games + source_livestats_games for the FIBA LiveStats importer.
// Sources:
//   * bnxt.sportpress.info (bnxtleague.com backend): every game of the season
//     with teams, codes, scores and tip-off time, but no LiveStats id;
//   * its home page game slider: the LiveStats id (genius_id) of the latest
//     and next ~30 games;
//   * a scan of the LiveStats id block around the known ids for older games.
//     A season's games are created together, so their ids sit in one block.
// Every id from the slider or the scan is checked against the schedule
// (same teams, same final score, ended within 36h of tip-off) before it is
// written; anything ambiguous is reported, never guessed.
//
// Usage:
//   node scripts/import/collect_bnxt_seasons.mjs
//   node scripts/import/collect_bnxt_seasons.mjs --scan-from 2873400 --scan-to 2873900
//   node scripts/import/collect_bnxt_seasons.mjs --dry-run

import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";
import { existingMappings, mappedMatchIds, upsertSeason, writeLiveStatsMapping } from "../core/livestats_collect.mjs";
import { fetchLiveStatsHead, fetchLiveStatsSummary, idRange, scanIds } from "../core/livestats_ids.mjs";
import { fetchGameSlider, fetchPhaseSchedule, fetchPhases, normalizeBnxtGame } from "../leagues/bnxt/api.mjs";
import { mappingIssues, matchGamesToSummaries } from "../core/livestats_matching.mjs";
import { loadLeagues, upsertLeagues } from "../lib/leagues.mjs";

const __dirname = dirname(fileURLToPath(import.meta.url));
const rootDir = join(__dirname, "..", "..");
const databasePath = process.env.ARC_DATABASE_PATH ?? join(rootDir, "data", "arc2.db");

const LEAGUE_KEY = "bnxt";

// seasonYear is BNXT's season number (the end year); competitionId is the
// Sportpress competition, which the game slider is keyed by.
const SEASONS = [
  { seasonId: 20262027, label: "2026-27", startYear: 2026, endYear: 2027, seasonYear: 2027, competitionId: 25 },
];

// How far around the known ids of a season the scan looks.
const SCAN_MARGIN_BEFORE = 300;
const SCAN_MARGIN_AFTER = 300;

function parseArgs(argv) {
  const args = { dryRun: false, scanFrom: null, scanTo: null, noScan: false };
  for (let index = 2; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === "--dry-run") args.dryRun = true;
    else if (arg === "--no-scan") args.noScan = true;
    else if (arg === "--scan-from") args.scanFrom = Number(argv[++index]);
    else if (arg === "--scan-to") args.scanTo = Number(argv[++index]);
    else throw new Error(`Unknown argument ${arg}`);
  }
  return args;
}

function competitionType(phaseName) {
  if (/regular/i.test(phaseName ?? "")) return "Regular Season";
  if (/play.?off|final/i.test(phaseName ?? "")) return "Playoffs";
  return phaseName ?? null;
}

async function collectSeason(database, league, season, args) {
  const phases = await fetchPhases(season.seasonYear);
  const games = [];
  for (const phase of phases) {
    for (const raw of await fetchPhaseSchedule(season.seasonYear, phase.id)) {
      games.push({ ...normalizeBnxtGame(raw), phaseName: phase.name });
    }
  }
  const slider = new Map((await fetchGameSlider(season.competitionId))
    .filter((g) => g.genius_id)
    .map((g) => [String(g.id), Number(g.genius_id)]));
  const existing = existingMappings(database, league.league_id, season.seasonId);

  const stats = { season: season.label, scheduleGames: games.length, finished: 0, alreadyMapped: 0, mappedFromSlider: 0,
    mappedFromScan: 0, scheduledWithId: 0, scheduledWithoutId: 0, missing: 0, review: 0 };
  const toScan = [];
  const review = (game, issue) => {
    stats.review += 1;
    console.warn(`review ${LEAGUE_KEY}_${game.providerGameId} (${game.gameDate} ${game.home?.code}-${game.away?.code}): ${issue}`);
  };
  const write = (game, matchId, status) => {
    if (args.dryRun) return true;
    const scope = { leagueKey: LEAGUE_KEY, leagueId: league.league_id, seasonId: season.seasonId };
    const result = writeLiveStatsMapping(database, scope, game, matchId, status, competitionType(game.phaseName));
    if (result.issue) review(game, result.issue);
    return result.ok;
  };

  for (const game of games) {
    const finished = game.status === "finished";
    if (finished) stats.finished += 1;
    const knownId = existing.get(game.providerGameId)?.matchId;
    const sliderId = slider.get(game.providerGameId) ?? game.geniusId;

    if (knownId) {
      if (sliderId && sliderId !== knownId) review(game, `slider_id_${sliderId}_differs_from_mapped_${knownId}`);
      write(game, knownId, finished ? "scheduled_or_import_pending" : "scheduled");
      stats.alreadyMapped += 1;
      continue;
    }
    if (!finished) {
      if (sliderId) {
        if (write(game, sliderId, "scheduled")) stats.scheduledWithId += 1;
      } else {
        stats.scheduledWithoutId += 1;
      }
      continue;
    }
    if (sliderId) {
      const summary = await fetchLiveStatsSummary(sliderId);
      const issues = summary ? mappingIssues(game, summary) : ["livestats_unpublished"];
      if (issues.length === 0) {
        if (write(game, sliderId, "scheduled_or_import_pending")) stats.mappedFromSlider += 1;
        continue;
      }
      review(game, `slider_id_${sliderId}: ${issues.join(",")}`);
    }
    toScan.push(game);
  }

  if (toScan.length && !args.noScan) {
    const knownIds = [...[...existing.values()].map((e) => e.matchId), ...slider.values(), ...games.map((g) => g.geniusId).filter(Boolean)];
    if (!knownIds.length && (args.scanFrom === null || args.scanTo === null)) {
      console.warn(`${season.label}: no known LiveStats ids to scan around; pass --scan-from/--scan-to`);
    } else {
      const from = args.scanFrom ?? Math.min(...knownIds) - SCAN_MARGIN_BEFORE;
      const to = args.scanTo ?? Math.max(...knownIds) + SCAN_MARGIN_AFTER;
      const taken = mappedMatchIds(database);
      const ids = idRange(from, to).filter((id) => !taken.has(id));
      console.log(`${season.label}: scanning LiveStats ids ${from}-${to} for ${toScan.length} unmapped finished game(s)`);
      const heads = await scanIds(ids, (id) => fetchLiveStatsHead(id), { concurrency: 4 });
      const summaries = await scanIds(heads.found.map((h) => h.matchId), (id) => fetchLiveStatsSummary(id), { concurrency: 4 });
      const failed = [...heads.failed, ...summaries.failed];
      if (failed.length) console.warn(`${season.label}: ${failed.length} id(s) could not be fetched (rerun to retry): ${failed.slice(0, 10).join(",")}`);
      const { matched, ambiguous, missing } = matchGamesToSummaries(toScan, summaries.found);
      for (const { game, summary } of matched) {
        if (write(game, summary.matchId, "scheduled_or_import_pending")) stats.mappedFromScan += 1;
      }
      for (const { game, candidates } of ambiguous) review(game, `ambiguous_livestats_ids_${candidates.join("|")}`);
      for (const game of missing) {
        stats.missing += 1;
        console.warn(`missing ${LEAGUE_KEY}_${game.providerGameId} (${game.gameDate} ${game.home?.code}-${game.away?.code} ${game.home?.score}-${game.away?.score}): no published LiveStats game in ${from}-${to}`);
      }
    }
  } else {
    stats.missing += toScan.length;
  }
  return stats;
}

const args = parseArgs(process.argv);
const leagues = loadLeagues();
const league = leagues.find((l) => l.league_key === LEAGUE_KEY);
if (!league) throw new Error(`config/leagues.json has no league_key "${LEAGUE_KEY}"`);

const database = new DatabaseSync(databasePath);
database.exec("PRAGMA foreign_keys = ON;");
try {
  if (!args.dryRun) upsertLeagues(database, [league]);
  for (const season of SEASONS.filter((s) => league.seasons.includes(s.seasonId))) {
    if (!args.dryRun) upsertSeason(database, season);
    // Network work happens inside the transaction; the season is small.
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
