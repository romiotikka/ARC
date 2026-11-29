// End-to-end identity pipeline: chronological import, cross-season rule,
// review -> scoped override -> retry, reprocess consistency (audit P0-1),
// one-person-per-game guard (P0-3) and a full rebuild that replays overrides.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const tempDir = mkdtempSync(join(tmpdir(), "arc-e2e-"));
const databasePath = join(tempDir, "arc2.db");
const overridesFile = join(tempDir, "identity_overrides.json");
const env = {
  ...process.env,
  ARC_DATABASE_PATH: databasePath,
  ARC_IDENTITY_PROVIDERS: "",
  ARC_API_SPORTS_MAPPINGS: "",
  ARC_PYTHON: process.env.ARC_PYTHON ?? "python",
};
const S1 = 20232024;
const S2 = 20242025;

function importer(...args) {
  const result = spawnSync(process.execPath, [join(root, "scripts/import/import_livestats_games.mjs"), ...args], { env, encoding: "utf8" });
  if (result.error) throw result.error;
  return result;
}

function roster(players) {
  return Object.fromEntries(players.map(([first, last, jersey], index) => [`p${jersey}`, {
    name: `${first[0]}. ${last}`, scoreboardName: `${first[0]}. ${last}`, firstName: first, familyName: last,
    shirtNumber: String(jersey), playingPosition: "G", starter: index < 5 ? 1 : 0, sPoints: index === 0 ? 1 : 0,
  }]));
}

function addGame(gameId, season, home, away) {
  const [homeCode, homePlayers] = home;
  const [awayCode, awayPlayers] = away;
  const payload = {
    tm: {
      "1": { name: `Team ${homeCode}`, code: homeCode, score: 1, pl: roster(homePlayers) },
      "2": { name: `Team ${awayCode}`, code: awayCode, score: 1, pl: roster(awayPlayers) },
    },
    pbp: [
      { actionNumber: 1, period: 1, periodType: "REGULAR", clock: "10:00:00", actionType: "period", subType: "start", success: 1 },
      { actionNumber: 2, period: 1, periodType: "REGULAR", clock: "09:00:00", tno: "1", pno: `p${homePlayers[0][2]}`, player: `${homePlayers[0][0][0]}. ${homePlayers[0][1]}`, shirtNumber: String(homePlayers[0][2]), actionType: "freethrow", subType: "1of1", success: 1 },
      { actionNumber: 3, period: 1, periodType: "REGULAR", clock: "08:00:00", tno: "2", pno: `p${awayPlayers[0][2]}`, player: `${awayPlayers[0][0][0]}. ${awayPlayers[0][1]}`, shirtNumber: String(awayPlayers[0][2]), actionType: "freethrow", subType: "1of1", success: 1 },
      { actionNumber: 4, period: 1, periodType: "REGULAR", clock: "00:00:00", actionType: "period", subType: "end", success: 1 },
    ],
  };
  const database = new DatabaseSync(databasePath);
  database.prepare("INSERT INTO games (game_id, league_id, season_id, game_date, status) VALUES (?, 1, ?, ?, 'pending')").run(gameId, season, gameId);
  database.prepare("INSERT INTO source_livestats_games (game_id, league_id, season_id, provider_game_id, match_id, json_url) VALUES (?, 1, ?, ?, ?, ?)")
    .run(gameId, season, gameId, `m-${gameId}`, `data:application/json,${encodeURIComponent(JSON.stringify(payload))}`);
  database.close();
}

const filler = (prefix, start) => [1, 2, 3, 4].map((n) => [`${prefix}${n}first`, `${prefix}${n}last`, start + n]);
const ids = (sql, ...params) => {
  const database = new DatabaseSync(databasePath, { readOnly: true });
  try { return database.prepare(sql).all(...params); } finally { database.close(); }
};
const playerIdFor = (gameId, name) => ids(`SELECT pg.player_id FROM player_games pg JOIN players p USING (player_id)
  WHERE pg.game_id = ? AND (p.canonical_name = ? OR (pg.player_name = ? AND pg.team_name = 'Team NEW'))`, gameId, name, `${name[0]}. ${name.split(" ").pop()}`)[0]?.player_id;
