#!/usr/bin/env node
/**
 * One-off probe: which public sources expose EstLatBL LiveStats match IDs?
 * Saves every response to data/probe/ and prints status, page title and how many
 * 7-digit Genius match IDs (and fibalivestats links) each body contains.
 * Read-only; makes ~25 GET requests.
 */
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const outDir = join(rootDir, "data", "probe");
mkdirSync(outDir, { recursive: true });

const KNOWN = "2836380"; // EstLatBL 2025-26 game (Apr 2026)
const targets = [
  // LiveStats webcast pages for a known EstLatBL game under likely org codes
  ...["LBS", "EKL", "ESTLAT", "ESTLATBL", "LEBL"].map((org) => [`webcast_${org}`, `https://fibalivestats.dcd.shared.geniussports.com/u/${org}/${KNOWN}/`]),
  ["webcast_LBS_schedule", `https://fibalivestats.dcd.shared.geniussports.com/u/LBS/${KNOWN}/sc.html`],
  ["webcast_LBS_standings", `https://fibalivestats.dcd.shared.geniussports.com/u/LBS/${KNOWN}/p.html`],
  ["data_json", `https://fibalivestats.dcd.shared.geniussports.com/data/${KNOWN}/data.json`],
  // Genius hosted sites
  ...["LBS", "EKL", "ESTLAT"].map((org) => [`hosted_${org}`, `https://hosted.dcd.shared.geniussports.com/${org}/en/`]),
  ...["lbs", "ekl", "basket", "estlatbl", "lbl"].map((org) => [`web_${org}`, `https://${org}.web.geniussports.com/competitions/`]),
  // Federation / league sites
  ["basket_lv", "https://www.basket.lv/"],
  ["basket_lv_estlat", "https://www.basket.lv/lv/sacensibas/latvijas-igaunijas-basketbola-liga"],
  ["basket_ee", "https://www.basket.ee/"],
  ["estlatbl_home", "https://www.estlatbl.com/"],
  ["estlatbl_en_results", "https://www.estlatbl.com/en/results"],
];

const headers = {
  "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
  Accept: "text/html,application/json;q=0.9,*/*;q=0.8",
};

for (const [name, url] of targets) {
  let line;
  try {
    const response = await fetch(url, { headers, redirect: "follow", signal: AbortSignal.timeout(20000) });
    const body = await response.text();
    const ext = (response.headers.get("content-type") ?? "").includes("json") ? "json" : "html";
    writeFileSync(join(outDir, `${name}.${ext}`), body);
    const title = (body.match(/<title[^>]*>([^<]*)<\/title>/i)?.[1] ?? "").trim().slice(0, 70);
    const ids = new Set(body.match(/\b2[0-9]{6}\b/g) ?? []);
    const liveLinks = (body.match(/fibalivestats[^"'\s<>]*/g) ?? []).length;
    const challenge = /turnstile|cf-challenge|Turvakontroll|Just a moment/i.test(body) ? " CHALLENGE" : "";
    line = `${response.status} ${name.padEnd(22)} ${String(body.length).padStart(8)}b ids=${ids.size} livestats_links=${liveLinks}${challenge} | ${title} | ${response.url}`;
  } catch (error) {
    line = `ERR ${name.padEnd(22)} ${error.cause?.code ?? error.message}`;
  }
  console.log(line);
}
console.log(`Saved responses to ${outDir}`);
