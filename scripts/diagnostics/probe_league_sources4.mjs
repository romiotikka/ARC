#!/usr/bin/env node
// One-off probe, round 4: Genius "hosted" competition pages (public, server rendered). Read-only.
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const outDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "data", "probe", "leagues");
mkdirSync(outDir, { recursive: true });
const hosted = "https://hosted.dcd.shared.geniussports.com";
const targets = [
  ["fin_comp_schedule", `${hosted}/FBAA/en/competition/39346/schedule`],
  ["fin_comp_results", `${hosted}/FBAA/en/competition/39346/results`],
  ["fin_match", `${hosted}/FBAA/en/competition/39346/match/2641398/summary`],
  ["fin_org_root", `${hosted}/FBAA/en/`],
  ["fin_org_competitions", `${hosted}/FBAA/en/competitions`],
  ["bnxt_org_root", `${hosted}/BNXT/en/`],
  ["pol_org_root", `${hosted}/POL/en/`],
  ["pzkosz_org_root", `${hosted}/PZKOSZ/en/`],
];
const headers = { "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36", Accept: "text/html" };
for (const [name, url] of targets) {
  try {
    const response = await fetch(url, { headers, redirect: "follow", signal: AbortSignal.timeout(20000) });
    const body = await response.text();
    writeFileSync(join(outDir, `${name}.html`), body);
    const matches = new Set(body.match(/\/match\/\d{6,8}/g) ?? []);
    const comps = new Set(body.match(/\/competition\/\d{4,6}/g) ?? []);
    const title = (body.match(/<title[^>]*>([^<]*)<\/title>/i)?.[1] ?? "").trim().replace(/\s+/g, " ").slice(0, 50);
    console.log(`${response.status} ${name.padEnd(22)} ${String(body.length).padStart(7)}b matches=${matches.size} competitions=${comps.size} | ${title} | ${response.url}`);
  } catch (error) {
    console.log(`ERR ${name} ${error.cause?.code ?? error.message}`);
  }
}
