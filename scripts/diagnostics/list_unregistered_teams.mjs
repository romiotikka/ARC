#!/usr/bin/env node
// Read-only: ARC teams that are not linked to the club registry (config/teams.json).
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const database = new DatabaseSync(process.argv[2] ?? process.env.ARC_DATABASE_PATH ?? join(rootDir, "data", "arc2.db"), { readOnly: true });
const rows = database.prepare(`
  SELECT t.team_id, t.canonical_name,
    (SELECT group_concat(alias_name, ' | ') FROM team_aliases a WHERE a.team_id = t.team_id) AS aliases,
    (SELECT group_concat(provider || ':' || external_team_id, ' | ') FROM team_external_ids x WHERE x.team_id = t.team_id) AS external_ids,
    (SELECT count(*) FROM team_games g WHERE g.team_id = t.team_id) AS games
  FROM teams t
  WHERE t.team_id NOT IN (SELECT team_id FROM team_external_ids WHERE provider = 'arc_team_registry')
  ORDER BY t.team_id
`).all();
if (!rows.length) console.log("All teams are linked to config/teams.json.");
for (const row of rows) {
  console.log(`team_id=${row.team_id} name="${row.canonical_name}" games=${row.games}`);
  console.log(`  aliases: ${row.aliases ?? "-"}`);
  console.log(`  external ids: ${row.external_ids ?? "-"}`);
}
