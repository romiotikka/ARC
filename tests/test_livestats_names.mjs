import assert from "node:assert/strict";
import test from "node:test";
import { rosterNames, surnameFits } from "../scripts/core/livestats_names.mjs";

const player = (name, first, last, intlFirst, intlLast) => ({
  scoreboardName: name, name, firstName: first, familyName: last,
  internationalFirstName: intlFirst, internationalFamilyName: intlLast,
});

test("international name is used when it fits the scoreboard", () => {
  assert.deepEqual(rosterNames(player("J. Thomas", "Jamarii", "Johnson-Thomas", "Jamarii", "Johnson-Thomas")),
    { firstName: "Jamarii", lastName: "Johnson-Thomas" });
  assert.deepEqual(rosterNames(player("I. Ter Haar", "Itze", "Ter Haar", "Jitze", "Ter Haar")),
    { firstName: "Jitze", lastName: "Ter Haar" });
});

test("stale international name falls back to the local name", () => {
  assert.deepEqual(rosterNames(player("B. Bijnsdorp", "Bart", "Bijnsdorp", "Bryce", "Smith")),
    { firstName: "Bart", lastName: "Bijnsdorp" });
});

test("both name fields stale: identity comes from the scoreboard alone", () => {
  assert.deepEqual(rosterNames(player("D. Styles", "Hugo", "Giaux", "Hugo", "Giaux")),
    { firstName: null, lastName: null });
});

test("spelling variants and double surnames fit", () => {
  assert.ok(surnameFits("Kayhan", "keyhan"));
  assert.ok(surnameFits("Abdelhousen", "abelshausen"));
  assert.ok(surnameFits("Johnson-Thomas", "thomas"));
  assert.ok(surnameFits("Van der Mars", "vandermars"));
  assert.ok(surnameFits("Maluska", "malekusa"));
  assert.ok(surnameFits("Buijs", "buys"));
  assert.ok(!surnameFits("Toro Barea", "dukan"));
  assert.ok(!surnameFits("Saulius", "vianen"));
  assert.ok(!surnameFits("Baeyens", "vanderlinden"));
});

test("swapped first/last fields still fit the scoreboard", () => {
  assert.deepEqual(rosterNames(player("S. Grigas", "Grigas", "Saulius", "Grigas", "Saulius")),
    { firstName: "Grigas", lastName: "Saulius" });
});
