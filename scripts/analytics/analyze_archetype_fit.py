"""Archetype fit: how a player's results and role change next to each partner archetype.

For every (own archetype, partner archetype) cell it compares the possessions a player of the own
archetype plays WITH at least one teammate of the partner archetype against the possessions he
plays WITHOUT one:

  impact  - lineup result beyond the RAPM of the ten players on the floor (cross-fitted: each
            game's residual comes from a players-only RAPM that never saw that game), per 100
            possessions; offense (points scored), defense (points prevented) and net;
  role    - the player's own field-goal attempts, threes, rim attempts and assists per 100
            offensive possessions.

Intervals: 90 %, game bootstrap. Labels: each season's primary archetype from the multi-season
profile (player_archetypes, scope 'profile').

Checks printed and written to the report:
  - how many cells have an interval excluding 0, against the 10 % expected by chance;
  - symmetry: does "A with B" agree with "B with A";
  - agreement of the net impact with the synergy model's pair effects (synergy_pairs), only if synergy_pairs
    was built from the same archetype labels (analytics_inputs); run analyze_synergy.py first;
  - individual level: for each player and partner archetype over his whole career, does the
    with/without difference repeat between odd and even games (impact and role, the role after
    removing the cell average).

Outputs: table archetype_fit, data/archetype_fit.json, data/archetype_fit.html (self-contained
heatmap page).

Usage:
  py scripts/analytics/analyze_archetype_fit.py              # about 10-20 min
  py scripts/analytics/analyze_archetype_fit.py --bootstrap 200 --dry-run
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
import html
import json
from pathlib import Path
import sys
import time

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from analyze_synergy import FOLDS, Base, Ridge, load_labels  # noqa: E402
from common import (DEFAULT_DATABASE_PATH, ROOT_DIR, archetype_labels_sha256, connect, ensure_schema,  # noqa: E402
                    labels_used, load_lineup_players, record_labels_used)

SEED = 20261207
Z90 = 1.645
PLAYER_LAMBDA = 1000
MIN_CELL_POSSESSIONS = 3000          # with and without, for a cell to be reported
MIN_INDIVIDUAL_POSSESSIONS = 300     # with and without in each half, for the individual check
ROLE = ["fga", "fg3a", "rim", "ast"]
METRICS = ["net", "off", "def"] + ROLE
JSON_PATH = ROOT_DIR / "data" / "archetype_fit.json"
HTML_PATH = ROOT_DIR / "data" / "archetype_fit.html"


def log(message: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


def load(connection):
    lineup_players = load_lineup_players(connection)
    parts = dict(connection.execute("SELECT possession_id, COUNT(*) FROM possession_segments GROUP BY possession_id"))
    rows, segment_ids, offense_teams, by_possession = [], [], [], defaultdict(list)
    for segment, game_id, season, home, possession_id, offense, off_lineup, def_lineup, points, first, last in connection.execute(
        """SELECT s.possession_segment_id, p.game_id, g.season_id, g.home_team_id, p.possession_id, p.offense_team_id,
                  s.offense_lineup_id, s.defense_lineup_id, s.points, s.start_action_number, s.end_action_number
           FROM possession_segments s
           JOIN possessions p ON p.possession_id = s.possession_id
           JOIN games g ON g.game_id = p.game_id
           WHERE p.is_garbage_time = 0
           ORDER BY p.game_id, p.possession_id, s.segment_number"""):
        off, dfn = lineup_players.get(off_lineup), lineup_players.get(def_lineup)
        if not off or not dfn:
            continue
        weight = 1.0 / parts[possession_id]
        by_possession[possession_id].append((len(rows), first, last))
        rows.append((game_id, season, int(str(offense) == str(home)), tuple(off), tuple(dfn),
                     100.0 * points / weight, weight))
        segment_ids.append(segment)
        offense_teams.append(offense)
    # the shooter's and passer's own counts per segment row
    role = defaultdict(lambda: np.zeros(len(ROLE)))
    for possession_id, action, player, zone, made, assist_player in connection.execute(
            "SELECT possession_id, action_number, player_id, zone, made, assist_player_id FROM shot_tags"):
        candidates = by_possession.get(possession_id)
        if not candidates:
            continue
        row = next((k for k, a, b in candidates if a is not None and b is not None and a <= action <= b),
                   candidates[-1][0])
        counts = role[(row, player)]
        counts[0] += 1
        counts[1] += zone in ("corner3", "above_break3")
        counts[2] += zone == "rim"
        if made and assist_player:
            role[(row, assist_player)][3] += 1
    return rows, role, offense_teams


def cross_fitted_residuals(base: Base) -> np.ndarray:
    model = Ridge(base)
    residual = np.zeros(len(base.y))
    for f in range(FOLDS):
        beta = model.solve(model.A - model.blocks[f][0], model.b - model.blocks[f][1], PLAYER_LAMBDA, 0)
        mask = base.fold == f
        residual[mask] = base.y[mask] - base.X[mask] @ beta
    return residual


def accumulate(base, rows, role, labels, residual):
    """Per game sums, for every own archetype (all possessions) and every (own, partner) cell (with partner).
    Columns: 0 off residual*w, 1 off w, 2 def residual*w (points prevented), 3 def w, 4.. role counts."""
    archetypes = sorted(set(labels.values()))
    a_index = {a: i for i, a in enumerate(archetypes)}
    n_a, n_g, width = len(archetypes), len(base.unique_games), 4 + len(ROLE)
    total = np.zeros((n_a, n_g, width))
    with_partner = np.zeros((n_a, n_a, n_g, width))
    # career-level individual sums: (player, partner) -> [half][width]; player totals -> [half][width]
    ind_with = defaultdict(lambda: np.zeros((2, width)))
    ind_total = defaultdict(lambda: np.zeros((2, width)))
    ind_own = {}
    zero = np.zeros(len(ROLE))
    for k, (_, season, _, off, dfn, _, w) in enumerate(rows):
        g = base.game_of_row[k]
        half = g % 2
        for lineup, is_offense in ((off, True), (dfn, False)):
            present = [labels.get((p, season)) for p in lineup]
            for i, p in enumerate(lineup):
                own = present[i]
                if own is None:
                    continue
                v = np.zeros(width)
                if is_offense:
                    v[0], v[1] = w * residual[k], w
                    v[4:] = role.get((k, p), zero)
                else:
                    v[2], v[3] = -w * residual[k], w
                oi = a_index[own]
                total[oi, g] += v
                ind_total[p][half] += v
                ind_own[p] = own
                for partner in {present[j] for j in range(len(lineup)) if j != i and present[j] is not None}:
                    with_partner[oi, a_index[partner], g] += v
                    ind_with[(p, partner)][half] += v
    return archetypes, total, with_partner, ind_with, ind_total, ind_own


def rates(s):
    """Metric values from summed columns (last axis): net, off, def per 100; role per 100 offensive possessions."""
    off = s[..., 0] / s[..., 1]
    dfn = s[..., 2] / s[..., 3]
    out = {"off": off, "def": dfn, "net": off + dfn}
    for i, name in enumerate(ROLE):
        out[name] = 100.0 * s[..., 4 + i] / s[..., 1]
    return out


def cell_table(archetypes, total, with_partner, draws, rng):
    n_a, n_g = len(archetypes), total.shape[1]
    counts = np.array([np.bincount(rng.integers(0, n_g, n_g), minlength=n_g) for _ in range(draws)], dtype=float)
    cells = []
    for oi, own in enumerate(archetypes):
        for pi, partner in enumerate(archetypes):
            w_g = with_partner[oi, pi]
            o_g = total[oi] - w_g
            if min(w_g[:, 1].sum(), o_g[:, 1].sum()) < MIN_CELL_POSSESSIONS:
                continue
            with np.errstate(invalid="ignore", divide="ignore"):
                est_w, est_o = rates(w_g.sum(0)), rates(o_g.sum(0))
                boot_w = rates(np.einsum("bg,gc->bc", counts, w_g))
                boot_o = rates(np.einsum("bg,gc->bc", counts, o_g))
            cell = {"own": own, "partner": partner,
                    "possessions_with": float(w_g[:, 1].sum() + w_g[:, 3].sum()),
                    "possessions_without": float(o_g[:, 1].sum() + o_g[:, 3].sum())}
            for m in METRICS:
                diff = float(est_w[m] - est_o[m])
                se = float(np.nanstd(boot_w[m] - boot_o[m], ddof=1))
                cell[m] = diff
                cell[m + "_se"] = se
                cell[m + "_with"] = float(est_w[m])
            cells.append(cell)
    return cells


def individual_check(ind_with, ind_total, ind_own):
    """Career-level split-half reliability of a player's with/without difference per partner archetype."""
    result = {}
    diffs = defaultdict(list)          # metric -> [(own, partner, half0, half1)]
    for (p, partner), v in ind_with.items():
        t = ind_total[p]
        d = []
        for h in (0, 1):
            o = t[h] - v[h]
            if min(v[h][1], o[1], v[h][3], o[3]) < MIN_INDIVIDUAL_POSSESSIONS:
                break
            d.append((rates(v[h]), rates(o)))
        if len(d) != 2:
            continue
        for m in METRICS:
            diffs[m].append((ind_own[p], partner, float(d[0][0][m] - d[0][1][m]), float(d[1][0][m] - d[1][1][m])))
    for m, values in diffs.items():
        x = np.array([v[2] for v in values])
        y = np.array([v[3] for v in values])
        groups = defaultdict(list)
        for v in values:
            groups[(v[0], v[1])].append(v)
        mean = {g: (np.mean([v[2] for v in vs]), np.mean([v[3] for v in vs])) for g, vs in groups.items()}
        keep = [v for v in values if len(groups[(v[0], v[1])]) >= 5]
        xi = np.array([v[2] - mean[(v[0], v[1])][0] for v in keep])
        yi = np.array([v[3] - mean[(v[0], v[1])][1] for v in keep])
        result[m] = {"pairs": len(values), "split_half_r": float(np.corrcoef(x, y)[0, 1]),
                     "individual_part_r": float(np.corrcoef(xi, yi)[0, 1]) if len(keep) > 10 else None}
    return result


