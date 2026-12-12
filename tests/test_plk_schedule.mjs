import assert from "node:assert/strict";
import { test } from "node:test";
import { parseSchedule } from "../scripts/leagues/plk/schedule.mjs";

// plk.pl embeds games as JSON inside escaped JS strings, and repeats them.
const game = (id, season, home, away, finished, local, scores) => JSON.stringify({
  id: String(id), seasonId: String(season),
  league: { id: 2, name: "PGE Polska Liga Koszykówki", shortName: "PGE PLK" },
  round: { id: 1, name: "Runda Zasadnicza" },
  slug: "x-vs-y", homeTeamName: home, guestTeamName: away, isFinished: finished,
  date: "2026-10-03T15:30:00.000Z", dateLocal: local, quarters: ["29:21"],
  resultHome: scores[0], resultGuest: scores[1],
  homeTeam: { id: 4162, name: home, logo: "a{b}c" }, guestTeam: { id: 769, name: away },
});
const escaped = (json) => json.replace(/"/g, "\\\"");
const page = `<script>self.__next_f.push([1,"${escaped(`[${game(223461, 29, "Enea Łaciate Astoria Bydgoszcz", "Zastal Zielona Góra", true, "2026-10-03 17:30", [105, 95])},`
  + `${game(223462, 29, "Euvic GTK Gliwice", "MKS Dąbrowa Górnicza", false, "2026-10-04 17:30", [null, null])},`
  + `${game(200001, 28, "Old Season", "Other", true, "2025-10-04 17:30", [1, 2])}]`)}"])</script>`
  + `<script>self.__next_f.push([1,"${escaped(game(223461, 29, "Enea Łaciate Astoria Bydgoszcz", "Zastal Zielona Góra", true, "2026-10-03 17:30", [105, 95]))}"])</script>`;

test("parses each game of the requested season once, with local time and scores", () => {
  const games = parseSchedule(page, 29);
  assert.equal(games.length, 2);
  const [first, second] = games;
  assert.equal(first.providerGameId, "223461");
  assert.equal(first.gameTime, "2026-10-03 17:30:00");
  assert.equal(first.gameDate, "2026-10-03");
  assert.equal(first.status, "finished");
  assert.deepEqual([first.home.name, first.home.score, first.away.name, first.away.score],
    ["Enea Łaciate Astoria Bydgoszcz", 105, "Zastal Zielona Góra", 95]);
  assert.equal(first.leagueName, "PGE Polska Liga Koszykówki");
  assert.equal(second.status, "scheduled");
  assert.equal(second.home.score, null);
});
