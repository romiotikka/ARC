#!/usr/bin/env node
// Read-only: where did the players of a team (by club code) in a season play before?
//   node scripts/diagnostics/roster_history.mjs 20262027 KEI KCB
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const [season, ...codes] = process.argv.slice(2);
if (!season || !codes.length) throw new Error("usage: roster_history.mjs <season_id> <club code> [...]");
const database = new DatabaseSync(process.env.ARC_DATABASE_PATH ?? join(rootDir, "data", "arc2.db"), { readOnly: true });
const players = database.prepare(`
  SELECT pg.player_id, p.canonical_name,
    group_concat(DISTINCT pg.provider_team_id) AS codes, count(*) AS games,
    group_concat(DISTINCT t.canonical_name) AS team_names
  FROM player_games pg JOIN games g USING (game_id) JOIN players p USING (player_id)
  JOIN teams t ON t.team_id = pg.team_id
  WHERE g.season_id = ? AND pg.provider_team_id IN (${codes.map(() => "?").join(",")})
  GROUP BY pg.player_id ORDER BY games DESC
`).all(Number(season), ...codes);
const history = database.prepare(`
  SELECT g.season_id, group_concat(DISTINCT pg.provider_team_id) AS codes, count(*) AS games
  FROM player_games pg JOIN games g USING (game_id)
  WHERE pg.player_id = ? AND g.season_id < ? GROUP BY g.season_id ORDER BY g.season_id DESC LIMIT 2
`);
const summary = new Map();
for (const player of players) {
  const before = history.all(player.player_id, Number(season));
  const last = before[0]?.codes ?? "-";
  summary.set(last, (summary.get(last) ?? 0) + 1);
  console.log(`${player.canonical_name.padEnd(30)} ${season}: ${player.codes} (${player.games} g, ${player.team_names}) | before: ${before.map((row) => `${row.season_id}:${row.codes}`).join(" ") || "-"}`);
}
console.log("\nPrevious club of these players:", Object.fromEntries(summary));
