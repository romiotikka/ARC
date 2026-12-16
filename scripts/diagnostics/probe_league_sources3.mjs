#!/usr/bin/env node
// One-off probe, round 3: BNXT sportpress API, Torneopal (Finland) app bundle, a PLK game stats page. Read-only.
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const outDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "data", "probe", "leagues");
mkdirSync(outDir, { recursive: true });
const api = "https://bnxt.sportpress.info/api/v1";
const targets = [
  ["bnxt_server_config", `${api}/server-config`],
  ["bnxt_phase_2027", `${api}/phase/season/2027`],
  ["bnxt_phase_2026", `${api}/phase/season/2026`],
  ["bnxt_phase_2022", `${api}/phase/season/2022`],
  ["bnxt_game_slider", `${api}/schedule/game-slider/1`],
  ["fin_app_js", "https://cdn.torneopal.net/tulospalvelu.basket.fi/assets/index-CN0k_o0l.js"],
  ["pol_plk_game_stats", "https://plk.pl/mecz/223529/legia-warszawa-vs-enea-laciate-astoria-bydgoszcz/akcja-po-akcji"],
];
const headers = { "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36", Accept: "application/json, text/plain, */*", Origin: "https://www.bnxtleague.com", Referer: "https://www.bnxtleague.com/" };
for (const [name, url] of targets) {
  try {
    const response = await fetch(url, { headers, redirect: "follow", signal: AbortSignal.timeout(20000) });
    const body = await response.text();
    writeFileSync(join(outDir, `${name}.txt`), body);
    const genius = (body.match(/genius_id"?\s*:\s*"?\d+/g) ?? []).length;
    console.log(`${response.status} ${name.padEnd(20)} ${String(body.length).padStart(8)}b genius_id=${genius} | ${body.slice(0, 90).replace(/\s+/g, " ")}`);
  } catch (error) {
    console.log(`ERR ${name} ${error.cause?.code ?? error.message}`);
  }
}
