#!/usr/bin/env node
// One-off probe: does basket.ee expose EstLatBL games and their LiveStats links?
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const outDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "data", "probe");
mkdirSync(outDir, { recursive: true });
const targets = [
  ["ee_estlat_liiga", "https://www.basket.ee/et/estlat-liiga"],
  ["ee_game_2026212105", "https://www.basket.ee/et/ajakava-ja-tulemused?gid=2026212105"],
  ["ee_game_2026212220", "https://www.basket.ee/et/ajakava-ja-tulemused?gid=2026212220"],
  ["ee_results", "https://www.basket.ee/et/ajakava-ja-tulemused?action=results"],
  ["ee_schedule", "https://www.basket.ee/et/ajakava-ja-tulemused?action=schedule"],
  ["ee_tulemused_2026", "https://www.basket.ee/et/tulemused?setSid=2026"],
  ["ee_tulemused_2027", "https://www.basket.ee/et/tulemused?setSid=2027"],
];
const headers = { "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36" };
for (const [name, url] of targets) {
  try {
    const response = await fetch(url, { headers, signal: AbortSignal.timeout(20000) });
    const body = await response.text();
    writeFileSync(join(outDir, `${name}.html`), body);
    const title = (body.match(/<title[^>]*>([^<]*)<\/title>/i)?.[1] ?? "").trim().slice(0, 60);
    const gids = new Set(body.match(/gid=\d{10}/g) ?? []);
    const live = new Set(body.match(/fibalivestats[^"'\s<>]*/g) ?? []);
    const challenge = /turnstile|Turvakontroll/i.test(body) ? " CHALLENGE" : "";
    console.log(`${response.status} ${name.padEnd(20)} ${String(body.length).padStart(7)}b gids=${gids.size} livestats=${live.size}${challenge} | ${title} | ${[...live].slice(0, 2).join(" ")}`);
  } catch (error) {
    console.log(`ERR ${name} ${error.cause?.code ?? error.message}`);
  }
}