def synergy_model_pairs(connection, labels_sha256):
    """Synergy model pair effects {(a, b) sorted: (net, se)} and a status: 'current', 'stale' or 'missing'.
    The effects are only comparable with these cells if synergy_pairs was built from the same archetype labels;
    otherwise (archetypes rebuilt since, or analyze_synergy.py not run yet) return none rather than compare
    against another set of labels."""
    recorded = labels_used(connection, "synergy_pairs")
    if recorded is None or labels_sha256 is None:
        return {}, "missing"
    if recorded != labels_sha256:
        return {}, "stale"
    return {tuple(sorted((a, b))): (net, se) for a, b, net, se in connection.execute(
        "SELECT archetype_a, archetype_b, net_effect, net_se FROM synergy_pairs")}, "current"


def summaries(cells, model):
    out = {"cells": len(cells)}
    for m in METRICS:
        sig = [c for c in cells if abs(c[m]) > Z90 * c[m + "_se"]]
        out[m] = {"interval_excludes_zero": len(sig), "expected_by_chance": 0.10 * len(cells)}
    by_key = {(c["own"], c["partner"]): c for c in cells}
    pairs = [(c, by_key[(c["partner"], c["own"])]) for c in cells
             if c["own"] < c["partner"] and (c["partner"], c["own"]) in by_key]
    if pairs:
        out["symmetry_r_net"] = float(np.corrcoef([a["net"] for a, _ in pairs], [b["net"] for _, b in pairs])[0, 1])
    matched = [(c["net"], model[tuple(sorted((c["own"], c["partner"])))]) for c in cells
               if tuple(sorted((c["own"], c["partner"]))) in model]
    if len(matched) > 10:
        out["model_r_net"] = float(np.corrcoef(*zip(*matched))[0, 1])
        out["model_sign_agreement"] = float(np.mean([np.sign(a) == np.sign(b) for a, b in matched]))
    return out


