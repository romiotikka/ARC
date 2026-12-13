#!/usr/bin/env node
/**
 * Read-only: player moves between the leagues already in ARC.
 * A move = a player's main league (most games) in season t differs from season t+1,
 * or the player plays in two leagues within one season.
 * Also counts per league how many players arrive from / leave to a league that
 * is NOT in ARC (first/last season seen), to show how much stays outside.
 *
 *   node scripts/diagnostics/league_moves.mjs [--database data/arc2.db] [--min-games 5]
 * Writes data/league_moves.json and prints the tables.
 */
import { writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const args = { database: join(rootDir, "data", "arc2.db"), minGames: 5 };
for (let i = 2; i < process.argv.length; i += 1) {
  if (process.argv[i] === "--database") args.database = process.argv[++i];
  else if (process.argv[i] === "--min-games") args.minGames = Number(process.argv[++i]);
}
const db = new DatabaseSync(args.database, { readOnly: true });
const leagueColumns = db.prepare("PRAGMA table_info(leagues)").all().map((c) => c.name);
const labelColumn = ["league_key", "short_name", "code", "name"].find((c) => leagueColumns.includes(c));
const leagueNames = new Map(db.prepare(`SELECT league_id, ${labelColumn ?? "league_id"} AS k FROM leagues`).all().map((r) => [Number(r.league_id), String(r.k)]));
const rows = db.prepare(`
  SELECT pg.player_id, g.league_id, g.season_id, count(*) AS games
  FROM player_games pg JOIN games g USING (game_id)
  WHERE pg.player_id IS NOT NULL
  GROUP BY pg.player_id, g.league_id, g.season_id
`).all();
const byPlayer = new Map();
for (const r of rows) {
  if (!byPlayer.has(r.player_id)) byPlayer.set(r.player_id, []);
  byPlayer.get(r.player_id).push({ league: Number(r.league_id), season: Number(r.season_id), games: Number(r.games) });
}
const seasonsByLeague = new Map();
for (const r of rows) {
  if (!seasonsByLeague.has(Number(r.league_id))) seasonsByLeague.set(Number(r.league_id), new Set());
  seasonsByLeague.get(Number(r.league_id)).add(Number(r.season_id));
}
const nextSeason = (s) => Number(`${String(s).slice(4)}${Number(String(s).slice(4)) + 1}`);
const pairs = new Map();
const sameSeason = new Map();
const flow = new Map(); // league -> {players, from_outside, to_outside}
const name = (id) => leagueNames.get(id) ?? String(id);
const bump = (map, key) => map.set(key, (map.get(key) ?? 0) + 1);
for (const [, entries] of byPlayer) {
  const qualified = entries.filter((e) => e.games >= args.minGames);
  const bySeason = new Map();
  for (const e of qualified) {
    if (!bySeason.has(e.season)) bySeason.set(e.season, []);
    bySeason.get(e.season).push(e);
  }
  const main = new Map();
  for (const [season, list] of bySeason) {
    list.sort((a, b) => b.games - a.games);
    main.set(season, list[0].league);
    for (let i = 1; i < list.length; i += 1) bump(sameSeason, [name(list[0].league), name(list[i].league)].sort().join(" <-> "));
  }
  for (const [season, league] of main) {
    const stats = flow.get(league) ?? { player_seasons: 0, from_outside: 0, to_outside: 0, from_arc: 0, to_arc: 0 };
    stats.player_seasons += 1;
    const prev = [...main.keys()].find((s) => nextSeason(s) === season);
    const next = main.get(nextSeason(season));
    const leagueSeasons = seasonsByLeague.get(league);
    if (prev === undefined && leagueSeasons.has(season) && [...leagueSeasons].some((s) => nextSeason(s) === season)) stats.from_outside += 1;
    if (next === undefined && leagueSeasons.has(nextSeason(season))) stats.to_outside += 1;
    if (next !== undefined && next !== league) {
      bump(pairs, `${name(league)} -> ${name(next)}`);
      stats.to_arc += 1;
      const target = flow.get(next) ?? { player_seasons: 0, from_outside: 0, to_outside: 0, from_arc: 0, to_arc: 0 };
      target.from_arc += 1;
      flow.set(next, target);
    }
    flow.set(league, stats);
  }
}
const sorted = (m) => [...m.entries()].sort((a, b) => b[1] - a[1]);
console.log(`Players: ${byPlayer.size}  (season counted when a player has >= ${args.minGames} games in it)\n`);
console.log("Moves between consecutive seasons (main league t -> t+1):");
for (const [k, v] of sorted(pairs)) console.log(`  ${String(v).padStart(4)}  ${k}`);
console.log("\nSame season, two leagues:");
for (const [k, v] of sorted(sameSeason)) console.log(`  ${String(v).padStart(4)}  ${k}`);
console.log("\nPer league (player-seasons; arrivals/departures from/to leagues not in ARC, only where ARC has the neighbouring season):");
for (const [league, s] of flow) console.log(`  ${name(league).padEnd(12)} player_seasons=${s.player_seasons} from_outside=${s.from_outside} to_outside=${s.to_outside} from_arc=${s.from_arc} to_arc=${s.to_arc}`);
writeFileSync(join(rootDir, "data", "league_moves.json"), JSON.stringify({ generated_at: new Date().toISOString(), min_games: args.minGames, moves: Object.fromEntries(sorted(pairs)), same_season: Object.fromEntries(sorted(sameSeason)), per_league: Object.fromEntries([...flow].map(([k, v]) => [name(k), v])) }, null, 2));
console.log("\nWrote data/league_moves.json");
