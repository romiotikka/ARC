// LiveStats id index: one row per published FIBA LiveStats game (any
// competition, any country) with its home team and end time, built by probing
// ids with tiny Range requests. Collectors look games up here by date and team
// instead of scanning. It lives in its own database (data/livestats_index.db)
// so ARC rebuilds never discard it.

import { DatabaseSync } from "node:sqlite";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { fetchLiveStatsHead, idRange, scanIds } from "./livestats_ids.mjs";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
export const livestatsIndexPath = process.env.ARC_LIVESTATS_INDEX_PATH ?? join(rootDir, "data", "livestats_index.db");

export function openLiveStatsIndex(path = livestatsIndexPath) {
  const database = new DatabaseSync(path);
  database.exec(`
    PRAGMA journal_mode = WAL;
    CREATE TABLE IF NOT EXISTS livestats_index (
      match_id INTEGER PRIMARY KEY,
      home_name TEXT,
      home_code TEXT,
      period INTEGER,
      modified_utc TEXT,          -- ISO time of Last-Modified (~ end of game)
      indexed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS livestats_index_modified ON livestats_index (modified_utc);
    -- Id chunks probed completely; unpublished ids inside them were 403 then.
    CREATE TABLE IF NOT EXISTS livestats_index_chunks (
      chunk_from INTEGER PRIMARY KEY,
      chunk_to INTEGER NOT NULL,
      scanned_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
  `);
  return database;
}

function isoOrNull(httpDate) {
  const time = Date.parse(httpDate ?? "");
  return Number.isFinite(time) ? new Date(time).toISOString() : null;
}

export function storeHeads(database, heads) {
  const insert = database.prepare(`
    INSERT INTO livestats_index (match_id, home_name, home_code, period, modified_utc)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT (match_id) DO UPDATE SET home_name = excluded.home_name, home_code = excluded.home_code,
      period = excluded.period, modified_utc = excluded.modified_utc, indexed_at = CURRENT_TIMESTAMP
  `);
  for (const head of heads) {
    insert.run(head.matchId, head.home, head.homeCode, Number.isFinite(head.period) ? head.period : null, isoOrNull(head.modified));
  }
}

/**
 * Probe [from, to] in chunks, skipping chunks already scanned unless
 * `rescan`. Ids that keep failing leave their chunk unrecorded, so the next
 * run retries it. Returns { probed, published, failed }.
 */
export async function indexIdRange(database, from, to, { chunkSize = 2000, concurrency = 10, rescan = false, skipIds = null, log = console.log } = {}) {
  const done = new Set(database.prepare("SELECT chunk_from FROM livestats_index_chunks").all().map((row) => row.chunk_from));
  const totals = { probed: 0, published: 0, failed: 0 };
  const started = Date.now();
  let lastLog = 0;
  for (let chunkFrom = from; chunkFrom <= to; chunkFrom += chunkSize) {
    const chunkTo = Math.min(chunkFrom + chunkSize - 1, to);
    if (!rescan && done.has(chunkFrom)) continue;
    const ids = idRange(chunkFrom, chunkTo).filter((id) => !skipIds?.has(id));
    const { found, failed } = await scanIds(ids, (id) => fetchLiveStatsHead(id), { concurrency });
    database.exec("BEGIN;");
    storeHeads(database, found);
    if (!failed.length && chunkTo - chunkFrom + 1 === chunkSize) {
      database.prepare("INSERT OR REPLACE INTO livestats_index_chunks (chunk_from, chunk_to) VALUES (?, ?)").run(chunkFrom, chunkTo);
    }
    database.exec("COMMIT;");
    totals.probed += ids.length;
    totals.published += found.length;
    totals.failed += failed.length;
    if (Date.now() - lastLog > 30_000 || chunkTo >= to) {
      lastLog = Date.now();
      const rate = totals.probed / Math.max(1, (Date.now() - started) / 1000);
      const left = Math.max(0, to - chunkTo);
      log(`  at ${chunkTo}: probed ${totals.probed}, published ${totals.published}, failed ${totals.failed}, ${rate.toFixed(0)} ids/s, ~${Math.round(left / Math.max(rate, 1) / 60)} min left`);
    }
  }
  return totals;
}

/**
 * End of the id space above `from`: the start of the first run of
 * `emptyBlocks` consecutive blocks whose spread samples hold no published
 * game. Single empty blocks occur inside the id space (unused id ranges).
 */
export async function findIdFrontier(from, { step = 1000, samples = 40, emptyBlocks = 5 } = {}) {
  let base = from;
  let lastPublished = from;
  for (;;) {
    const sample = idRange(0, samples - 1).map((i) => base + Math.floor((i * step) / samples));
    const { found } = await scanIds(sample, (id) => fetchLiveStatsHead(id), { concurrency: 8 });
    if (found.length) lastPublished = base;
    else if (base - lastPublished >= emptyBlocks * step) return lastPublished + step;
    base += step;
  }
}

/** Index rows whose end time lies in [fromIso, toIso]. */
export function indexRowsBetween(database, fromIso, toIso) {
  return database.prepare(`
    SELECT match_id, home_name, home_code, period, modified_utc FROM livestats_index
    WHERE modified_utc BETWEEN ? AND ? ORDER BY match_id
  `).all(fromIso, toIso);
}