# ---------------------------------------------------------------- report page

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>ARC - Archetype fit</title>
<style>
.viz-root{--surface-1:#ffffff;--surface-2:#f6f6f6;--text-primary:#191919;--text-secondary:#666666;--grid:#e4e4e4;
  --pos:37,125,224;--neg:236,70,71;--mid:239,239,239;color-scheme:light}
@media (prefers-color-scheme: dark){.viz-root{--surface-1:#191919;--surface-2:#222222;--text-primary:#efefef;
  --text-secondary:#9c9c9c;--grid:#333333;--pos:51,140,237;--neg:235,98,99;--mid:56,56,56;color-scheme:dark}}
body{margin:0;background:var(--surface-1)}
.viz-root{background:var(--surface-1);color:var(--text-primary);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;
  padding:24px;max-width:1280px;margin:0 auto}
h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:28px 0 8px}
p.sub{color:var(--text-secondary);margin:0 0 16px;max-width:860px}
.controls{display:flex;flex-wrap:wrap;gap:6px;margin:12px 0 16px}
.controls button{font:inherit;padding:6px 12px;border-radius:6px;border:1px solid var(--grid);background:var(--surface-2);
  color:var(--text-primary);cursor:pointer}
.controls button[aria-pressed=true]{border-color:var(--text-primary);font-weight:600}
.wrap{overflow-x:auto}
table.heat{border-collapse:separate;border-spacing:2px;font-size:12px}
table.heat th{font-weight:500;color:var(--text-secondary);white-space:nowrap;padding:2px 6px}
table.heat th.col{writing-mode:vertical-rl;transform:rotate(180deg);height:150px;text-align:left;vertical-align:bottom}
table.heat th.row{text-align:right}
table.heat td{width:40px;height:30px;text-align:center;border-radius:4px;font-variant-numeric:tabular-nums;cursor:default}
table.heat td.empty{background:transparent}
table.heat td.weak{opacity:.38}
.legend{display:flex;align-items:center;gap:10px;color:var(--text-secondary);font-size:12px;margin-top:10px;flex-wrap:wrap}
.bar{width:220px;height:10px;border-radius:5px}
#tip{position:fixed;pointer-events:none;background:var(--surface-2);color:var(--text-primary);border:1px solid var(--grid);
  border-radius:6px;padding:8px 10px;font-size:12px;box-shadow:0 2px 10px rgba(0,0,0,.15);display:none;max-width:320px;z-index:10}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin:8px 0}
