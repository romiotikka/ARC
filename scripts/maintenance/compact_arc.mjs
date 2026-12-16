#!/usr/bin/env node
/**
 * Compact an ARC database without changing any analytical result.
 *
 *   1. events.metadata_json keeps only what has no column and is read later
 *      (scripts/lib/event_metadata.mjs); name spellings, periodType, gt and
 *      clean identity statuses are dropped (the full action stays in the
 *      immutable source snapshot).
 *   2. Resolved dead-letter rows (failed_imports status='resolved') are removed.
 *   3. Redundant event indexes are replaced by the ones in database/schema.sql.
 *   4. VACUUM INTO a fresh file.
 *
 * Works on a copy. The result replaces the database only after integrity and
 * foreign-key checks pass and every table keeps its row count (except the
 * removed dead-letter rows). The original is kept as <name>.before-compact-<stamp>.db.
 *
 *   node scripts/maintenance/compact_arc.mjs            dry run: report only
 *   node scripts/maintenance/compact_arc.mjs --yes      compact and replace
 *   options: --database <path>
 */
import { copyFileSync, existsSync, renameSync, rmSync, statSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";
import { slimEventMetadata } from "../lib/event_metadata.mjs";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");

function parseArgs(argv) {
  const args = { database: process.env.ARC_DATABASE_PATH ?? join(rootDir, "data", "arc2.db"), yes: false };
  for (let index = 2; index < argv.length; index += 1) {
    if (argv[index] === "--yes") args.yes = true;
    else if (argv[index] === "--database") args.database = argv[++index];
    else throw new Error(`Unknown argument ${argv[index]}`);
  }
  return args;
}

const mb = (bytes) => `${(bytes / 1024 / 1024).toFixed(0)} MB`;

function tableCounts(database) {
  const tables = database.prepare("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name").all().map((row) => row.name);
  return Object.fromEntries(tables.map((name) => [name, Number(database.prepare(`SELECT count(*) AS n FROM "${name}"`).get().n)]));
}

function slimAllEventMetadata(database, apply) {
  const select = database.prepare("SELECT event_id, metadata_json FROM events WHERE event_id > ? ORDER BY event_id LIMIT 5000");
  const update = database.prepare("UPDATE events SET metadata_json = ? WHERE event_id = ?");
  let lastId = 0;
  let before = 0;
  let after = 0;
  let changed = 0;
  for (;;) {
    const rows = select.all(lastId);
    if (!rows.length) break;
    for (const row of rows) {
      lastId = row.event_id;
      if (row.metadata_json === null) continue;
      before += Buffer.byteLength(row.metadata_json);
      let parsed;
      try {
        parsed = JSON.parse(row.metadata_json);
      } catch {
        after += Buffer.byteLength(row.metadata_json);
        continue;
      }
      const slim = slimEventMetadata(parsed);
      after += slim === null ? 0 : Buffer.byteLength(slim);
      if (slim !== row.metadata_json) {
        changed += 1;
        if (apply) update.run(slim, row.event_id);
      }
    }
  }
  return { before, after, changed };
}

function replaceEventIndexes(database) {
  database.exec(`
    DROP INDEX IF EXISTS idx_events_game;
    DROP INDEX IF EXISTS idx_events_action_number;
    DROP INDEX IF EXISTS idx_events_player;
    CREATE INDEX IF NOT EXISTS idx_events_player_game ON events (player_id, game_id);
  `);
}

function main() {
  const args = parseArgs(process.argv);
  if (!existsSync(args.database)) throw new Error(`Database not found: ${args.database}`);
  const sizeBefore = statSync(args.database).size;

  if (!args.yes) {
    const database = new DatabaseSync(args.database, { readOnly: true });
    const metadata = slimAllEventMetadata(database, false);
    const resolved = Number(database.prepare("SELECT count(*) AS n FROM failed_imports WHERE status = 'resolved'").get().n);
    const indexes = database.prepare("SELECT name FROM sqlite_master WHERE type = 'index' AND name IN ('idx_events_game','idx_events_action_number','idx_events_player')").all().map((row) => row.name);
    const freePages = Number(database.prepare("PRAGMA freelist_count").get().freelist_count);
    const pageSize = Number(database.prepare("PRAGMA page_size").get().page_size);
    database.close();
    console.log(`Database: ${args.database} (${mb(sizeBefore)})`);
    console.log(`events.metadata_json: ${mb(metadata.before)} -> ${mb(metadata.after)} (${metadata.changed} rows change)`);
    console.log(`Resolved dead-letter rows to remove: ${resolved}`);
    console.log(`Redundant event indexes to drop: ${indexes.join(", ") || "none"}`);
    console.log(`Free pages: ${mb(freePages * pageSize)}`);
    console.log("Dry run. Run again with --yes to compact (the original is kept as a backup).");
    return;
  }

  const stamp = new Date().toISOString().replace(/[-:]/g, "").replace(/\..+/, "Z");
  const workPath = `${args.database}.compact-work`;
  const resultPath = `${args.database}.compact-result`;
  const backupPath = args.database.replace(/\.db$/, "") + `.before-compact-${stamp}.db`;
  for (const path of [workPath, resultPath]) rmSync(path, { force: true });

  console.log(`Copying ${args.database} -> working copy`);
  copyFileSync(args.database, workPath);
  const work = new DatabaseSync(workPath);
  const countsBefore = tableCounts(work);
  work.exec("BEGIN");
  let metadata;
  let removedDeadLetters;
  try {
    metadata = slimAllEventMetadata(work, true);
    removedDeadLetters = Number(work.prepare("DELETE FROM failed_imports WHERE status = 'resolved'").run().changes);
    replaceEventIndexes(work);
    work.exec("COMMIT");
  } catch (error) {
    work.exec("ROLLBACK");
    work.close();
    rmSync(workPath, { force: true });
    throw error;
  }
  console.log(`events.metadata_json: ${mb(metadata.before)} -> ${mb(metadata.after)} (${metadata.changed} rows)`);
  console.log(`Removed resolved dead-letter rows: ${removedDeadLetters}`);
  console.log("VACUUM INTO compacted file");
  work.exec(`VACUUM INTO '${resultPath.replace(/'/g, "''")}'`);
  work.close();
  rmSync(workPath, { force: true });

  const result = new DatabaseSync(resultPath);
  const integrity = result.prepare("PRAGMA integrity_check").all().map((row) => Object.values(row)[0]);
  const foreignKeys = result.prepare("PRAGMA foreign_key_check").all();
  const countsAfter = tableCounts(result);
  result.close();

  const problems = [];
  if (integrity.length !== 1 || integrity[0] !== "ok") problems.push(`integrity_check: ${integrity.slice(0, 5).join("; ")}`);
  if (foreignKeys.length) problems.push(`foreign_key_check: ${foreignKeys.length} violation(s)`);
  for (const [table, count] of Object.entries(countsBefore)) {
    const expected = table === "failed_imports" ? count - removedDeadLetters : count;
    if (countsAfter[table] !== expected) problems.push(`${table}: ${count} rows before, ${countsAfter[table]} after`);
  }
  if (problems.length) {
    console.error("COMPACTION NOT APPLIED:");
    for (const problem of problems) console.error(`  ${problem}`);
    console.error(`Result kept for inspection: ${resultPath}`);
    process.exitCode = 1;
    return;
  }

  renameSync(args.database, backupPath);
  renameSync(resultPath, args.database);
  const sizeAfter = statSync(args.database).size;
  console.log(`Compacted: ${mb(sizeBefore)} -> ${mb(sizeAfter)}; all row counts and checks OK`);
  console.log(`Original kept as ${backupPath}`);
}

try {
  main();
} catch (error) {
  console.error(error.stack ?? String(error));
  process.exitCode = 1;
}
