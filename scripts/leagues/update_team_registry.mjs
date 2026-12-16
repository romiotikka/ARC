#!/usr/bin/env node
// Add clubs and team-name spellings seen in a league's mapped LiveStats games
// to config/teams.json, using the LiveStats id index (home team name + code).
// A name joins the club with the same code, or the club already holding that
// name; otherwise a new club is added. Review the diff: merging two clubs
// (a renamed club with a new code) is a manual edit.
//
//   node scripts/leagues/update_team_registry.mjs --league 2 --league 3

import { readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";
import { livestatsIndexPath } from "../core/livestats_index.mjs";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const registryPath = join(rootDir, "config", "teams.json");
const leagues = [];
for (let index = 2; index < process.argv.length; index += 1) {
  if (process.argv[index] === "--league") leagues.push(process.argv[++index]);
  else throw new Error(`Unknown argument ${process.argv[index]}`);
}
if (!leagues.length) throw new Error("--league <ARC league id> is required");

const fold = (s) => String(s ?? "").replace(/[łŁ]/g, "l").normalize("NFKD").replace(/[̀-ͯ]/g, "").toLowerCase();
const nameKey = (s) => fold(s).replace(/[^a-z0-9]+/g, "");
const slug = (s) => fold(s).replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
const plain = (n) => (typeof n === "string" ? n : n.name);

const arc = new DatabaseSync(process.env.ARC_DATABASE_PATH ?? join(rootDir, "data", "arc2.db"), { readOnly: true });
const index = new DatabaseSync(livestatsIndexPath, { readOnly: true });
const registry = JSON.parse(readFileSync(registryPath, "utf8"));

for (const leagueId of leagues) {
  const clubs = (registry.leagues[leagueId] ??= []);
  const get = index.prepare("SELECT home_name, home_code FROM livestats_index WHERE match_id = ?");
  const byCode = new Map();
  for (const { match_id: id } of arc.prepare("SELECT match_id FROM source_livestats_games WHERE league_id = ?").all(Number(leagueId))) {
    const row = get.get(Number(id));
    if (!row?.home_code || !row.home_name) continue;
    const names = byCode.get(row.home_code) ?? new Map();
    names.set(row.home_name, (names.get(row.home_name) ?? 0) + 1);
    byCode.set(row.home_code, names);
  }
  let added = 0;
  let namesAdded = 0;
  for (const [code, names] of byCode) {
    const all = [...names.keys()];
    let club = clubs.find((c) => c.code === code)
      ?? clubs.find((c) => [c.name, ...c.names.map(plain)].some((n) => all.some((a) => nameKey(a) === nameKey(n))));
    if (!club) {
      const top = [...names].sort((a, b) => b[1] - a[1])[0][0];
      club = { key: slug(top), name: top, code, names: [] };
      clubs.push(club);
      added += 1;
      console.log(`league ${leagueId}: new club ${code} ${top}`);
    }
    for (const name of all) {
      if (!club.names.some((n) => nameKey(plain(n)) === nameKey(name))) {
        club.names.push(name);
        namesAdded += 1;
      }
    }
  }
  console.log(`league ${leagueId}: ${byCode.size} codes seen, ${added} club(s) added, ${namesAdded} name(s) added, ${clubs.length} clubs`);
}
writeFileSync(registryPath, `${JSON.stringify(registry, null, 2)}\n`);