.card{background:var(--surface-2);border-radius:8px;padding:12px 14px}
.card .k{color:var(--text-secondary);font-size:12px}.card .v{font-size:20px;font-weight:600;margin-top:2px}
table.list{border-collapse:collapse;font-size:13px;width:100%;max-width:900px}
table.list th,table.list td{padding:5px 8px;border-bottom:1px solid var(--grid);text-align:left}
table.list td.n{text-align:right;font-variant-numeric:tabular-nums}
.note{color:var(--text-secondary);font-size:12px;max-width:860px}
</style></head>
<body><div class="viz-root">
<h1>Archetype fit</h1>
<p class="sub">Each cell: how a player of the <b>row</b> archetype does with at least one teammate of the <b>column</b>
archetype on the floor, compared with his possessions without one. Impact = lineup result beyond the RAPM of the ten
players (points per 100 possessions); role = the player's own counts per 100 offensive possessions. Faded cells: the
90 % interval includes 0. Generated __GENERATED__.</p>
<div class="cards" id="cards"></div>
<div class="controls" id="controls" role="group" aria-label="Metric"></div>
<div class="wrap"><table class="heat" id="heat"></table></div>
<div class="legend" id="legend"></div>
<h2>Cells with an interval excluding 0</h2>
<p class="note" id="listnote"></p>
<table class="list" id="list"></table>
<h2>How to read this</h2>
<p class="note">With/without comparisons are noisy and confounded by coaches' lineup choices; one cell in ten is expected
to exclude 0 by chance alone. Use the pattern across cells, and the synergy model (which adjusts for all ten players at
once) for single pairs. The individual check below shows whether a single player's difference with a partner archetype
repeats between odd and even games over his career.</p>
<table class="list" id="ind"></table>
<div id="tip" role="tooltip"></div>
<script>
const DATA = __DATA__;
const LABELS = {net:"Impact: net",off:"Impact: offense",def:"Impact: defense",fga:"Role: shots",fg3a:"Role: threes",
  rim:"Role: rim attempts",ast:"Role: assists",model:"Synergy model (pair)"};
