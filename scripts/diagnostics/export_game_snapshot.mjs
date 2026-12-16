#!/usr/bin/env node
// Read-only: write the newest stored LiveStats snapshot of one game to data/probe/<game_id>.json
//   node scripts/diagnostics/export_game_snapshot.mjs estlatbl_2027212018
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { gunzipSync } from "node:zlib";
import { DatabaseSync } from "node:sqlite";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const gameId = process.argv[2];
if (!gameId) throw new Error("usage: export_game_snapshot.mjs <game_id>");
const database = new DatabaseSync(process.env.ARC_DATABASE_PATH ?? join(rootDir, "data", "arc2.db"), { readOnly: true });
const row = database.prepare("SELECT payload_gzip FROM source_game_snapshots WHERE game_id = ? ORDER BY snapshot_id DESC LIMIT 1").get(gameId);
if (!row) throw new Error(`No stored snapshot for ${gameId}`);
const outDir = join(rootDir, "data", "probe");
mkdirSync(outDir, { recursive: true });
const outPath = join(outDir, `${gameId}.json`);
writeFileSync(outPath, gunzipSync(Buffer.from(row.payload_gzip)));
console.log(`Wrote ${outPath}`);
