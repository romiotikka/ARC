"""Synergy by part of the game: archetype pairs, a player's own partner record, and a backtest.

Parts (per 100 possessions of the lineup on offense): points, FGA, 3PA, rim attempts, FTA,
turnovers, offensive rebounds, assisted made field goals. Each part is counted in the possession
segment where it happened (action number inside the segment's range; possessions whose counts do
not add up to the possessions table fall back to an even split over their segments).

1. Archetype pairs (descriptive, labels as of each season):
       part = season intercept + home + sum(offense RAPM of the 5 attackers for this part)
              + sum(defense RAPM of the 5 defenders) + offense pair effects + defense pair effects
   One ridge per part; the player penalty is chosen per part by 5-fold game CV, the pair penalty
   by the backtest (step 3: the one that predicted the next season best), because same-season CV
   leaks and picks pair penalties that are too small. The design is the same for every part, so
   each fold's normal equations are built once. Pair effect = what the pair adds to
   the part beyond the players' own values. side 'off' = the pair's own offense; side 'def' = the
   opponent's offense against the pair (positive = the opponent gets MORE of that part).
   Intervals: 90 %, grouped jackknife over 20 game groups. -> table synergy_pair_parts.

2. Player x partner archetype (descriptive): out-of-fold residuals of the players-only model
   (what the lineup did beyond the ten players' own values), with vs without a teammate of the
   partner archetype on the floor, over the player's career. Raw differences are shrunk towards
   the type average (own archetype x partner archetype) by tau^2 / (tau^2 + se^2), tau^2 estimated
   from the spread across players. Reliability: odd vs even games, correlation of the player's own
   part (type average removed). -> table synergy_player_partner_parts.

3. Backtest (the honest test): for every season t, train on seasons <= t, predict season t+1 with
   archetype labels from seasons <= t only. Players-only vs players + pairs, per part, on all
   lineups, on lineups with a NEW combination (two teammates who never shared the floor up to t,
   both labelled), and on lineups where at least 8 of 10 players have a label. Each model gets its
   own offset on the test season. The pair penalty for each season pair is the one that did best
   on the other season pairs (nested), so the gain is not tuned on its own test. The player
   penalties come from step 1's CV over all seasons (a small leak shared by both models).
   90 % intervals from a game bootstrap.

Report: data/synergy_parts_report.json.

Usage:
  py scripts/analytics/analyze_synergy_parts.py                 # about 30-60 min
  py scripts/analytics/analyze_synergy_parts.py --quick --league 1 --dry-run
"""

from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime
from itertools import combinations
import json
from pathlib import Path
import sys
import time

import numpy as np
from scipy import sparse
from scipy.linalg import cho_factor, cho_solve
from scipy.stats import t as student_t

sys.path.insert(0, str(Path(__file__).resolve().parent))
from analyze_synergy import FOLDS, Base, load_labels  # noqa: E402
from common import (DEFAULT_DATABASE_PATH, ROOT_DIR, archetype_labels_sha256, connect, ensure_schema,  # noqa: E402
                    load_lineup_players, record_labels_used)

PARTS = ["points", "fga", "fg3a", "rim", "fta", "tov", "oreb", "ast"]
CHECKED = {"fga": "fga", "fg3a": "fg3a", "fta": "fta", "tov": "turnovers", "oreb": "oreb"}
PLAYER_LAMBDAS = [500, 1000, 2000, 4000, 8000]
PAIR_LAMBDAS = [5000, 20000, 80000, 320000]
JACKKNIFE_GROUPS = 20
SEED = 20261214
MIN_PAIR_POSSESSIONS = 1000
MIN_PARTNER_POSSESSIONS = 100
RELIABILITY_MIN_POSSESSIONS = 300
REPORT_PATH = ROOT_DIR / "data" / "synergy_parts_report.json"


