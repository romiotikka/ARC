import assert from "node:assert/strict";
import { DatabaseSync } from "node:sqlite";
import { test } from "node:test";

import { correctGameDate } from "../scripts/core/game_dates.mjs";
import { isBrowserCheck, parseBasketEeGamePage } from "../scripts/leagues/estlatbl/game_page.mjs";

// Trimmed from a real basket.ee game page (gid=2025212062): date line and quarter table as served.
const dateLine = (text) => `<div style="text-align:center; font-size:17px;margin-top:20px;margin-bottom:10px">${text}, <a href="javascript:showPlace(25)">Keila Tervisekeskus</a></div>`;
const scoreTable = (home, away) => `<div align="center"><table border="0" cellspacing="0" cellpadding="0" class="basket_table">`
  + `<tr><td>${home[0]}</td>${home[1].map((q) => `<td>${q}</td>`).join("")}<td style="font-weight:bolder">${home[2]}</td></tr>`
  + `<tr><td>${away[0]}</td>${away[1].map((q) => `<td>${q}</td>`).join("")}<td style="font-weight:bolder">${away[2]}</td></tr></table></div>`;
const boxScoreRow = `<table class="basket_table"><tr><th>Nr.</th><th>Mängija</th></tr><tr><td>4</td><td>Player Name</td><td>12</td></tr></table>`;

test("parses date, time, teams and totals, home first", () => {
  const html = `<html>${dateLine("K 08.01.2025 19:30")}${scoreTable(["Keila Coolbet", [24, 18, 19, 16], 77], ["BK Liepaja", [20, 22, 17, 19], 78])}`
    + `${dateLine("K 08.01.2025 19:30")}${boxScoreRow}</html>`;
  const parsed = parseBasketEeGamePage(html);
  assert.deepEqual(parsed.issues, []);
  assert.equal(parsed.gameDate, "2025-01-08");
  assert.equal(parsed.time, "19:30");
  assert.equal(parsed.home.name, "Keila Coolbet");
  assert.equal(parsed.home.total, 77);
  assert.equal(parsed.away.name, "BK Liepaja");
  assert.equal(parsed.away.total, 78);
});

test("overtime periods count towards the total", () => {
  const parsed = parseBasketEeGamePage(dateLine("L 20.01.2024 17:00")
    + scoreTable(["Utilitas Rapla", [20, 20, 20, 20, 6], 86], ["Keila Coolbet", [25, 15, 20, 20, 14], 94]));
  assert.deepEqual(parsed.issues, []);
  assert.equal(parsed.home.periods.length, 5);
});

test("refuses to pick a date when the page shows two different ones", () => {
  const parsed = parseBasketEeGamePage(dateLine("K 18.10.2023 19:30") + dateLine("K 06.12.2023 19:30")
    + scoreTable(["A", [1, 1, 1, 1], 4], ["B", [1, 1, 1, 1], 4]));
  assert.equal(parsed.gameDate, null);
  assert.ok(parsed.issues.includes("conflicting_date_lines"));
});

test("flags a total that does not match its periods, a missing table and an impossible date", () => {
  assert.ok(parseBasketEeGamePage(dateLine("K 08.01.2025 19:30") + scoreTable(["A", [10, 10, 10, 10], 41], ["B", [1, 1, 1, 1], 4]))
    .issues.includes("period_sum_mismatch"));
  assert.ok(parseBasketEeGamePage(dateLine("K 08.01.2025 19:30") + boxScoreRow).issues.includes("no_score_table"));
  const impossible = parseBasketEeGamePage(dateLine("K 31.02.2025 19:30") + scoreTable(["A", [1], 1], ["B", [1], 1]));
  assert.equal(impossible.gameDate, null);
  assert.ok(impossible.issues.includes("invalid_date"));
});

test("detects the browser check page", () => {
  assert.equal(isBrowserCheck("<title>Turvakontroll</title>"), true);
  assert.equal(isBrowserCheck(dateLine("K 08.01.2025 19:30")), false);
});

test("correctGameDate replaces only the date the caller checked", () => {
  const database = new DatabaseSync(":memory:");
  database.exec("CREATE TABLE games (game_id TEXT PRIMARY KEY, game_date TEXT)");
  database.exec("INSERT INTO games VALUES ('g1', '2023-12-06'), ('g2', NULL)");

  assert.equal(correctGameDate(database, "g1", "2023-12-07", "2023-10-18").status, "changed_meanwhile");
  assert.equal(database.prepare("SELECT game_date FROM games WHERE game_id = 'g1'").get().game_date, "2023-12-06");

  assert.deepEqual(correctGameDate(database, "g1", "2023-12-06", "2023-10-18"), { status: "corrected", previousDate: "2023-12-06" });
  assert.equal(database.prepare("SELECT game_date FROM games WHERE game_id = 'g1'").get().game_date, "2023-10-18");
  assert.equal(correctGameDate(database, "g1", "2023-10-18", "2023-10-18").status, "unchanged");

  assert.equal(correctGameDate(database, "g2", null, "2024-01-20").status, "corrected");
  assert.equal(correctGameDate(database, "g1", "2023-10-18", "2023-13-01").status, "invalid_date");
  assert.equal(correctGameDate(database, "nope", null, "2024-01-20").status, "game_not_found");
});
