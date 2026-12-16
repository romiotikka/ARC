#!/usr/bin/env node
/**
 * Fill games.game_date from the FIBA LiveStats source itself.
 *
 * data.json carries no date, but Genius serves it with an HTTP Last-Modified
 * header that is the moment the statistician finalised the game, i.e. shortly
 * after the final buzzer. Converted to the league's local time zone that is the
 * game day. Verified against the independently collected 2021-22 EstLatBL
 * dates (see --verify).
 *
 * A date is written only if it
 *   - falls inside the season (Aug 1 of the start year .. Jul 31 of the end year),
 *   - was finalised at a plausible local hour (MIN_HOUR..23), so a later
 *     correction made the next morning or days later is not taken as game day,
 *   - does not give either team two games on the same day.
 * Everything else is listed in data/game_dates_report.json. Existing dates are
 * never overwritten (scripts/core/game_dates.mjs).
 *
 * Works for any league whose games come from fiba_livestats; the time zone is
 * config/leagues.json "timezone" (default Europe/Tallinn).
 *
 *   node scripts/import/collect_livestats_game_dates.mjs            fill missing dates
 *   node scripts/import/collect_livestats_game_dates.mjs --verify   compare with existing dates, write nothing
 *   options: --database <path> --league <league_key> --limit <n> --delay <ms>
 */
import { writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";
import { persistValidatedGameDate } from "../core/game_dates.mjs";
import { loadLeagues } from "../lib/leagues.mjs";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const MIN_HOUR = 11;
const DEFAULT_TIMEZONE = "Europe/Tallinn";

function parseArgs(argv) {
  const args = { database: process.env.ARC_DATABASE_PATH ?? join(rootDir, "data", "arc2.db"), verify: false, league: null, limit: null, delay: 50 };
  for (let index = 2; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === "--verify") args.verify = true;
    else if (arg === "--database") args.database = argv[++index];
    else if (arg === "--league") args.league = argv[++index];
    else if (arg === "--limit") args.limit = Number(argv[++index]);
    else if (arg === "--delay") args.delay = Number(argv[++index]);
    else throw new Error(`Unknown argument ${arg}`);
  }
  return args;
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export function localDateAndHour(instant, timeZone) {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("en-CA", {
      timeZone, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", hourCycle: "h23",
    }).formatToParts(instant).map((part) => [part.type, part.value]),
  );
  return { date: `${parts.year}-${parts.month}-${parts.day}`, hour: Number(parts.hour) };
}

export function seasonWindow(seasonId) {
  const text = String(seasonId);
  if (!/^\d{8}$/.test(text)) return null;
  return { from: `${text.slice(0, 4)}-08-01`, to: `${text.slice(4)}-07-31` };
}

/** Classify one Last-Modified value; returns {date, hour, issue|null}. */
export function classifyLastModified(lastModified, seasonId, timeZone) {
  const instant = new Date(lastModified ?? "");
  if (!lastModified || Number.isNaN(instant.getTime())) return { date: null, hour: null, issue: "no_last_modified" };
  const { date, hour } = localDateAndHour(instant, timeZone);
  const window = seasonWindow(seasonId);
  if (window && (date < window.from || date > window.to)) return { date, hour, issue: "outside_season" };
  if (hour < MIN_HOUR) return { date, hour, issue: "implausible_hour" };
  return { date, hour, issue: null };
}

/** Games whose team already plays another game that day. */
export function doubleBookedGames(candidates, existingRows) {
  const byTeamDay = new Map();
  const add = (gameId, teamId, date) => {
    if (teamId === null || teamId === undefined || !date) return;
    const key = `${teamId}|${date}`;
    if (!byTeamDay.has(key)) byTeamDay.set(key, new Set());
    byTeamDay.get(key).add(gameId);
  };
  for (const row of existingRows) {
    add(row.game_id, row.home_team_id, row.game_date);
    add(row.game_id, row.away_team_id, row.game_date);
  }
  for (const row of candidates) {
    add(row.game_id, row.home_team_id, row.date);
    add(row.game_id, row.away_team_id, row.date);
  }
  const flagged = new Set();
  for (const games of byTeamDay.values()) {
    if (games.size > 1) for (const gameId of games) flagged.add(gameId);
  }
  return flagged;
}

async function headLastModified(url) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15000);
  try {
    const response = await fetch(url, { method: "HEAD", signal: controller.signal });
    if (!response.ok) return { error: `http_${response.status}` };
    return { lastModified: response.headers.get("last-modified") };
  } catch (error) {
    return { error: `network: ${error.message}` };
  } finally {
    clearTimeout(timer);
  }
}

