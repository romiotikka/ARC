// Game dates for Estonian-Latvian League games from their official basket.ee game pages
// (https://www.basket.ee/et/ajakava-ja-tulemused?gid=<id>), which show the tip-off date and time.
//
//   node scripts/import/collect_basket_ee_game_dates.mjs                 fill missing dates
//   node scripts/import/collect_basket_ee_game_dates.mjs --verify        also compare dates already stored
//   node scripts/import/collect_basket_ee_game_dates.mjs --verify --correct   ...and replace wrong ones
//   options: --dry-run (write nothing), --offline (cached pages only), --delay <ms> (default 1000),
//            --game-id <id,...> (ARC game ids, e.g. estlatbl_2025212062)
//
// Why: basket.ee lists only the current season (it ignores sid), so older games got their date from the
// LiveStats feed's Last-Modified header. That is the last correction time, not the tip-off: a late-night
// correction lands on the next day, and some games had no usable value at all.
//
// A date is written only if the page's teams (via config/teams.json) and final score match the game in
// arc2.db, and if, with all proposed dates applied, neither team has another game on that day. Everything
// else is listed in data/basket_ee_dates_report.json and left unchanged. Pages are cached in
// .cache/basket_ee/games (shared with scripts/identity/enrich_players_from_basket.py).

import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";
import { correctGameDate, persistValidatedGameDate } from "../core/game_dates.mjs";
import { isBrowserCheck, parseBasketEeGamePage } from "../leagues/estlatbl/game_page.mjs";
import { findRegisteredClub, teamNameKey } from "../lib/leagues.mjs";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const databasePath = process.env.ARC_DATABASE_PATH ?? join(rootDir, "data", "arc2.db");
const cacheDir = join(rootDir, ".cache", "basket_ee", "games");
const reportPath = join(rootDir, "data", "basket_ee_dates_report.json");
const GAME_URL = "https://www.basket.ee/et/ajakava-ja-tulemused?gid=";
const USER_AGENT = "ARC research (basketball analytics; contact via basket.ee)";
const LEAGUE_ID = 1;
const PREFIX = "estlatbl_";