const UNIT = {net:"pts/100",off:"pts/100",def:"pts prevented/100",fga:"per 100 off. poss",fg3a:"per 100 off. poss",
  rim:"per 100 off. poss",ast:"per 100 off. poss",model:"pts/100"};
let metric = "net";
const css = n => getComputedStyle(document.querySelector(".viz-root")).getPropertyValue(n).trim();
function color(v, max){
  const t = Math.max(-1, Math.min(1, v / max)), a = Math.abs(t);
  const mid = css("--mid").split(",").map(Number), end = css(t >= 0 ? "--pos" : "--neg").split(",").map(Number);
  const c = mid.map((m, i) => Math.round(m + (end[i] - m) * Math.pow(a, .8)));
  return `rgb(${c.join(",")})`;
}
function ink(v, max){ return Math.abs(v / max) > .55 ? "#ffffff" : css("--text-primary"); }
const fmt = (v, d=1) => (v > 0 ? "+" : v < 0 ? "\\u2212" : "") + Math.abs(v).toFixed(d);
function value(c, m){ return m === "model" ? c.model : c[m]; }
function sig(c, m){ return m === "model" ? c.model_sig : Math.abs(c[m]) > 1.645 * c[m + "_se"]; }
function render(){
  document.querySelectorAll("#controls button").forEach(b => b.setAttribute("aria-pressed", b.dataset.m === metric));
  const cells = DATA.cells.filter(c => value(c, metric) !== null && value(c, metric) !== undefined);
  const own = DATA.archetypes.filter(a => cells.some(c => c.own === a));
  const partner = DATA.archetypes.filter(a => cells.some(c => c.partner === a));
  const by = {}; cells.forEach(c => by[c.own + "|" + c.partner] = c);
  const vals = cells.map(c => Math.abs(value(c, metric))).sort((a, b) => a - b);
  const max = Math.max(vals[Math.floor(vals.length * .95)] || 1, 1e-6);
  const t = document.getElementById("heat");
  let h = "<thead><tr><th></th>" + partner.map(p => `<th class="col" scope="col">${p}</th>`).join("") + "</tr></thead><tbody>";
  own.forEach(o => {
    h += `<tr><th class="row" scope="row">${o}</th>`;
    partner.forEach(p => {
      const c = by[o + "|" + p];
      if (!c) { h += `<td class="empty"></td>`; return; }
      const v = value(c, metric);
      h += `<td class="${sig(c, metric) ? "" : "weak"}" data-k="${o}|${p}" style="background:${color(v, max)};color:${ink(v, max)}">${fmt(v)}</td>`;
    });
    h += "</tr>";
  });
  t.innerHTML = h + "</tbody>";
  document.getElementById("legend").innerHTML =
    `<span>${fmt(-max)}</span><span class="bar" style="background:linear-gradient(90deg,${color(-max,max)},${color(0,max)},${color(max,max)})"></span>
     <span>${fmt(max)}</span><span>${UNIT[metric]} &middot; row archetype with vs without the column archetype</span>`;
  const list = cells.filter(c => sig(c, metric)).sort((a, b) => value(b, metric) - value(a, metric));
  const chance = metric === "model" ? null : Math.round(DATA.summary.cells * .1);
  document.getElementById("listnote").textContent = `${list.length} of ${cells.length} cells` +
    (chance !== null ? ` (about ${chance} expected by chance).` : ".");
  document.getElementById("list").innerHTML = "<tr><th>Player archetype</th><th>Partner archetype</th><th class='n'>Difference</th><th class='n'>90 % interval</th><th class='n'>Possessions with</th></tr>" +
    list.map(c => {
      const v = value(c, metric), se = metric === "model" ? c.model_se : c[metric + "_se"];
      const ci = se ? `${fmt(v - 1.645 * se)} .. ${fmt(v + 1.645 * se)}` : "";
      return `<tr><td>${c.own}</td><td>${c.partner}</td><td class="n">${fmt(v)}</td><td class="n">${ci}</td><td class="n">${Math.round(c.possessions_with).toLocaleString()}</td></tr>`;
    }).join("");
}
const tip = document.getElementById("tip");
document.getElementById("heat").addEventListener("mousemove", e => {
  const td = e.target.closest("td[data-k]"); if (!td) { tip.style.display = "none"; return; }
  const c = DATA.cells.find(x => x.own + "|" + x.partner === td.dataset.k);
  const row = m => `${LABELS[m]}: <b>${fmt(c[m])}</b> (\\u00b1${(1.645 * c[m + "_se"]).toFixed(1)})`;
  tip.innerHTML = `<b>${c.own}</b> with <b>${c.partner}</b><br>` + ["net","off","def"].map(row).join("<br>") + "<br>" +
    ROLE.map(row).join("<br>") + (c.model !== null ? `<br>Synergy model pair: <b>${fmt(c.model)}</b>` : "") +
    `<br><span style="color:var(--text-secondary)">${Math.round(c.possessions_with).toLocaleString()} possessions with, ${Math.round(c.possessions_without).toLocaleString()} without</span>`;
  tip.style.display = "block";
  const x = Math.min(e.clientX + 14, window.innerWidth - tip.offsetWidth - 8), y = Math.min(e.clientY + 14, window.innerHeight - tip.offsetHeight - 8);
  tip.style.left = x + "px"; tip.style.top = y + "px";
});
document.getElementById("heat").addEventListener("mouseleave", () => tip.style.display = "none");
const ROLE = ["fga","fg3a","rim","ast"];
const metrics = ["net","off","def","fga","fg3a","rim","ast"].concat(DATA.cells.some(c => c.model !== null) ? ["model"] : []);
document.getElementById("controls").innerHTML = metrics.map(m => `<button type="button" data-m="${m}">${LABELS[m]}</button>`).join("");
document.getElementById("controls").addEventListener("click", e => { const b = e.target.closest("button"); if (b) { metric = b.dataset.m; render(); } });
const S = DATA.summary;
const card = (k, v) => `<div class="card"><div class="k">${k}</div><div class="v">${v}</div></div>`;
document.getElementById("cards").innerHTML =
  card("Cells (own \\u00d7 partner)", S.cells) +
  card("Net impact: intervals excluding 0", `${S.net.interval_excludes_zero} <span style="font-size:13px;font-weight:400;color:var(--text-secondary)">vs ~${Math.round(S.net.expected_by_chance)} by chance</span>`) +
  card("Same answer both ways (A with B vs B with A)", S.symmetry_r_net !== undefined ? "r = " + S.symmetry_r_net.toFixed(2) : "-") +
  card("Agreement with synergy model", S.model_r_net !== undefined ? "r = " + S.model_r_net.toFixed(2) : "-");