def log(message: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


# ---------------------------------------------------------------- loading

def segment_for(action: int, segments: list[tuple[int, int, int]]) -> int:
    """Row index of the segment (start, end, row) containing *action*; the last one on ties, else the last."""
    hit = None
    for start, end, row in segments:
        if start <= action <= end:
            hit = row
    return hit if hit is not None else segments[-1][2]


def load(connection, lineup_players, league: int | None):
    parts = dict(connection.execute("SELECT possession_id, COUNT(*) FROM possession_segments GROUP BY possession_id"))
    where = "" if league is None else f"AND g.league_id = {int(league)}"
    rows, counts, seg_of_poss, poss_info = [], [], defaultdict(list), {}
    by_game = defaultdict(list)
    for (possession_id, game_id, season, home, offense, off_lineup, def_lineup, points, s_start, s_end,
         p_start, p_end, p_type, fga, fg3a, fta, oreb, tov) in connection.execute(
        f"""SELECT p.possession_id, p.game_id, g.season_id, g.home_team_id, p.offense_team_id,
                  s.offense_lineup_id, s.defense_lineup_id, s.points, s.start_action_number, s.end_action_number,
                  p.start_action_number, p.end_action_number, p.start_type, p.fga, p.fg3a, p.fta, p.oreb, p.turnovers
           FROM possession_segments s
           JOIN possessions p ON p.possession_id = s.possession_id
           JOIN games g ON g.game_id = p.game_id
           WHERE p.is_garbage_time = 0 {where}
           ORDER BY p.game_id, p.possession_id, s.segment_number"""):
        off, dfn = lineup_players.get(off_lineup), lineup_players.get(def_lineup)
        if not off or not dfn:
            continue
        weight = 1.0 / parts[possession_id]
        k = len(rows)
        rows.append((game_id, season, int(str(offense) == str(home)), tuple(off), tuple(dfn), 100.0 * points / weight, weight))
        c = np.zeros(len(PARTS))
        c[0] = points
        counts.append(c)
        seg_of_poss[possession_id].append((int(s_start or 0), int(s_end or 0), k))
        if possession_id not in poss_info:
            poss_info[possession_id] = {"offense": str(offense), "start": int(p_start or 0), "type": p_type,
                                        "expected": {"fga": fga, "fg3a": fg3a, "fta": fta, "oreb": oreb, "tov": tov}}
            by_game[game_id].append((int(p_start or 0), int(p_end or 0), possession_id))
    counts = np.array(counts)
    index = {name: i for i, name in enumerate(PARTS)}

    shots = 0
    for possession_id, action, team, shot_type, zone, made, assisted in connection.execute(
            "SELECT possession_id, action_number, team_id, shot_type, zone, made, is_assisted FROM shot_tags "
            "WHERE possession_id IS NOT NULL"):
        segments = seg_of_poss.get(possession_id)
        if not segments or str(team) != poss_info[possession_id]["offense"]:
            continue
        row = segment_for(int(action), segments)
        counts[row, index["fga"]] += 1
        if shot_type == "3pt":
            counts[row, index["fg3a"]] += 1
        if zone == "rim":
            counts[row, index["rim"]] += 1
        if made and assisted:
            counts[row, index["ast"]] += 1
        shots += 1

    for game_id in by_game:
        by_game[game_id].sort()
    starts = {g: [p[0] for p in v] for g, v in by_game.items()}
    kinds = {"freethrow": "fta", "turnover": "tov", "rebound": "oreb"}
    for game_id, action, team, event_type in connection.execute(
            "SELECT game_id, action_number, team_id, event_type FROM events "
            "WHERE event_type IN ('freethrow', 'turnover', 'rebound') AND team_id IS NOT NULL"):
        if game_id not in by_game:
            continue
        action = int(action)
        candidates = by_game[game_id]
        i = bisect_right(starts[game_id], action)
        chosen = None
        for start, end, possession_id in candidates[max(0, i - 3): i + 1]:
            info = poss_info[possession_id]
            if start <= action <= end and info["offense"] == str(team):
                chosen = possession_id
        if chosen is None:
            continue
        info = poss_info[chosen]
        if event_type == "rebound" and action == info["start"] and info["type"] == "def_rebound":
            continue
        counts[segment_for(action, seg_of_poss[chosen]), index[kinds[event_type]]] += 1

    # possessions whose assigned counts disagree with the possessions table: even split
    mismatch = {part: 0 for part in CHECKED}
    for possession_id, segments in seg_of_poss.items():
        rows_of = [r for _, _, r in segments]
        expected = poss_info[possession_id]["expected"]
        for part in CHECKED:
            j = index[part]
            target = float(expected[part] or 0)
            if abs(counts[rows_of, j].sum() - target) > 1e-9:
                mismatch[part] += 1
                counts[rows_of, j] = target / len(rows_of)
    n_poss = len(seg_of_poss)
    checks = {"possessions": n_poss, "segments": len(rows), "shots_assigned": shots,
              "mismatch_share": {p: mismatch[p] / max(n_poss, 1) for p in CHECKED}}
    weights = np.array([r[6] for r in rows])
    Y = 100.0 * counts / weights[:, None]
    return rows, Y, checks


# ---------------------------------------------------------------- design

def pair_columns(base: Base, label_of, names=None):
    """Offense and defense archetype-pair indicator columns; label_of(row_index, player) -> label or None."""
    sets = []
    for k, r in enumerate(base.rows):
        sides = []
        for lineup in (r[3], r[4]):
            labels = sorted(l for l in (label_of(k, p) for p in lineup) if l)
            sides.append({f"{a} + {b}" for a, b in combinations(labels, 2)})
        sets.append(sides)
    if names is None:
        names = sorted({q for a, b in sets for q in a | b})
    index = {q: i for i, q in enumerate(names)}
    m = len(names)
    ri, ci = [], []
    for k, (off_pairs, def_pairs) in enumerate(sets):
        for q in off_pairs:
            if q in index:
                ri.append(k)
                ci.append(index[q])
        for q in def_pairs:
            if q in index:
                ri.append(k)
                ci.append(m + index[q])
    return sparse.csr_matrix((np.ones(len(ci)), (ri, ci)), shape=(len(base.rows), 2 * m)), names


def normal_equations(X, w, Y, mask=None):
    if mask is not None:
        X, w, Y = X[mask], w[mask], Y[mask]
    A = (X.T @ sparse.diags(w) @ X).toarray()
    B = np.asarray(X.T @ (w[:, None] * Y))
    return A, B


def penalty_vector(base: Base, size: int, lam_player: float, lam_pair: float) -> np.ndarray:
    pen = np.full(size, 1e-6)
    pen[: 2 * base.n] = lam_player
    pen[base.size:] = lam_pair
    return pen


def solve(A, B, pen):
    return cho_solve(cho_factor(A + np.diag(pen), lower=True, check_finite=False), B, check_finite=False)


def weighted_mse(w, err):
    return err.sum(axis=0) / w.sum()


def bootstrap_gain(game_of_row, w, err_a, err_b, draws, rng):
    """90 % interval of MSE_a - MSE_b by resampling whole games (one column)."""
    ga = np.bincount(game_of_row, weights=err_a)
    gb = np.bincount(game_of_row, weights=err_b)
    gw = np.bincount(game_of_row, weights=w)
    keep = gw > 0
    ga, gb, gw = ga[keep], gb[keep], gw[keep]
    n = len(ga)
    values = []
    for _ in range(draws):
        c = np.bincount(rng.integers(0, n, n), minlength=n)
        values.append(((ga - gb) * c).sum() / (gw * c).sum())
    return float(np.percentile(values, 5)), float(np.percentile(values, 95))


# ---------------------------------------------------------------- step 1: CV and pair effects

def cross_validate(base, X, Y, quick):
    """Per part: best players-only lambda, best (player, pair) lambdas, OOF errors and OOF players-only predictions."""
    lam_players = [1000, 4000] if quick else PLAYER_LAMBDAS
    lam_pairs = [20000, 320000] if quick else PAIR_LAMBDAS
    s, size = base.size, X.shape[1]
    blocks = [normal_equations(X, base.w, Y, base.fold == f) for f in range(FOLDS)]
    A = sum(b[0] for b in blocks)
    B = sum(b[1] for b in blocks)
    n_rows, K = Y.shape
    # keep only the best column per part (full error matrices per grid point would need GBs)
    best0 = np.full(K, np.inf)
    oof_err0, oof_pred0 = np.zeros((n_rows, K)), np.zeros((n_rows, K))
    lp0_of = [None] * K
    for lp in lam_players:
        err = np.zeros((n_rows, K))
        pred = np.zeros((n_rows, K))
        for f in range(FOLDS):
            Af, Bf = A[:s, :s] - blocks[f][0][:s, :s], B[:s] - blocks[f][1][:s]
            beta = solve(Af, Bf, penalty_vector(base, s, lp, 0))
            mask = base.fold == f
            pred[mask] = base.X[mask] @ beta
            err[mask] = base.w[mask, None] * (Y[mask] - pred[mask]) ** 2
        totals = err.sum(axis=0)
        for k in np.flatnonzero(totals < best0):
            best0[k], lp0_of[k] = totals[k], lp
            oof_err0[:, k], oof_pred0[:, k] = err[:, k], pred[:, k]
        log(f"  players only, lambda {lp}: CV MSE " + ", ".join(f"{p} {v:.1f}" for p, v in zip(PARTS, weighted_mse(base.w, err))))
    best1 = np.full(K, np.inf)
    oof_err1 = np.zeros((n_rows, K))
    lam1_of = [None] * K
    for lp in lam_players:
        for lq in lam_pairs:
            err = np.zeros((n_rows, K))
            for f in range(FOLDS):
                beta = solve(A - blocks[f][0], B - blocks[f][1], penalty_vector(base, size, lp, lq))
                mask = base.fold == f
                err[mask] = base.w[mask, None] * (Y[mask] - X[mask] @ beta) ** 2
            totals = err.sum(axis=0)
            for k in np.flatnonzero(totals < best1):
                best1[k], lam1_of[k] = totals[k], (lp, lq)
                oof_err1[:, k] = err[:, k]
            log(f"  pairs, lambdas {lp}/{lq}: CV MSE " + ", ".join(f"{p} {v:.1f}" for p, v in zip(PARTS, weighted_mse(base.w, err))))
    choice = {part: {"lp0": lp0_of[k], "lp1": lam1_of[k][0], "lq1": lam1_of[k][1]} for k, part in enumerate(PARTS)}
    del blocks
    return A, B, choice, oof_err0, oof_err1, oof_pred0


def pair_effects(base, X, Y, A, B, choice, names, jackknife_groups, rng):
    m = len(names)
    s = base.size
    by_lambda = defaultdict(list)
    for k, part in enumerate(PARTS):
        by_lambda[(choice[part]["lp1"], choice[part]["lq1"])].append(k)
    K = len(PARTS)
    full = np.zeros((2 * m, K))
    for (lp, lq), ks in by_lambda.items():
        full[:, ks] = solve(A, B[:, ks], penalty_vector(base, X.shape[1], lp, lq))[s:]
    order = rng.permutation(len(base.unique_games))
    group_of_game = np.empty(len(order), dtype=int)
    group_of_game[order] = np.arange(len(order)) % jackknife_groups
    group = group_of_game[base.game_of_row]
    draws = np.zeros((jackknife_groups, 2 * m, K))
    started = time.monotonic()
    for g in range(jackknife_groups):
        Ag, Bg = normal_equations(X, base.w, Y, group == g)
        for (lp, lq), ks in by_lambda.items():
            draws[g][:, ks] = solve(A - Ag, B[:, ks] - Bg[:, ks], penalty_vector(base, X.shape[1], lp, lq))[s:]
        eta = (time.monotonic() - started) / (g + 1) * (jackknife_groups - g - 1)
        log(f"  jackknife {g + 1}/{jackknife_groups} (about {eta / 60:.0f} min left)")
    G = jackknife_groups
    se = np.sqrt((G - 1) / G * ((draws - draws.mean(axis=0)) ** 2).sum(axis=0))
    return full, se, float(student_t.ppf(0.95, G - 1))


# ---------------------------------------------------------------- step 2: player x partner archetype

def partner_sums(base, labels_of_row, residuals, row_mask):
    """Sums of w, w*r, w*r^2 and row counts with / on floor, keyed (player, partner archetype, side)."""
    K = residuals.shape[1]
    keys, key_index = [], {}
    players = base.players
    pidx = base.player_index
    ri_w, ci_w, ri_on, ci_on = [], [], [], []
    for k, r in enumerate(base.rows):
        if not row_mask[k]:
            continue
        for side_no, lineup in enumerate((r[3], r[4])):
            labels = {p: labels_of_row(k, p) for p in lineup}
            for p in lineup:
                ri_on.append(k)
                ci_on.append(side_no * len(players) + pidx[p])
                partners = {labels[q] for q in lineup if q != p and labels[q]}
                for a in partners:
                    key = (p, a, side_no)
                    col = key_index.get(key)
                    if col is None:
                        col = key_index[key] = len(keys)
                        keys.append(key)
                    ri_w.append(k)
                    ci_w.append(col)
    n = len(base.rows)
    M_with = sparse.csr_matrix((np.ones(len(ci_w)), (ri_w, ci_w)), shape=(n, len(keys)))
    M_on = sparse.csr_matrix((np.ones(len(ci_on)), (ri_on, ci_on)), shape=(n, 2 * len(players)))
    w = base.w
    stats = {}
    for name, M in (("with", M_with), ("on", M_on)):
        stats[name] = {
            "w": np.asarray(M.T @ w).ravel(),
            "wr": np.asarray(M.T @ (w[:, None] * residuals)),
            "wr2": np.asarray(M.T @ (w[:, None] * residuals ** 2)),
            "n": np.asarray(M.T @ np.ones(n)).ravel(),
        }
    on_col = np.array([side * len(players) + pidx[p] for p, _, side in keys], dtype=int)
    result = {}
    for part in ("w", "wr", "wr2", "n"):
        with_v = stats["with"][part]
        without_v = stats["on"][part][on_col] - with_v
        result[part] = (with_v, without_v)
    return keys, result


def mean_and_se(w, wr, wr2, n):
    w_safe = np.maximum(w, 1e-12)[:, None] if wr.ndim == 2 else np.maximum(w, 1e-12)
    mean = wr / w_safe
    sigma2 = np.maximum(wr2 - wr ** 2 / w_safe, 0) / np.maximum(n, 1)[:, None]
    return mean, sigma2 / w_safe


def player_partner_table(base, labels_of_row, own_label, residuals):
    all_rows = np.ones(len(base.rows), dtype=bool)
    keys, sums = partner_sums(base, labels_of_row, residuals, all_rows)
    (w_with, w_without) = sums["w"]
    m_with, v_with = mean_and_se(w_with, sums["wr"][0], sums["wr2"][0], sums["n"][0])
    m_without, v_without = mean_and_se(w_without, sums["wr"][1], sums["wr2"][1], sums["n"][1])
    raw = m_with - m_without
    se2 = v_with + v_without
    ok = (w_with >= MIN_PARTNER_POSSESSIONS) & (w_without >= MIN_PARTNER_POSSESSIONS)
    cells = defaultdict(list)
    for j, (p, a, side) in enumerate(keys):
        if ok[j]:
            cells[(own_label.get(p), a, side)].append(j)
    type_avg = np.zeros_like(raw)
    for (_, _, _), js in cells.items():
        js = np.array(js)
        weights = w_with[js] * w_without[js] / (w_with[js] + w_without[js])
        type_avg[js] = (weights[:, None] * raw[js]).sum(axis=0) / weights.sum()
    deviation = raw - type_avg
    tau2 = np.maximum(np.nanmean(deviation[ok] ** 2, axis=0) - np.nanmean(se2[ok], axis=0), 1e-9)
    weight = tau2 / (tau2 + se2)
    estimate = type_avg + weight * deviation
    return keys, ok, raw, np.sqrt(se2), type_avg, estimate, weight, w_with, w_without, tau2


def reliability(base, labels_of_row, own_label, residuals):
    """Odd vs even games: correlation of each player's own part (type average removed)."""
    parity = base.game_of_row % 2
    halves = []
    for h in (0, 1):
        keys, sums = partner_sums(base, labels_of_row, residuals, parity == h)
        m_with, _ = mean_and_se(sums["w"][0], sums["wr"][0], sums["wr2"][0], sums["n"][0])
        m_without, _ = mean_and_se(sums["w"][1], sums["wr"][1], sums["wr2"][1], sums["n"][1])
        enough = (sums["w"][0] >= RELIABILITY_MIN_POSSESSIONS) & (sums["w"][1] >= RELIABILITY_MIN_POSSESSIONS)
        raw = m_with - m_without
        cells = defaultdict(list)
        for j, (p, a, side) in enumerate(keys):
            if enough[j]:
                cells[(own_label.get(p), a, side)].append(j)
        dev = np.full_like(raw, np.nan)
        for js in cells.values():
            js = np.array(js)
            dev[js] = raw[js] - raw[js].mean(axis=0)
        halves.append({key: (raw[j], dev[j]) for j, key in enumerate(keys) if enough[j]})
    common = sorted(set(halves[0]) & set(halves[1]))
    out = {"pairs": len(common)}
    for side_no, side in ((0, "off"), (1, "def")):
        sel = [k for k in common if k[2] == side_no]
        if len(sel) < 20:
            continue
        a_raw = np.array([halves[0][k][0] for k in sel]); b_raw = np.array([halves[1][k][0] for k in sel])
        a_dev = np.array([halves[0][k][1] for k in sel]); b_dev = np.array([halves[1][k][1] for k in sel])
        out[side] = {"n": len(sel), "r_raw": {p: float(np.corrcoef(a_raw[:, i], b_raw[:, i])[0, 1]) for i, p in enumerate(PARTS)},
                     "r_own": {p: float(np.corrcoef(a_dev[:, i], b_dev[:, i])[0, 1]) for i, p in enumerate(PARTS)}}
    return out


# ---------------------------------------------------------------- step 3: backtest

def backtest(base, Y, current, prior, choice, draws, rng, lam_pairs):
    seasons = sorted(set(base.row_season.tolist()))
    K = len(PARTS)
    s = base.size
    transitions = []                       # per season pair: games, w, e0, {lambda: e}, subset masks
    per_transition = []
    for t, target in zip(seasons, seasons[1:]):
        train = base.row_season <= t
        test = base.row_season == target

        def label_of(k, p, _t=t, _target=target):
            season = base.rows[k][1]
            if season <= _t:
                return current.get((p, season))
            if season == _target:
                return prior.get((p, _target))
            return None

        P, names = pair_columns(base, label_of)
        X = sparse.hstack([base.X, P]).tocsr()
        A, B = normal_equations(X, base.w, Y, train)
        pred0 = np.zeros((int(test.sum()), K))
        grid = {lq: np.zeros_like(pred0) for lq in lam_pairs}
        Xt = X[test]
        for k, part in enumerate(PARTS):
            c = choice[part]
            beta0 = solve(A[:s, :s], B[:s, k], penalty_vector(base, s, c["lp0"], 0))
            pred0[:, k] = base.X[test] @ beta0
            for lq in lam_pairs:
                grid[lq][:, k] = Xt @ solve(A, B[:, k], penalty_vector(base, X.shape[1], c["lp1"], lq))
        w = base.w[test]
        yt = Y[test]
        for pred in (pred0, *grid.values()):   # each model gets its own offset on the test season
            pred += ((w[:, None] * (yt - pred)).sum(axis=0) / w.sum())
        e0 = w[:, None] * (yt - pred0) ** 2
        e_grid = {lq: w[:, None] * (yt - p) ** 2 for lq, p in grid.items()}

        lineups = {lineup for k in np.flatnonzero(train) for lineup in (base.rows[k][3], base.rows[k][4])}
        together = {pair for lineup in lineups for pair in combinations(sorted(lineup), 2)}
        test_rows = np.flatnonzero(test)
        is_new = np.zeros(len(test_rows), dtype=bool)
        is_labelled = np.zeros(len(test_rows), dtype=bool)
        for i, k in enumerate(test_rows):
            r = base.rows[k]
            labelled = 0
            for lineup in (r[3], r[4]):
                have = [p for p in lineup if prior.get((p, target))]
                labelled += len(have)
                if any(pair not in together for pair in combinations(sorted(have), 2)):
                    is_new[i] = True
            is_labelled[i] = labelled >= 8
        games = base.game_of_row[test]
        masks = {"all": np.ones(len(test_rows), dtype=bool), "new_combination": is_new,
                 "known_combinations": ~is_new, "labelled": is_labelled}
        transitions.append({"games": games, "w": w, "e0": e0, "grid": e_grid, "masks": masks})
        per_transition.append({"train_up_to": int(t), "test_season": int(target), "segments": int(test.sum()),
                               "new_combination_share": float(is_new.mean()), "labelled_share": float(is_labelled.mean()),
                               "gain_by_pair_lambda": {str(lq): dict(zip(PARTS, map(float, weighted_mse(w, e0) - weighted_mse(w, e))))
                                                       for lq, e in e_grid.items()}})
        log(f"  {t} -> {target} done | new-combination share {is_new.mean():.0%}")

    # gain (error removed) of every pair lambda on every transition, per part
    gain_sum = {lq: np.array([(tr["e0"] - tr["grid"][lq]).sum(axis=0) for tr in transitions]) for lq in lam_pairs}
    # nested choice: the lambda for transition i is the one that did best on the OTHER transitions
    nested = []
    for i, tr in enumerate(transitions):
        lam_i = [max(lam_pairs, key=lambda lq: gain_sum[lq][:, k].sum() - gain_sum[lq][i, k]) for k in range(K)]
        nested.append(lam_i)
        per_transition[i]["nested_pair_lambda"] = dict(zip(PARTS, map(int, lam_i)))
        tr["e1"] = np.column_stack([tr["grid"][lam_i[k]][:, k] for k in range(K)])
    final_lambda = {part: int(max(lam_pairs, key=lambda lq: gain_sum[lq][:, k].sum())) for k, part in enumerate(PARTS)}
    collected = {name: [(tr["games"][m], tr["w"][m], tr["e0"][m], tr["e1"][m]) for tr in transitions
                        for m in [tr["masks"][name]]] for name in ("all", "new_combination", "known_combinations", "labelled")}
    summary = {}
    for name, chunks in collected.items():
        games = np.concatenate([c[0] for c in chunks]); w = np.concatenate([c[1] for c in chunks])
        e0 = np.concatenate([c[2] for c in chunks]); e1 = np.concatenate([c[3] for c in chunks])
        mse0, mse1 = weighted_mse(w, e0), weighted_mse(w, e1)
        summary[name] = {"segments": int(len(w)), "possessions": float(w.sum())}
        for k, part in enumerate(PARTS):
            lo, hi = bootstrap_gain(games, w, e0[:, k], e1[:, k], draws, rng)
            summary[name][part] = {"mse_players": float(mse0[k]), "mse_pairs": float(mse1[k]),
                                   "gain": float(mse0[k] - mse1[k]), "gain_ci90": [lo, hi],
                                   "gain_share_of_mse": float((mse0[k] - mse1[k]) / mse0[k])}
        log(f"  backtest {name} ({len(w)} segments): " + ", ".join(
            f"{p} {summary[name][p]['gain']:+.2f} [{summary[name][p]['gain_ci90'][0]:+.2f}, {summary[name][p]['gain_ci90'][1]:+.2f}]"
            for p in PARTS))
    w_all = sum(tr["w"].sum() for tr in transitions)
    grid_summary = {str(lq): dict(zip(PARTS, map(float, gain_sum[lq].sum(axis=0) / w_all))) for lq in lam_pairs}
    for lq in lam_pairs:
        log(f"  pair lambda {lq} (hindsight, all lineups): " + ", ".join(f"{p} {v:+.2f}" for p, v in grid_summary[str(lq)].items()))
    log("  forward-chosen pair lambda per part: " + ", ".join(f"{p} {v}" for p, v in final_lambda.items()))
    return {"transitions": per_transition, "summary": summary, "by_pair_lambda_hindsight": grid_summary,
            "lambda_choice": "nested: each season pair uses the pair penalty that did best on the other season pairs",
            "forward_pair_lambda": final_lambda}


# ---------------------------------------------------------------- output

def write_tables(connection, pair_rows, partner_rows, labels_sha256):
    ensure_schema(connection, {"synergy_pair_parts", "synergy_player_partner_parts", "analytics_inputs"})
    with connection:
        record_labels_used(connection, "synergy_pair_parts", labels_sha256)
        record_labels_used(connection, "synergy_player_partner_parts", labels_sha256)
        connection.execute("DELETE FROM synergy_pair_parts")
        connection.executemany(
            """INSERT INTO synergy_pair_parts (archetype_a, archetype_b, part, side, effect, se, ci_low, ci_high, possessions)
               VALUES (:archetype_a, :archetype_b, :part, :side, :effect, :se, :ci_low, :ci_high, :possessions)""", pair_rows)
        connection.execute("DELETE FROM synergy_player_partner_parts")
        connection.executemany(
            """INSERT INTO synergy_player_partner_parts (player_id, partner_archetype, part, side, raw, raw_se,
                   type_average, estimate, weight, possessions_with, possessions_without)
               VALUES (:player_id, :partner_archetype, :part, :side, :raw, :raw_se, :type_average, :estimate, :weight,
                   :possessions_with, :possessions_without)""", partner_rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--league", type=int, default=None, help="restrict to one ARC league (smoke tests)")
    parser.add_argument("--bootstrap", type=int, default=1000)
    parser.add_argument("--quick", action="store_true", help="small penalty grid, 5 jackknife groups, 100 resamples")
    parser.add_argument("--dry-run", action="store_true", help="compute and print, write nothing")
    args = parser.parse_args()
    started = time.monotonic()
    rng = np.random.default_rng(SEED)
    draws = 100 if args.quick else args.bootstrap
    connection = connect(args.database, read_only=args.dry_run)
    report = {"generated": datetime.now().isoformat(timespec="seconds"), "parts": PARTS, "league": args.league}

    log("loading segments and parts")
    rows, Y, checks = load(connection, load_lineup_players(connection), args.league)
    report["checks"] = checks
    log(f"  {checks['segments']} segments, {checks['possessions']} possessions; mismatch share "
        + ", ".join(f"{p} {v:.1%}" for p, v in checks["mismatch_share"].items()))
    base = Base(rows)
    labels_sha256 = archetype_labels_sha256(connection)
    report["archetype_labels_sha256"] = labels_sha256
    current, _clean, prior = load_labels(connection)
    own_label = {}
    for (player, season), label in sorted(current.items(), key=lambda kv: kv[0][1]):
        own_label[player] = label                              # latest season wins

    log("step 1: archetype pairs per part (labels as of each season, descriptive)")

    def label_now(k, p):
        return current.get((p, base.rows[k][1]))

    P, names = pair_columns(base, label_now)
    X = sparse.hstack([base.X, P]).tocsr()
    log(f"  {len(base.players)} players, {len(names)} archetype pairs, {X.shape[1]} columns")
    A, B, choice, err0, err1, oof0 = cross_validate(base, X, Y, args.quick)
    report["penalties"] = choice
    report["cv"] = {}
    for k, part in enumerate(PARTS):
        lo, hi = bootstrap_gain(base.game_of_row, base.w, err0[:, k], err1[:, k], draws, rng)
        m0, m1 = err0[:, k].sum() / base.w.sum(), err1[:, k].sum() / base.w.sum()
        report["cv"][part] = {"mse_players": float(m0), "mse_pairs": float(m1), "gain": float(m0 - m1), "gain_ci90": [lo, hi]}
        log(f"  {part}: CV gain from pairs {m0 - m1:+.3f} (90 % CI {lo:+.3f} .. {hi:+.3f}), same-season labels (can leak)")
    log("step 2: backtest (train <= t, predict t+1 with labels from <= t; nested pair penalty)")
    report["backtest"] = backtest(base, Y, current, prior, choice, draws, rng,
                                  [20000, 320000] if args.quick else PAIR_LAMBDAS + [1280000, 5120000])
    for part, lq in report["backtest"]["forward_pair_lambda"].items():
        choice[part]["lq1"] = lq                     # published pair effects use the forward-tested penalty
    report["penalties_published"] = choice
    full, se, z = pair_effects(base, X, Y, A, B, choice, names, 5 if args.quick else JACKKNIFE_GROUPS, rng)
    del A, B
    exposure = np.asarray(P.T @ base.w).ravel()
    m = len(names)
    pair_rows = []
    for j, name in enumerate(names):
        a, b = name.split(" + ")
        for side, offset in (("off", 0), ("def", m)):
            if exposure[offset + j] < MIN_PAIR_POSSESSIONS:
                continue
            for k, part in enumerate(PARTS):
                effect, s_e = float(full[offset + j, k]), float(se[offset + j, k])
                pair_rows.append({"archetype_a": a, "archetype_b": b, "part": part, "side": side, "effect": effect,
                                  "se": s_e, "ci_low": effect - z * s_e, "ci_high": effect + z * s_e,
                                  "possessions": float(exposure[offset + j])})
    significant = defaultdict(int)
    counted = defaultdict(int)
    for r in pair_rows:
        counted[(r["part"], r["side"])] += 1
        significant[(r["part"], r["side"])] += int(r["ci_low"] > 0 or r["ci_high"] < 0)
    report["pairs"] = {f"{p}|{s}": {"pairs": counted[(p, s)], "ci_excludes_0": significant[(p, s)]} for p, s in counted}
    for part in PARTS:
        log(f"  {part}: intervals excluding 0, off {significant[(part, 'off')]}/{counted[(part, 'off')]}, "
            f"def {significant[(part, 'def')]}/{counted[(part, 'def')]} (about 10 % expected by chance)")

    log("step 3: player x partner archetype (out-of-fold residuals of the players-only model)")
    residuals = Y - oof0
    keys, ok, raw, raw_se, type_avg, estimate, weight, w_with, w_without, tau2 = player_partner_table(
        base, label_now, own_label, residuals)
    report["player_partner"] = {"rows": int(ok.sum()), "tau": dict(zip(PARTS, map(float, np.sqrt(tau2)))),
                                "median_weight": dict(zip(PARTS, map(float, np.median(weight[ok], axis=0))))}
    log(f"  {int(ok.sum())} player x partner x side rows; median shrink weight "
        + ", ".join(f"{p} {v:.2f}" for p, v in report["player_partner"]["median_weight"].items()))
    rel = reliability(base, label_now, own_label, residuals)
    report["player_partner"]["reliability_odd_even"] = rel
    for side in ("off", "def"):
        if side in rel:
            log(f"  reliability {side} (n={rel[side]['n']}), own part r: "
                + ", ".join(f"{p} {v:+.2f}" for p, v in rel[side]["r_own"].items()))
    partner_rows = []
    for j, (player, partner, side_no) in enumerate(keys):
        if not ok[j]:
            continue
        for k, part in enumerate(PARTS):
            partner_rows.append({"player_id": player, "partner_archetype": partner, "part": part,
                                 "side": "off" if side_no == 0 else "def", "raw": float(raw[j, k]),
                                 "raw_se": float(raw_se[j, k]), "type_average": float(type_avg[j, k]),
                                 "estimate": float(estimate[j, k]), "weight": float(weight[j, k]),
                                 "possessions_with": float(w_with[j]), "possessions_without": float(w_without[j])})


    report["runtime_minutes"] = (time.monotonic() - started) / 60
    if args.dry_run:
        log("dry run: nothing written")
    else:
        write_tables(connection, pair_rows, partner_rows, labels_sha256)
        log(f"written: {len(pair_rows)} synergy_pair_parts rows, {len(partner_rows)} synergy_player_partner_parts rows")
        REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
        log(f"report: {REPORT_PATH}")
    log(f"done in {report['runtime_minutes']:.0f} min")
    return 0


if __name__ == "__main__":
    sys.exit(main())
