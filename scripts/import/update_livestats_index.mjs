#!/usr/bin/env node
// Build or refresh the LiveStats id index (data/livestats_index.db).
//
// First run (a few hours; resumable: stop any time, rerun continues):
//   node scripts/import/update_livestats_index.mjs
// Daily refresh (minutes): the same command. It
//   1. probes new ids up to the current frontier;
//   2. re-probes ids that were still unpublished, from roughly --recheck-days
//      ago, since a game's feed is published only once it has been played.
//
// Options: --from <id> (default 1900000, ~Aug 2021), --to <id>,
//          --recheck-days <n> (default 30), --concurrency <n> (default 10)

import { DatabaseSync } from "node:sqlite";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { findIdFrontier, indexIdRange, openLiveStatsIndex, livestatsIndexPath } from "../core/livestats_index.mjs";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");

const args = { from: 1_900_000, to: null, recheckDays: 30, concurrency: 10 };
for (let index = 2; index < process.argv.length; index += 1) {
  const arg = process.argv[index];
  const value = Number(process.argv[index + 1]);
  if (arg === "--from") args.from = value;
  else if (arg === "--to") args.to = value;
  else if (arg === "--recheck-days") args.recheckDays = value;
  else if (arg === "--concurrency") args.concurrency = value;
  else throw new Error(`Unknown argument ${arg}`);
  index += 1;
}

const database = openLiveStatsIndex();
try {
  const maxIndexed = database.prepare("SELECT MAX(match_id) AS id FROM livestats_index").get().id ?? args.from;
  // Old id ranges have long unused stretches, so search for the end of the id
  // space from the highest id ARC already knows (its mapped games are recent).
  let knownMax = 0;
  try {
    const arc = new DatabaseSync(process.env.ARC_DATABASE_PATH ?? join(rootDir, "data", "arc2.db"), { readOnly: true });
    knownMax = Number(arc.prepare("SELECT MAX(CAST(match_id AS INTEGER)) AS id FROM source_livestats_games").get().id ?? 0);
    arc.close();
  } catch {}
  const to = args.to ?? await findIdFrontier(Math.max(args.from, maxIndexed, knownMax));
  console.log(`index ${livestatsIndexPath}: scanning ${args.from}-${to} (chunks already scanned are skipped)`);
  const fresh = await indexIdRange(database, args.from, to, { concurrency: args.concurrency });
  console.log(`new ids: probed ${fresh.probed}, published ${fresh.published}, failed ${fresh.failed}`);

  // Ids created for games not yet played were 403 when probed; probe them again.
  const cutoff = new Date(Date.now() - args.recheckDays * 86_400_000).toISOString();
  const recheckFrom = database.prepare("SELECT MAX(match_id) AS id FROM livestats_index WHERE modified_utc < ?").get(cutoff).id;
  if (recheckFrom && args.to === null) {
    const known = new Set(database.prepare("SELECT match_id FROM livestats_index WHERE match_id >= ?").all(recheckFrom).map((row) => row.match_id));
    console.log(`recheck unpublished ids ${recheckFrom}-${to} (${to - recheckFrom + 1 - known.size} ids)`);
    const recheck = await indexIdRange(database, recheckFrom, to, { concurrency: args.concurrency, rescan: true, skipIds: known });
    console.log(`recheck: probed ${recheck.probed}, newly published ${recheck.published}, failed ${recheck.failed}`);
  }
  const total = database.prepare("SELECT COUNT(*) AS n, MIN(modified_utc) AS first, MAX(modified_utc) AS last FROM livestats_index").get();
  console.log(`index holds ${total.n} published games, ${total.first?.slice(0, 10)} to ${total.last?.slice(0, 10)}`);
  if (fresh.failed) console.log("some ids failed (network); rerun to retry them");
} finally {
  database.close();
}
