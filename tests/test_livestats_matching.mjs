import assert from "node:assert/strict";
import { test } from "node:test";
import { mappingIssues, matchGamesToSummaries, sameTeam } from "../scripts/core/livestats_matching.mjs";

const game = (id, home, away, scores, gameTime = "2026-11-20 20:30:00") => ({
  providerGameId: id,
  status: "finished",
  gameTime,
  gameDate: gameTime.slice(0, 10),
  home: { name: home[0], code: home[1], score: scores[0] },
  away: { name: away[0], code: away[1], score: scores[1] },
});
const summary = (matchId, home, away, scores, modified = "Fri, 20 Nov 2026 21:30:19 GMT") => ({
  matchId,
  modified,
  home: { name: home[0], shortName: home[0], code: home[1], score: scores[0] },
  away: { name: away[0], shortName: away[0], code: away[1], score: scores[1] },
});

const LIM = ["Hubo Limburg United", "LIM"];
const AAL_SCHEDULE = ["Partena Professional Okapi Aalst", "AAL"];
const AAL_LIVE = ["Okapi Aalst", "AAL"];

test("teams match on code, or on a sponsor-prefixed name when the code differs", () => {
  assert.ok(sameTeam({ name: "Zeeuw & Zeeuw Rotterdam City", code: "RCB" }, { name: "Zeeuw & Zeeuw Rotterdam City", code: "ROT" }));
  assert.ok(sameTeam({ name: "Partena Professional Okapi Aalst", code: "XXX" }, { name: "Okapi Aalst", code: "AAL" }));
  assert.ok(!sameTeam({ name: "CB Liège", code: "LIE" }, { name: "Zorg en Zekerheid Leiden", code: "LEI" }));
});

test("a mapping needs both teams in order, the exact score and a nearby end time", () => {
  const g = game("11387", LIM, AAL_SCHEDULE, [78, 97]);
  assert.deepEqual(mappingIssues(g, summary(2873658, LIM, AAL_LIVE, [78, 97])), []);
  assert.deepEqual(mappingIssues(g, summary(1, AAL_LIVE, LIM, [97, 78])), ["home_team_mismatch", "away_team_mismatch", "score_mismatch"]);
  assert.deepEqual(mappingIssues(g, summary(1, LIM, AAL_LIVE, [78, 96])), ["score_mismatch"]);
  assert.deepEqual(mappingIssues(g, summary(1, LIM, AAL_LIVE, [78, 97], "Mon, 23 Nov 2026 21:30:19 GMT")), ["date_mismatch"]);
});

test("forfeits (official 0-40, played result on LiveStats) are not mapped", () => {
  const g = game("11401", ["CB Liège", "LIE"], ["Zorg en Zekerheid Leiden", "LEI"], [0, 40], "2026-12-04 20:30:00");
  assert.deepEqual(mappingIssues(g, summary(2873674, ["CB Liège", "LIE"], ["Zorg en Zekerheid Leiden", "LEI"], [89, 83], "Fri, 04 Dec 2026 21:21:11 GMT")), ["score_mismatch"]);
});

test("unique fits are matched; shared or missing candidates are reported", () => {
  const a = game("1", LIM, AAL_SCHEDULE, [78, 97]);
  const b = game("2", LIM, AAL_SCHEDULE, [78, 97]); // identical rematch on the same day
  const c = game("3", AAL_SCHEDULE, LIM, [80, 70]);
  const d = game("4", ["CB Liège", "LIE"], ["Brussels Basketball", "BRU"], [70, 71]);
  const s1 = summary(10, LIM, AAL_LIVE, [78, 97]);
  const s2 = summary(11, AAL_LIVE, LIM, [80, 70]);
  const result = matchGamesToSummaries([a, b, c, d], [s1, s2]);
  assert.deepEqual(result.matched.map((m) => [m.game.providerGameId, m.summary.matchId]), [["3", 11]]);
  assert.deepEqual(result.ambiguous.map((m) => m.game.providerGameId), ["1", "2"]);
  assert.deepEqual(result.missing.map((g) => g.providerGameId), ["4"]);
});