function parseArgs(argv) {
  const args = { verify: false, correct: false, dryRun: false, offline: false, delay: 1000, gameIds: null };
  for (let i = 2; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--verify") args.verify = true;
    else if (arg === "--correct") args.correct = true;
    else if (arg === "--dry-run") args.dryRun = true;
    else if (arg === "--offline") args.offline = true;
    else if (arg === "--delay") args.delay = Number(argv[++i]);
    else if (arg === "--game-id") args.gameIds = argv[++i].split(",").map((s) => s.trim()).filter(Boolean);
    else throw new Error(`unknown argument ${arg}`);
  }
  if (args.correct && !args.verify) throw new Error("--correct needs --verify");
  if (!Number.isFinite(args.delay) || args.delay < 0) throw new Error("--delay must be a number of milliseconds");
  return args;
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
let lastFetch = 0;

async function loadPage(gid, args) {
  const path = join(cacheDir, `${gid}.html`);
  if (existsSync(path)) return { html: readFileSync(path, "utf8"), cached: true };
  if (args.offline) return { html: null, cached: false };
  const wait = args.delay - (Date.now() - lastFetch);
  if (wait > 0) await sleep(wait);
  lastFetch = Date.now();
  const response = await fetch(`${GAME_URL}${gid}`, { headers: { "User-Agent": USER_AGENT } });
  if (!response.ok) throw new Error(`basket.ee ${response.status} for gid=${gid}`);
  const html = await response.text();
  if (isBrowserCheck(html)) throw new Error(`basket.ee returned a browser check for gid=${gid}; stopping`);
  // Cache only pages that parse, so a changed or broken page is fetched again next time.
  if (parseBasketEeGamePage(html).issues.length === 0) {
    mkdirSync(cacheDir, { recursive: true });
    writeFileSync(path, html, "utf8");
  }
  return { html, cached: false };
}

function sameClub(seasonId, pageName, arcName) {
  const page = findRegisteredClub(LEAGUE_ID, seasonId, pageName);
  const arc = findRegisteredClub(LEAGUE_ID, seasonId, arcName);
  if (page && arc) return page.key === arc.key;
  return teamNameKey(pageName) === teamNameKey(arcName);   // unregistered: exact folded name only
}

async function main() {
  const args = parseArgs(process.argv);
  const database = new DatabaseSync(databasePath, { readOnly: args.dryRun });
  database.exec("PRAGMA busy_timeout = 30000");

  const games = database.prepare(`
    SELECT g.game_id, g.season_id, g.game_date, g.home_team_id, g.away_team_id, g.home_score, g.away_score,
           th.canonical_name AS home_name, ta.canonical_name AS away_name
    FROM games g JOIN teams th ON th.team_id = g.home_team_id JOIN teams ta ON ta.team_id = g.away_team_id
    WHERE g.league_id = ? AND g.status = 'boxscore_imported' AND g.home_score IS NOT NULL AND g.away_score IS NOT NULL
    ORDER BY g.game_id`).all(LEAGUE_ID);
  const selected = games.filter((g) => (args.gameIds ? args.gameIds.includes(g.game_id) : args.verify || !g.game_date));
  if (args.gameIds) {
    const known = new Set(games.map((g) => g.game_id));
    for (const id of args.gameIds) if (!known.has(id)) console.warn(`skip ${id}: not an imported EstLatBL game with a score`);
  }
  console.log(`${selected.length} game(s) to check${args.dryRun ? " (dry run)" : ""}`);

  const results = [];
  let fetched = 0;
  for (const [index, game] of selected.entries()) {
    const gid = game.game_id.slice(PREFIX.length);
    const result = { game_id: game.game_id, stored_date: game.game_date ?? null };
    results.push(result);
    let page;
    try {
      page = await loadPage(gid, args);
    } catch (error) {
      result.outcome = "fetch_failed";
      result.detail = error.message;
      if (/browser check/.test(error.message)) throw error;
      continue;
    }
    if (!page.cached && page.html !== null) fetched += 1;
    if (page.html === null) { result.outcome = "not_cached"; continue; }
    const parsed = parseBasketEeGamePage(page.html);
    result.page_date = parsed.gameDate;
    result.page_time = parsed.time;
    if (parsed.issues.length) { result.outcome = "unparsed"; result.detail = parsed.issues.join(","); continue; }
    const teamsMatch = sameClub(game.season_id, parsed.home.name, game.home_name)
      && sameClub(game.season_id, parsed.away.name, game.away_name);
    const scoreMatch = parsed.home.total === game.home_score && parsed.away.total === game.away_score;
    if (!teamsMatch || !scoreMatch) {
      result.outcome = "game_mismatch";
      result.detail = `page ${parsed.home.name} ${parsed.home.total}-${parsed.away.total} ${parsed.away.name}; `
        + `arc ${game.home_name} ${game.home_score}-${game.away_score} ${game.away_name}`;
      continue;
    }
    result.outcome = game.game_date === parsed.gameDate ? "confirmed" : game.game_date ? "differs" : "missing";
    if ((index + 1) % 100 === 0) console.log(`  ${index + 1}/${selected.length} checked, ${fetched} fetched`);
  }

  // Proposed changes, then a schedule check on the final state: no team twice on one day.
  const proposed = new Map();
  for (const r of results) {
    if (r.outcome === "missing" || (r.outcome === "differs" && args.correct)) proposed.set(r.game_id, r.page_date);
  }
  const finalDate = new Map();
  for (const row of database.prepare("SELECT game_id, game_date, home_team_id, away_team_id FROM games WHERE game_date IS NOT NULL OR game_id IN (SELECT value FROM json_each(?))")
    .all(JSON.stringify([...proposed.keys()]))) {
    finalDate.set(row.game_id, { date: proposed.get(row.game_id) ?? row.game_date, teams: [row.home_team_id, row.away_team_id] });
  }
  const busy = new Map();                                   // "team|date" -> game ids
  for (const [gameId, { date, teams }] of finalDate) {
    for (const team of teams) {
      const key = `${team}|${date}`;
      busy.set(key, [...(busy.get(key) ?? []), gameId]);
    }
  }
  for (const r of results) {
    if (!proposed.has(r.game_id)) continue;
    const { date, teams } = finalDate.get(r.game_id);
    const clash = teams.flatMap((team) => busy.get(`${team}|${date}`).filter((id) => id !== r.game_id));
    if (clash.length) {
      proposed.delete(r.game_id);
      r.outcome = `${r.outcome}_blocked`;
      r.detail = `team already plays on ${date}: ${[...new Set(clash)].join(", ")}`;
    }
  }

  if (!args.dryRun && proposed.size) {
    database.exec("BEGIN IMMEDIATE");
    try {
      for (const r of results) {
        if (!proposed.has(r.game_id)) continue;
        const status = r.stored_date === null
          ? persistValidatedGameDate(database, r.game_id, r.page_date).status
          : correctGameDate(database, r.game_id, r.stored_date, r.page_date).status;
        r.written = status;
      }
      database.exec("COMMIT");
    } catch (error) {
      database.exec("ROLLBACK");
      throw error;
    }
  }

  const counts = {};
  for (const r of results) counts[r.outcome] = (counts[r.outcome] ?? 0) + 1;
  const written = results.filter((r) => r.written === "updated" || r.written === "corrected").length;
  const report = { generated_at: new Date().toISOString(), mode: { ...args }, checked: results.length, fetched, counts,
    written, games: results.filter((r) => r.outcome !== "confirmed") };
  if (!args.dryRun) writeFileSync(reportPath, `${JSON.stringify(report, null, 2)}\n`, "utf8");
  console.log(`checked ${results.length}, fetched ${fetched}, ${JSON.stringify(counts)}, written ${written}${args.dryRun ? " (dry run: nothing written)" : ""}`);
  for (const r of report.games) {
    console.log(`  ${r.game_id}: ${r.outcome}${r.stored_date ? ` stored ${r.stored_date}` : ""}${r.page_date ? ` page ${r.page_date} ${r.page_time}` : ""}${r.detail ? ` (${r.detail})` : ""}${r.written ? ` -> ${r.written}` : ""}`);
  }
  if (!args.dryRun) console.log(`report: ${reportPath}`);
}

main().catch((error) => {
  console.error(error.message);
  process.exitCode = 1;
});