async function main() {
  const args = parseArgs(process.argv);
  const leagues = loadLeagues().filter((league) => league.game_source === "fiba_livestats")
    .filter((league) => !args.league || league.league_key === args.league || String(league.league_id) === args.league);
  const timeZones = new Map(leagues.map((league) => [Number(league.league_id), league.timezone ?? DEFAULT_TIMEZONE]));
  if (!leagues.length) throw new Error("No fiba_livestats league selected in config/leagues.json");

  const database = new DatabaseSync(args.database);
  const placeholders = leagues.map(() => "?").join(",");
  const rows = database.prepare(`
    SELECT g.game_id, g.league_id, g.season_id, g.game_date, g.home_team_id, g.away_team_id, s.json_url
    FROM games g JOIN source_livestats_games s USING (game_id)
    WHERE g.league_id IN (${placeholders})
      AND s.json_url IS NOT NULL
      AND g.status NOT IN ('scheduled', 'not_played')
      AND ${args.verify ? "g.game_date IS NOT NULL" : "(g.game_date IS NULL OR trim(g.game_date) = '')"}
    ORDER BY g.season_id, g.game_id
    ${args.limit ? `LIMIT ${Number(args.limit)}` : ""}
  `).all(...leagues.map((league) => league.league_id));
  console.log(`${args.verify ? "Verifying" : "Collecting"} ${rows.length} game date(s) from LiveStats Last-Modified`);

  const results = [];
  for (const [index, row] of rows.entries()) {
    const head = await headLastModified(row.json_url);
    const classified = head.error
      ? { date: null, hour: null, issue: head.error }
      : classifyLastModified(head.lastModified, row.season_id, timeZones.get(Number(row.league_id)) ?? DEFAULT_TIMEZONE);
    results.push({ ...row, last_modified: head.lastModified ?? null, ...classified });
    if ((index + 1) % 100 === 0) console.log(`  ${index + 1}/${rows.length}`);
    if (args.delay > 0) await sleep(args.delay);
  }

  if (args.verify) {
    const comparable = results.filter((row) => row.date);
    const agree = comparable.filter((row) => row.date === row.game_date);
    const disagree = comparable.filter((row) => row.date !== row.game_date);
    console.log(`Verify: ${agree.length}/${comparable.length} agree with existing dates; ${results.length - comparable.length} without a usable header`);
    for (const row of disagree.slice(0, 30)) {
      console.log(`  ${row.game_id}: existing=${row.game_date} last_modified=${row.last_modified} -> ${row.date} (hour ${row.hour}, ${row.issue ?? "ok"})`);
    }
    const passing = comparable.filter((row) => row.issue === null);
    const passingAgree = passing.filter((row) => row.date === row.game_date).length;
    console.log(`Of those passing the checks: ${passingAgree}/${passing.length} agree`);
    database.close();
    return;
  }

  const existing = database.prepare(`
    SELECT game_id, home_team_id, away_team_id, game_date FROM games
    WHERE game_date IS NOT NULL AND trim(game_date) <> ''
  `).all();
  const candidates = results.filter((row) => row.issue === null);
  const doubleBooked = doubleBookedGames(candidates, existing);
  for (const row of candidates) if (doubleBooked.has(row.game_id)) row.issue = "team_double_booked";

  let written = 0;
  database.exec("BEGIN");
  try {
    for (const row of results) {
      if (row.issue !== null) continue;
      const persisted = persistValidatedGameDate(database, row.game_id, row.date);
      if (persisted.status === "updated") written += 1;
      else if (persisted.status !== "unchanged") row.issue = `persist_${persisted.status}`;
    }
    database.exec("COMMIT");
  } catch (error) {
    database.exec("ROLLBACK");
    throw error;
  }
  database.close();

  const flagged = results.filter((row) => row.issue !== null);
  const counts = {};
  for (const row of flagged) counts[row.issue] = (counts[row.issue] ?? 0) + 1;
  const reportPath = join(dirname(args.database), "game_dates_report.json");
  writeFileSync(reportPath, JSON.stringify({
    generated_at: new Date().toISOString(),
    checked: results.length,
    written,
    flagged: counts,
    games: flagged.map(({ game_id, season_id, last_modified, date, hour, issue }) => ({ game_id, season_id, last_modified, local_date: date, local_hour: hour, issue })),
  }, null, 2));
  console.log(`Game dates: checked=${results.length} written=${written} flagged=${flagged.length} ${JSON.stringify(counts)}`);
  console.log(`Report: ${reportPath}`);
}

const samePath = (a, b) => (process.platform === "win32" ? resolve(a).toLowerCase() === resolve(b).toLowerCase() : resolve(a) === resolve(b));
if (process.argv[1] && samePath(fileURLToPath(import.meta.url), process.argv[1])) {
  main().catch((error) => {
    console.error(error.stack ?? String(error));
    process.exitCode = 1;
  });
}