const invariants = () => ({ ...ids(`SELECT
  (SELECT COUNT(*) FROM player_games pg JOIN identity_decisions d ON d.identity_decision_id = pg.identity_decision_id
     WHERE pg.player_id IS NOT d.arc_player_id) AS a,
  (SELECT COUNT(*) FROM events e WHERE e.player_id IS NOT NULL AND NOT EXISTS
     (SELECT 1 FROM player_games pg WHERE pg.game_id = e.game_id AND pg.player_id = e.player_id)) AS b,
  (SELECT COUNT(*) FROM (SELECT game_id, player_id FROM player_games WHERE player_id IS NOT NULL GROUP BY 1, 2 HAVING COUNT(*) > 1)) AS c`)[0] });
const writeOverrides = (overrides) => writeFileSync(overridesFile, JSON.stringify({ version: 1, overrides }, null, 2));

try {
  const setup = new DatabaseSync(databasePath);
  setup.exec(readFileSync(join(root, "database/schema.sql"), "utf8"));
  setup.prepare("INSERT INTO leagues (league_id, name) VALUES (1, 'L')").run();
  setup.prepare("INSERT INTO seasons VALUES (?, '23-24', 2023, 2024, CURRENT_TIMESTAMP), (?, '24-25', 2024, 2025, CURRENT_TIMESTAMP)").run(S1, S2);
  setup.close();

  // Season 1 creates the identities; season 2 must recognise them.
  addGame("a-s1", S1, ["TRT", [["Mart", "Tamm", 5], ["Karmo", "Kilk", 7], ...filler("h", 10)]], ["KAL", filler("k", 20).concat([["Ivo", "Ilves", 30]])]);
  addGame("b-s2", S2, ["TRT", [["Mart", "Tamm", 9], ["Karmo", "Kilk", 7], ...filler("h", 10)]], ["PAR", [["Kardo", "Kilk", 12], ...filler("p", 40)]]);
  addGame("c-s2", S2, ["NEW", [["M.", "Tamm", 13], ...filler("n", 50)]], ["KAL", filler("k", 20).concat([["Ivo", "Ilves", 30]])]);
  let run = importer("--all");
  assert.match(run.stdout, /succeeded=2, review=1, failed=0/, run.stdout + run.stderr);

  const mart = playerIdFor("a-s1", "Mart Tamm");
  assert.equal(playerIdFor("b-s2", "Mart Tamm"), mart, "same team, next season, new jersey -> same person");
  assert.notEqual(playerIdFor("b-s2", "Kardo Kilk"), playerIdFor("b-s2", "Karmo Kilk"), "Kardo and Karmo are different people");
  assert.equal(ids("SELECT status FROM games WHERE game_id = 'c-s2'")[0].status, "identity_review_required");
  const staged = JSON.parse(ids("SELECT candidate_json FROM source_import_analytical_candidates WHERE game_id = 'c-s2' ORDER BY candidate_id DESC LIMIT 1")[0].candidate_json);
  const decision = staged.reviews.find((review) => review.reason_code !== "withheld_cascade");
  assert.equal(decision.reason_code, "name_candidate_unconfirmed");
  assert.equal(decision.team_code, "NEW");
  assert.equal(decision.source_name_key, "mtamm");

  // Human decision, scoped to NEW / season 2 / Mart Tamm.
  const sameAs = {
    override_id: "ov-mart", provider: "fiba_livestats", league_id: 1, season_id: S2, team_code: "NEW",
    source_name_key: "mtamm", jersey_number: null, decision: "same_as", target_league_id: 1,
    target_season_id: S1, target_team_code: "TRT", target_name_key: "marttamm", target_jersey_number: null,
    note: null, created_at: "2026-11-29T00:00:00+00:00",
  };
  writeOverrides([sameAs]);
  run = importer("--retry-reviews");
  assert.match(run.stdout, /succeeded=1, review=0, failed=0/, run.stdout + run.stderr);
  assert.equal(playerIdFor("c-s2", "Mart Tamm"), mart);
  assert.deepEqual(invariants(), { a: 0, b: 0, c: 0 });

  // Audit P0-1: change the decision and reprocess. Box score, events,
  // decisions and lineups must all move to the new identity together.
  writeOverrides([{ ...sameAs, decision: "new_player", target_league_id: null, target_season_id: null, target_team_code: null, target_name_key: null }]);
  run = importer("--reprocess-all");
  assert.match(run.stdout, /succeeded=3, review=0, failed=0/, run.stdout + run.stderr);
  const newMart = playerIdFor("c-s2", "Mart Tamm");
  assert.ok(newMart && newMart !== mart);
  assert.equal(playerIdFor("a-s1", "Mart Tamm"), mart);
  assert.equal(ids("SELECT player_id FROM events WHERE game_id = 'c-s2' AND action_number = 2")[0].player_id, newMart);
  assert.equal(ids(`SELECT COUNT(*) AS n FROM lineup_segments s JOIN lineups l USING (lineup_id)
    WHERE s.game_id = 'c-s2' AND ? IN (l.player_1, l.player_2, l.player_3, l.player_4, l.player_5)`, mart)[0].n, 0);
  assert.deepEqual(invariants(), { a: 0, b: 0, c: 0 });

  // Policy 2026-11-29: a unique full name follows a transfer to a new team
  // with a new jersey without any manual decision.
  addGame("t-s2", S2, ["XFR", [["Karmo", "Kilk", 77], ...filler("x", 70)]], ["PAR", [["Kardo", "Kilk", 12], ...filler("p", 40)]]);
  run = importer("--match-id", "m-t-s2");
  assert.match(run.stdout, /succeeded=1, review=0, failed=0/, run.stdout + run.stderr);
  assert.equal(playerIdFor("t-s2", "Karmo Kilk"), playerIdFor("a-s1", "Karmo Kilk"));

  // Audit P0-3: two scopes in one game that point to the same person.
  addGame("d-s2", S2, ["DUP", [["Ivo", "Ilves", 31], ...filler("d", 60)]], ["KAL", filler("k", 20).concat([["Ivo", "Ilves", 30]])]);
  const ivoTarget = { target_league_id: 1, target_season_id: S1, target_team_code: "KAL", target_name_key: "ivoilves", target_jersey_number: null };
  writeOverrides([
    { ...sameAs, decision: "new_player", target_league_id: null, target_season_id: null, target_team_code: null, target_name_key: null },
    { ...sameAs, override_id: "ov-ivo", team_code: "DUP", source_name_key: "ivoilves", ...ivoTarget },
  ]);
  run = importer("--match-id", "m-d-s2");
  assert.match(run.stdout, /succeeded=0, review=1, failed=0/, run.stdout + run.stderr);
  const dupReviews = JSON.parse(ids("SELECT candidate_json FROM source_import_analytical_candidates WHERE game_id = 'd-s2' ORDER BY candidate_id DESC LIMIT 1")[0].candidate_json).reviews;
  assert.equal(dupReviews.filter((review) => review.reason_code === "duplicate_in_game").length, 2);
  assert.equal(ids("SELECT COUNT(*) AS n FROM player_games WHERE game_id = 'd-s2'")[0].n, 0);

  // Full rebuild: sources kept, everything else re-derived, overrides replayed.
  const rebuild = spawnSync(process.execPath, [join(root, "scripts/import/rebuild_arc.mjs"), "--yes", "--source", databasePath, "--target", databasePath], { env, encoding: "utf8" });
  assert.equal(rebuild.status, 0, rebuild.stdout + rebuild.stderr);
  assert.match(rebuild.stdout, /games: eligible=5 imported=4 review=1 failed=0/);
  assert.match(rebuild.stdout, /player_games_vs_decision=0 events_player_not_in_box_score=0 player_twice_in_game=0 lineup_with_duplicate_player=0/);
  assert.match(rebuild.stdout, /Rebuild promoted/);
  assert.equal(ids("SELECT COUNT(*) AS n FROM identity_overrides")[0].n, 2);
  assert.notEqual(playerIdFor("c-s2", "Mart Tamm"), playerIdFor("a-s1", "Mart Tamm"), "new_player decision survives the rebuild");
  assert.equal(playerIdFor("b-s2", "Mart Tamm"), playerIdFor("a-s1", "Mart Tamm"));
  assert.deepEqual(invariants(), { a: 0, b: 0, c: 0 });

  console.log("PASS identity pipeline: cross-season, review overrides, reprocess consistency, game guard, rebuild");
} finally {
  try { rmSync(tempDir, { recursive: true, force: true }); } catch {}
}
