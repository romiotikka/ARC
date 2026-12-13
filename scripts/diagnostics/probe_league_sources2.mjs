#!/usr/bin/env node
// One-off probe, round 2: a PLK game page, basket.fi results tab, BNXT app bundle. Read-only.
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const outDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "data", "probe", "leagues");
mkdirSync(outDir, { recursive: true });
const targets = [
  ["pol_plk_game", "https://plk.pl/mecz/223529/legia-warszawa-vs-enea-laciate-astoria-bydgoszcz"],
  ["pol_plk_game_old", "https://plk.pl/mecz/223518/tasomix-rosiek-stal-ostrow-wielkopolski-vs-amw-arka-gdynia"],
  ["fin_results", "https://basket.fi/sarjat/sarjat/korisliiga/tilastot/?gs_tab=results"],
  ["fin_schedule", "https://basket.fi/sarjat/sarjat/korisliiga/tilastot/?gs_tab=schedule"],
  ["bnxt_app_js", "https://www.bnxtleague.com/js/app.7d12b88e.js"],
];
const headers = { "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36" };
for (const [name, url] of targets) {
  try {
    const response = await fetch(url, { headers, redirect: "follow", signal: AbortSignal.timeout(20000) });
    const body = await response.text();
    writeFileSync(join(outDir, `${name}.txt`), body);
    const live = new Set((body.match(/\/u\/[A-Z0-9]+\/\d{6,8}/g) ?? []));
    console.log(`${response.status} ${name.padEnd(18)} ${String(body.length).padStart(8)}b livestats=${live.size} ${[...live].slice(0, 2).join(" ")}`);
  } catch (error) {
    console.log(`ERR ${name} ${error.cause?.code ?? error.message}`);
  }
}
