#!/usr/bin/env node
/**
 * ARC full rebuild.
 *
 * Builds a brand-new database from database/schema.sql, carries over only the
 * game SOURCES from the active database, re-derives everything else (teams,
 * players, identities, box scores, events, lineups) from the stored LiveStats
 * snapshots, checks the result, and only then replaces data/arc2.db.
 *
 * Carried over (sources):  leagues, seasons, games (schedule columns),
 *                          source_livestats_games, source_game_snapshots
 * Re-created from scratch: everything else
 * Replayed from file:      data/identity_overrides.json (scoped human decisions)
 *
 * Usage (from the ARC root):
 *   node scripts/import/rebuild_arc.mjs                   # interactive confirm
 *   node scripts/import/rebuild_arc.mjs --yes             # no prompt
 *   node scripts/import/rebuild_arc.mjs --collect         # refresh schedules first (network)
 *   node scripts/import/rebuild_arc.mjs --resume <candidate.db>
 *   node scripts/import/rebuild_arc.mjs --strict          # block promotion on any failed game
 *   node scripts/import/rebuild_arc.mjs --no-promote      # build + check, keep active DB
 *   --source <db> / --target <db>                         # defaults: data/arc2.db
 */

import { DatabaseSync } from "node:sqlite";
import { createInterface } from "node:readline/promises";
import { stdin, stdout } from "node:process";
import { copyFile, mkdir, rename } from "node:fs/promises";
import { existsSync, statSync } from "node:fs";
import { dirname, join, resolve, basename } from "node:path";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { readFileSync } from "node:fs";
import { loadLeagues, upsertLeagues } from "../lib/leagues.mjs";
import { syncIdentityOverrides, identityOverridesPath } from "../lib/estlatbl-utils.mjs";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..", "..");
const schemaPath = join(root, "database", "schema.sql");

function parseArgs(argv) {
  const args = { yes: false, collect: false, resume: null, strict: false, promote: true, source: null, target: null };
  for (let index = 2; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === "--yes") args.yes = true;
    else if (arg === "--collect") args.collect = true;
    else if (arg === "--strict") args.strict = true;
    else if (arg === "--allow-failures") args.strict = false; // kept for compatibility (default)
    else if (arg === "--no-promote") args.promote = false;
    else if (arg === "--resume") args.resume = resolve(argv[++index]);
    else if (arg === "--source") args.source = resolve(argv[++index]);
    else if (arg === "--target") args.target = resolve(argv[++index]);
    else throw new Error(`Unknown argument: ${arg}`);
  }
  const defaultDb = resolve(root, "data", "arc2.db");
  args.target = args.target ?? defaultDb;
  args.source = args.source ?? args.target;
  return args;
}

const timestamp = () => new Date().toISOString().replace(/[-:]/g, "").replace(/\.\d{3}Z$/, "Z");
const pythonExecutable = () => process.env.ARC_PYTHON ?? process.env.PYTHON ?? (process.platform === "win32" ? "py" : "python3");

async function confirm(question, expected) {
  if (!stdin.isTTY || !stdout.isTTY) {
    throw new Error("Interactive terminal required (or pass --yes).");
  }
  const terminal = createInterface({ input: stdin, output: stdout });
  try {
    const answer = await terminal.question(question);
    if (answer.trim() !== expected) throw new Error("Confirmation did not match; nothing was changed.");
  } finally {
    terminal.close();
  }
}

function columns(database, schema, table) {
  return database.prepare(`PRAGMA ${schema}.table_info("${table}")`).all().map((row) => row.name);
}

function tableExists(database, schema, table) {
  return Boolean(database.prepare(`SELECT 1 FROM ${schema}.sqlite_master WHERE type='table' AND name=?`).get(table));
}

/** Copy the intersecting columns of one table from the attached source. */
function copyTable(database, table, { where = "", overrides = {} } = {}) {
  if (!tableExists(database, "src", table)) return 0;
  const sourceColumns = new Set(columns(database, "src", table));
  const targetColumns = columns(database, "main", table).filter((name) => sourceColumns.has(name) || name in overrides);
  const select = targetColumns.map((name) => (name in overrides ? `${overrides[name]} AS "${name}"` : `"${name}"`)).join(", ");
  const quoted = targetColumns.map((name) => `"${name}"`).join(", ");
  const result = database.prepare(`INSERT INTO main."${table}" (${quoted}) SELECT ${select} FROM src."${table}" ${where}`).run();
  return Number(result.changes);
}