const I = DATA.individual;
document.getElementById("ind").innerHTML = "<tr><th>Measure</th><th class='n'>Player \\u00d7 partner pairs</th><th class='n'>Odd vs even games, r</th><th class='n'>Player's own part, r</th></tr>" +
  ["net","off","def","fga","fg3a","rim","ast"].filter(m => I[m]).map(m => `<tr><td>${LABELS[m]}</td><td class="n">${I[m].pairs}</td><td class="n">${I[m].split_half_r.toFixed(2)}</td><td class="n">${I[m].individual_part_r === null ? "-" : I[m].individual_part_r.toFixed(2)}</td></tr>`).join("");
render();
</script></div></body></html>
"""


def write_page(path: Path, data: dict) -> None:
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    page = PAGE.replace("__DATA__", payload).replace("__GENERATED__", html.escape(data["generated"]))
    path.write_text(page, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--bootstrap", type=int, default=1000)
    parser.add_argument("--dry-run", action="store_true", help="compute and print; write no table (files still written)")
    args = parser.parse_args()
    started = time.monotonic()
    rng = np.random.default_rng(SEED)
    connection = connect(args.database, read_only=args.dry_run)

    log("loading segments, shots and archetypes")
    rows, role, _ = load(connection)
    labels_sha256 = archetype_labels_sha256(connection)
    labels, _, _ = load_labels(connection)
    base = Base(rows)
    log(f"  {len(rows)} segments, {base.n} players, {len(base.unique_games)} games")
    log("cross-fitted RAPM residuals")
    residual = cross_fitted_residuals(base)
    log("accumulating with / without sums")
    archetypes, total, with_partner, ind_with, ind_total, ind_own = accumulate(base, rows, role, labels, residual)
    log(f"cells with game bootstrap ({args.bootstrap} resamples)")
    cells = cell_table(archetypes, total, with_partner, args.bootstrap, rng)

    model, model_status = synergy_model_pairs(connection, labels_sha256)
    if model_status != "current":
        log(f"  synergy model comparison skipped: synergy_pairs is {model_status} for the current archetype labels "
            "(run analyze_synergy.py, then this script)")
    for c in cells:
        m = model.get(tuple(sorted((c["own"], c["partner"]))))
        c["model"] = None if m is None else m[0]
        c["model_se"] = None if m is None or m[1] is None else m[1]
        c["model_sig"] = bool(m and m[1] and abs(m[0]) > Z90 * m[1])

    summary = summaries(cells, {k: v[0] for k, v in model.items()})
    log("individual check (career, odd vs even games)")
    individual = individual_check(ind_with, ind_total, ind_own)

    log(f"{summary['cells']} cells; intervals excluding 0 (about {0.1 * summary['cells']:.0f} expected by chance):")
    for m in METRICS:
        log(f"  {m:5s} {summary[m]['interval_excludes_zero']}")
    if "symmetry_r_net" in summary:
        log(f"  symmetry, net: A with B vs B with A r = {summary['symmetry_r_net']:+.2f}")
    if "model_r_net" in summary:
        log(f"  agreement with synergy model, net: r = {summary['model_r_net']:+.2f}, "
            f"same sign {100 * summary['model_sign_agreement']:.0f} %")
    log("  individual level (career, odd vs even games): " + ", ".join(
        f"{m} r {v['split_half_r']:+.2f}" + (f" (own part {v['individual_part_r']:+.2f})" if v["individual_part_r"] is not None else "")
        for m, v in individual.items()))
    strongest = sorted((c for c in cells if abs(c["net"]) > Z90 * c["net_se"]), key=lambda c: c["net"])
    for c in strongest[:6] + strongest[-6:]:
        log(f"  {c['own']:24s} with {c['partner']:24s} net {c['net']:+.2f} (+/- {Z90 * c['net_se']:.2f})")

    data = {"generated": datetime.now().isoformat(timespec="minutes"), "archetypes": archetypes, "cells": cells,
            "summary": summary, "individual": individual, "synergy_model": model_status,
            "archetype_labels_sha256": labels_sha256, "settings": {"bootstrap": args.bootstrap,
            "min_cell_possessions": MIN_CELL_POSSESSIONS, "min_individual_possessions": MIN_INDIVIDUAL_POSSESSIONS}}
    JSON_PATH.write_text(json.dumps(data, indent=1), encoding="utf-8")
    write_page(HTML_PATH, data)
    if not args.dry_run:
        ensure_schema(connection, {"archetype_fit", "analytics_inputs"})
        with connection:
            record_labels_used(connection, "archetype_fit", labels_sha256)
            connection.execute("DELETE FROM archetype_fit")
            connection.executemany(
                f"""INSERT INTO archetype_fit (own_archetype, partner_archetype, possessions_with, possessions_without,
                        {", ".join(f"{m}_diff, {m}_se" for m in METRICS)}, model_net)
                    VALUES (?, ?, ?, ?, {", ".join("?, ?" for _ in METRICS)}, ?)""",
                [(c["own"], c["partner"], c["possessions_with"], c["possessions_without"],
                  *[x for m in METRICS for x in (c[m], c[m + "_se"])], c["model"]) for c in cells])
    log(f"written: {JSON_PATH.name}, {HTML_PATH.name}" + ("" if args.dry_run else ", table archetype_fit"))
    log(f"done in {(time.monotonic() - started) / 60:.0f} min")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
