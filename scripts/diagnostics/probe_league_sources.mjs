#!/usr/bin/env node
/**
 * One-off probe for new leagues (Poland PLK, Finland Korisliiga, BNXT):
 * which public pages list games with FIBA LiveStats match ids?
 * Saves responses to data/probe/leagues/ and prints status, title, LiveStats
 * links (u/<ORG>/<id>) and whether a browser check was served. ~20 GET requests.
 */
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const outDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "data", "probe", "leagues");
mkdirSync(outDir, { recursive: true });
const targets = [
  ["pol_plk_home", "https://plk.pl/"],
  ["pol_plk_terminarz", "https://plk.pl/terminarz-i-wyniki"],
  ["pol_plk_mecz", "https://plk.pl/mecz"],
  ["pol_pzkosz_home", "https://rozgrywki.pzkosz.pl/"],
  ["pol_pzkosz_livescore", "https://rozgrywki.pzkosz.pl/livescore.html"],
  ["fin_korisliiga_home", "https://www.korisliiga.fi/"],
  ["fin_basketfi_korisliiga", "https://www.basket.fi/korisliiga/"],
  ["fin_basketfi_ottelut", "https://www.basket.fi/sarjat/"],
  ["fin_tulospalvelu", "https://tulospalvelu.basket.fi/"],
  ["bnxt_home", "https://www.bnxtleague.com/"],
  ["bnxt_games_en", "https://www.bnxtleague.com/en/games/"],
  ["bnxt_calendar_nl", "https://www.bnxtleague.com/nl/kalender/"],
  ["bnxt_results_en", "https://www.bnxtleague.com/en/results/"],
];
const headers = { "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36" };
for (const [name, url] of targets) {
  try {
    const response = await fetch(url, { headers, redirect: "follow", signal: AbortSignal.timeout(20000) });
    const body = await response.text();
    writeFileSync(join(outDir, `${name}.html`), body);
    const title = (body.match(/<title[^>]*>([^<]*)<\/title>/i)?.[1] ?? "").trim().replace(/\s+/g, " ").slice(0, 50);
    const live = new Set((body.match(/livestats[^"'\s<>]*\/u\/[A-Z0-9]+\/\d+/gi) ?? []).map((link) => link.replace(/.*\/u\//, "u/")));
    const matchIds = new Set(body.match(/matchId[=:"\s]+\d{6,8}/gi) ?? []);
    const challenge = /turnstile|cf-challenge|Just a moment|captcha/i.test(body) ? " CHALLENGE" : "";
    const sample = [...live].slice(0, 2).join(" ");
    console.log(`${response.status} ${name.padEnd(24)} ${String(body.length).padStart(7)}b livestats=${live.size} matchId=${matchIds.size}${challenge} | ${title} | ${sample}`);
  } catch (error) {
    console.log(`ERR ${name.padEnd(24)} ${error.cause?.code ?? error.message}`);
  }
}
console.log(`Saved to ${outDir}`);