function createCandidate(sourcePath, candidatePath, leagues) {
  const database = new DatabaseSync(candidatePath);
  try {
    database.exec(readFileSync(schemaPath, "utf8"));
    database.exec("PRAGMA foreign_keys = OFF;");
    database.prepare("ATTACH DATABASE ? AS src").run(sourcePath);
    database.exec("BEGIN;");
    const counts = {
      leagues: copyTable(database, "leagues"),
      seasons: copyTable(database, "seasons"),
      // Schedule/source columns only: team identities are rebuilt, so the
      // team links are cleared and every played game is queued again.
      games: copyTable(database, "games", {
        overrides: {
          home_team_id: "NULL",
          away_team_id: "NULL",
          status: "CASE WHEN status IN ('scheduled', 'not_played', 'source_unavailable') THEN status ELSE 'scheduled_or_import_pending' END",
        },
      }),
      source_livestats_games: copyTable(database, "source_livestats_games"),
      source_game_snapshots: copyTable(database, "source_game_snapshots", { where: "WHERE provider = 'fiba_livestats'" }),
    };
    upsertLeagues(database, leagues);
    database.exec("COMMIT;");
    database.exec("DETACH DATABASE src;");
    database.exec("PRAGMA foreign_keys = ON;");
    const violations = database.prepare("PRAGMA foreign_key_check").all();
    if (violations.length) throw new Error(`Copied sources violate foreign keys (${violations.length} rows); source database is inconsistent.`);
    counts.overrides = syncIdentityOverrides(database, sourcePath);
    return counts;
  } catch (error) {
    try { database.exec("ROLLBACK;"); } catch {}
    throw error;
  } finally {
    database.close();
  }
}

function run(command, args, env, label) {
  return new Promise((resolvePromise, reject) => {
    console.log(`\n=== ${label} ===`);
    const child = spawn(command, args, { cwd: root, env, stdio: ["ignore", "pipe", "pipe"], windowsHide: true });
    let stdoutText = "";
    child.stdout.on("data", (chunk) => { const value = chunk.toString(); stdoutText += value; stdout.write(value); });
    child.stderr.on("data", (chunk) => process.stderr.write(chunk));
    child.on("error", reject);
    child.on("close", (code) => resolvePromise({ code, stdout: stdoutText }));
  });
}

/** Hard checks; any failure keeps the active database untouched. */
function qualityReport(candidatePath) {
  const database = new DatabaseSync(candidatePath, { readOnly: true });
  const scalar = (sql, ...params) => Number(Object.values(database.prepare(sql).get(...params))[0] ?? 0);
  try {
    const report = {
      integrity: database.prepare("PRAGMA integrity_check").get().integrity_check,
      foreign_key_violations: database.prepare("PRAGMA foreign_key_check").all().length,
      eligible_games: scalar(`SELECT COUNT(*) FROM source_livestats_games s JOIN games g USING (game_id)
        WHERE COALESCE(g.status,'') NOT IN ('scheduled','not_played','source_unavailable')`),
      imported_games: scalar("SELECT COUNT(DISTINCT game_id) FROM active_reconstructions"),
      review_games: scalar("SELECT COUNT(*) FROM games WHERE status = 'identity_review_required'"),
      failed_games: scalar("SELECT COUNT(*) FROM games WHERE status IN ('boxscore_import_failed','promotion_failed')"),
      failed_list: database.prepare(`SELECT g.game_id, f.error_type, substr(f.error_message, 1, 160) AS message
        FROM games g LEFT JOIN failed_imports f ON f.game_id = g.game_id AND f.status = 'pending'
        WHERE g.status IN ('boxscore_import_failed','promotion_failed') ORDER BY g.game_id`).all(),
      incomplete_team_games: scalar("SELECT COUNT(*) FROM (SELECT game_id FROM team_games GROUP BY game_id HAVING COUNT(*) <> 2)"),
      // The three invariants the 2026-11-28 audit found broken:
      player_games_vs_decision: scalar(`SELECT COUNT(*) FROM player_games pg
        JOIN identity_decisions d ON d.identity_decision_id = pg.identity_decision_id
        WHERE pg.player_id IS NOT d.arc_player_id`),
      events_player_not_in_box_score: scalar(`SELECT COUNT(*) FROM events e WHERE e.player_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM player_games pg WHERE pg.game_id = e.game_id AND pg.player_id = e.player_id)`),
      player_twice_in_game: scalar(`SELECT COUNT(*) FROM (SELECT game_id, player_id FROM player_games
        WHERE player_id IS NOT NULL GROUP BY 1, 2 HAVING COUNT(*) > 1)`),
      lineup_with_duplicate_player: scalar(`SELECT COUNT(*) FROM lineup_segments s JOIN lineups l USING (lineup_id)
        WHERE l.player_1 IN (l.player_2,l.player_3,l.player_4,l.player_5) OR l.player_2 IN (l.player_3,l.player_4,l.player_5)
           OR l.player_3 IN (l.player_4,l.player_5) OR l.player_4 = l.player_5`),
      players: scalar("SELECT COUNT(*) FROM players"),
      teams: scalar("SELECT COUNT(*) FROM teams"),
      player_games: scalar("SELECT COUNT(*) FROM player_games"),
      events: scalar("SELECT COUNT(*) FROM events"),
      lineup_segments: scalar("SELECT COUNT(*) FROM lineup_segments"),
    };
    report.per_season = database.prepare(`
      SELECT s.season_id,
             COUNT(*) AS eligible,
             SUM(CASE WHEN a.game_id IS NOT NULL THEN 1 ELSE 0 END) AS imported,
             SUM(CASE WHEN g.status = 'identity_review_required' THEN 1 ELSE 0 END) AS review,
             SUM(CASE WHEN g.status IN ('boxscore_import_failed','promotion_failed') THEN 1 ELSE 0 END) AS failed
      FROM source_livestats_games s JOIN games g USING (game_id)
      LEFT JOIN active_reconstructions a ON a.game_id = s.game_id
      WHERE COALESCE(g.status,'') NOT IN ('scheduled','not_played','source_unavailable')
      GROUP BY s.season_id ORDER BY s.season_id
    `).all();
    report.review_reasons = database.prepare(`
      SELECT json_extract(r.value, '$.reason_code') AS reason_code, COUNT(*) AS n
      FROM source_import_analytical_candidates c, json_each(json_extract(c.candidate_json, '$.reviews')) r
      WHERE c.candidate_id IN (SELECT MAX(candidate_id) FROM source_import_analytical_candidates GROUP BY game_id)
        AND c.status = 'review_required'
      GROUP BY 1 ORDER BY 2 DESC
    `).all();
    return report;
  } finally {
    database.close();
  }
}

