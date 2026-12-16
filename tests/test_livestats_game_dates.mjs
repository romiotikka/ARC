import assert from "node:assert/strict";
import { test } from "node:test";

import { classifyLastModified, doubleBookedGames, seasonWindow } from "../scripts/import/collect_livestats_game_dates.mjs";

test("Last-Modified after the evening game is that day in league time", () => {
  // Verified real cases: 2021-22 dates collected from the league site.
  assert.deepEqual(classifyLastModified("Fri, 22 Oct 2021 17:46:29 GMT", 20212022, "Europe/Tallinn"), { date: "2021-10-22", hour: 20, issue: null });
  assert.deepEqual(classifyLastModified("Sat, 09 Apr 2022 17:55:13 GMT", 20212022, "Europe/Tallinn"), { date: "2022-04-09", hour: 20, issue: null });
});

test("a late-night finalisation crossing midnight UTC still uses local day", () => {
  assert.equal(classifyLastModified("Fri, 22 Oct 2021 21:30:00 GMT", 20212022, "Europe/Tallinn").date, "2021-10-23");
  assert.equal(classifyLastModified("Fri, 22 Oct 2021 21:30:00 GMT", 20212022, "Europe/Tallinn").issue, "implausible_hour");
});

test("corrections outside the season or at night are not taken as game day", () => {
  assert.equal(classifyLastModified("Mon, 10 Oct 2022 15:00:00 GMT", 20212022, "Europe/Tallinn").issue, "outside_season");
  assert.equal(classifyLastModified("Sat, 23 Oct 2021 03:10:00 GMT", 20212022, "Europe/Tallinn").issue, "implausible_hour");
  assert.equal(classifyLastModified(null, 20212022, "Europe/Tallinn").issue, "no_last_modified");
  assert.deepEqual(seasonWindow(20252026), { from: "2025-08-01", to: "2026-07-31" });
});

test("a team cannot play twice on one day", () => {
  const flagged = doubleBookedGames(
    [{ game_id: "a", home_team_id: 1, away_team_id: 2, date: "2025-10-01" }, { game_id: "b", home_team_id: 3, away_team_id: 4, date: "2025-10-01" }],
    [{ game_id: "c", home_team_id: 2, away_team_id: 5, game_date: "2025-10-01" }],
  );
  assert.deepEqual([...flagged].sort(), ["a", "c"]);
});