function blockingProblems(report, args) {
  const problems = [];
  if (report.integrity !== "ok") problems.push(`integrity_check=${report.integrity}`);
  for (const key of ["foreign_key_violations", "incomplete_team_games", "player_games_vs_decision",
    "events_player_not_in_box_score", "player_twice_in_game", "lineup_with_duplicate_player"]) {
    if (report[key] > 0) problems.push(`${key}=${report[key]}`);
  }
  const accounted = report.imported_games + report.review_games + report.failed_games;
  if (accounted !== report.eligible_games) {
    problems.push(`eligible=${report.eligible_games} but imported+review+failed=${accounted} (games silently skipped)`);
  }
  // Individual game failures (a source that is no longer served, a
  // substitution anomaly in one feed) leave that game out and are reported;
  // they do not block the rest. --strict makes any failure blocking.
  if (report.failed_games > 0 && args.strict) problems.push(`failed_games=${report.failed_games} (--strict)`);
  if (report.failed_games > Math.max(10, report.eligible_games * 0.02)) {
    problems.push(`failed_games=${report.failed_games} exceeds 2% of eligible games; something systemic is wrong`);
  }
  if (report.imported_games === 0) problems.push("no games were imported");
  return problems;
}

function printReport(report) {
  console.log("\n=== Rebuild quality report ===");
  console.log(`integrity=${report.integrity} foreign_key_violations=${report.foreign_key_violations}`);
  console.log(`games: eligible=${report.eligible_games} imported=${report.imported_games} review=${report.review_games} failed=${report.failed_games}`);
  for (const row of report.per_season) {
    console.log(`  season ${row.season_id}: eligible=${row.eligible} imported=${row.imported} review=${row.review} failed=${row.failed}`);
  }
  console.log(`invariants: player_games_vs_decision=${report.player_games_vs_decision} events_player_not_in_box_score=${report.events_player_not_in_box_score} player_twice_in_game=${report.player_twice_in_game} lineup_with_duplicate_player=${report.lineup_with_duplicate_player}`);
  console.log(`rows: teams=${report.teams} players=${report.players} player_games=${report.player_games} events=${report.events} lineup_segments=${report.lineup_segments}`);
  for (const row of report.failed_list ?? []) {
    console.log(`  failed ${row.game_id}: ${row.error_type ?? "?"} ${row.message ?? ""}`);
  }
  if (report.review_reasons.length) {
    console.log(`review reasons: ${report.review_reasons.map((row) => `${row.reason_code}=${row.n}`).join(", ")}`);
  }
}

function fileFingerprint(path) {
  const stat = statSync(path);
  return `${stat.size}:${stat.mtimeMs}`;
}

async function main() {
  const args = parseArgs(process.argv);
  const leagues = loadLeagues();
  const dataDir = dirname(args.target);
  await mkdir(dataDir, { recursive: true });
  const stamp = timestamp();
  let candidatePath;

  if (args.resume) {
    candidatePath = args.resume;
    if (!existsSync(candidatePath)) throw new Error(`Candidate does not exist: ${candidatePath}`);
    console.log(`Resuming rebuild candidate ${candidatePath}`);
  } else {
    if (!existsSync(args.source)) throw new Error(`Source database not found: ${args.source}`);
    for (const suffix of ["-wal", "-journal"]) {
      if (existsSync(`${args.source}${suffix}`)) throw new Error(`Close every program using ${args.source} (found ${basename(args.source)}${suffix}).`);
    }
    console.log("ARC rebuild");
    console.log(`  sources from: ${args.source}`);
    console.log(`  target:       ${args.target}`);
    console.log("  kept:         leagues, seasons, games schedule, LiveStats mappings and snapshots");
    console.log("  rebuilt:      teams, players, identities, box scores, events, lineups");
    console.log(`  overrides:    ${identityOverridesPath(args.source)}`);
    if (!args.yes) await confirm(`Type REBUILD to continue: `, "REBUILD");
    candidatePath = join(dataDir, `arc2.candidate-${stamp}.db`);
    const counts = createCandidate(args.source, candidatePath, leagues);
    console.log(`\nCandidate created: ${candidatePath}`);
    console.log(`  copied: ${Object.entries(counts).map(([key, value]) => `${key}=${value}`).join(", ")}`);
    const missing = (() => {
      const database = new DatabaseSync(candidatePath, { readOnly: true });
      try {
        return Number(database.prepare(`SELECT COUNT(*) AS n FROM source_livestats_games s JOIN games g USING (game_id)
          WHERE COALESCE(g.status,'') NOT IN ('scheduled','not_played','source_unavailable')
            AND NOT EXISTS (SELECT 1 FROM source_game_snapshots p WHERE p.game_id = s.game_id)`).get().n);
      } finally { database.close(); }
    })();
    if (missing) console.log(`  ${missing} played game(s) have no stored snapshot and will be fetched from LiveStats.`);
  }

  const env = { ...process.env, ARC_DATABASE_PATH: candidatePath, ARC_PYTHON: pythonExecutable(), ARC_LOG_DIR: join(root, "logs") };
  if (args.collect) {
    for (const league of leagues) {
      if (!league.collector) continue;
      await run(process.execPath, [join(root, league.collector)], env, `Collect schedule: ${league.league_key}`);
    }
  }
  const importRun = await run(process.execPath, [join(root, "scripts", "import", "import_livestats_games.mjs"), "--all"], env,
    "Import every eligible game (chronological)");
  if (!/Import complete:/.test(importRun.stdout) && importRun.code !== 0) {
    throw new Error(`Importer crashed (exit ${importRun.code}); candidate kept: ${candidatePath}`);
  }

  const report = qualityReport(candidatePath);
  printReport(report);
  const problems = blockingProblems(report, args);
  if (problems.length) {
    console.error(`\nREBUILD NOT PROMOTED:\n  - ${problems.join("\n  - ")}`);
    console.error(`Active database unchanged. Candidate kept for inspection/resume: ${candidatePath}`);
    process.exitCode = 1;
    return;
  }
  if (!args.promote) {
    console.log(`\n--no-promote: candidate passed all checks and was kept at ${candidatePath}`);
    return;
  }

  const backupPath = join(dataDir, `arc2.before-rebuild-${stamp}.db`);
  if (existsSync(args.target)) {
    for (const suffix of ["-wal", "-journal"]) {
      if (existsSync(`${args.target}${suffix}`)) throw new Error(`Close every program using ${args.target}; candidate kept: ${candidatePath}`);
    }
    const before = fileFingerprint(args.target);
    await copyFile(args.target, backupPath);
    if (fileFingerprint(args.target) !== before) throw new Error(`Active database changed during backup; candidate kept: ${candidatePath}`);
  }
  // rename() replaces the target in one step (MoveFileEx REPLACE_EXISTING on Windows).
  await rename(candidatePath, args.target);
  console.log("\n=== Rebuild promoted ===");
  console.log(`Active database: ${args.target}`);
  if (existsSync(backupPath)) console.log(`Previous database kept as: ${backupPath}`);
  if (report.review_games > 0) {
    console.log(`\n${report.review_games} game(s) wait for an identity decision. Next:`);
    console.log("  py arc_identity_review_tool/identity_review_app.py --database data/arc2.db");
    console.log("  node scripts/import/import_livestats_games.mjs --retry-reviews");
  }
}

main().catch((error) => {
  console.error(`\nREBUILD FAILED: ${error.message}`);
  process.exitCode = 1;
});
