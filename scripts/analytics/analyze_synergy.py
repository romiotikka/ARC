"""Archetype synergy: do archetype pairs change lineup results beyond individual RAPM?

Model (one row per possession segment, garbage time excluded, weighted by possession share):
    100 * points = season intercept + home
                   + sum(offense coefficients of the 5 attackers) + sum(defense coefficients of the 5 defenders)
                   + sum(offense pair effects of the archetype pairs among the attackers)
                   + sum(defense pair effects of the archetype pairs among the defenders)
                  [+ individual deviations: attacker x archetype of each teammate, defender x archetype of each teammate]
                   + error

Archetype = primary label from player_archetypes. Player, pair and individual coefficients have
separate ridge penalties: pair effects shrink towards 0 (no synergy), individual deviations shrink
towards 0 (the player behaves like his archetype).

Steps (each prints its result and goes into data/synergy_report.json):
  1. Penalties: 5-fold cross-validation with whole games held out.
  2. Gain: out-of-sample error of player-only vs player + pair model, with a 90 % interval
     from a game bootstrap of the held-out errors.
  3. Permutation test: archetype labels shuffled between players of the same season (keeps the
     label mix and every player's own RAPM); p = share of shuffles that do at least as well.
  4. Leakage checks:
     a. labels without impact-based archetypes (Two-way, Lockdown defender are built from RAPM);
     b. forward test: model trained on earlier seasons, tested on the next season, with labels
        from earlier seasons only (the honest "can synergy be predicted" test) and with labels
        as of the target season (do pair effects carry over to a new season?).
  5. Pair effects with 90 % intervals from a game bootstrap -> table synergy_pairs.
  6. Individual deviations (player x partner archetype): cross-validated, fitted with LSQR,
     intervals from a smaller game bootstrap -> table synergy_player_partners.

Usage:
  py scripts/analytics/analyze_synergy.py                     # full run (about 1-2 hours)
  py scripts/analytics/analyze_synergy.py --quick             # smoke test with few resamples
  py scripts/analytics/analyze_synergy.py --dry-run           # compute and print, write nothing
  py scripts/analytics/analyze_synergy.py --skip-individual   # pairs only
Requires numpy, scipy, possession_segments, player_rapm-era tables and player_archetypes.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
from itertools import combinations
import json
from pathlib import Path
import sys
import time

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import lsqr

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (DEFAULT_DATABASE_PATH, ROOT_DIR, archetype_labels_sha256, connect, ensure_schema,  # noqa: E402
                    load_lineup_players, record_labels_used)

FOLDS = 5
SEED = 20261207
Z90 = 1.645
PLAYER_LAMBDAS = [1000, 2000, 3000, 5000]
PAIR_LAMBDAS = [2000, 5000, 10000, 20000, 50000, 100000]
INDIVIDUAL_LAMBDAS = [30000, 100000, 300000, 1000000, 3000000]
IMPACT_LABELS = {"Two-way guard", "Two-way forward", "Two-way big", "Lockdown defender"}
FALLBACK = {"guard": "Combo guard", "wing": "Versatile forward", "big": "Versatile big"}
MIN_PAIR_POSSESSIONS = 1000        # pairs with less exposure per side are not written
MIN_INDIVIDUAL_POSSESSIONS = 500   # player x partner archetype rows with less exposure are not written
REPORT_PATH = ROOT_DIR / "data" / "synergy_report.json"


def log(message: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


# ---------------------------------------------------------------- data

def load_rows(connection, lineup_players):
    parts = dict(connection.execute("SELECT possession_id, COUNT(*) FROM possession_segments GROUP BY possession_id"))
    rows = []
    for game_id, season, home, possession_id, offense, off_lineup, def_lineup, points in connection.execute(
        """SELECT p.game_id, g.season_id, g.home_team_id, p.possession_id, p.offense_team_id,
                  s.offense_lineup_id, s.defense_lineup_id, s.points
           FROM possession_segments s
           JOIN possessions p ON p.possession_id = s.possession_id
           JOIN games g ON g.game_id = p.game_id
           WHERE p.is_garbage_time = 0
           ORDER BY p.game_id, p.possession_id, s.segment_number"""):
        off, dfn = lineup_players.get(off_lineup), lineup_players.get(def_lineup)
        if not off or not dfn:
            continue
        weight = 1.0 / parts[possession_id]
        rows.append((game_id, season, int(str(offense) == str(home)), tuple(off), tuple(dfn),
                     100.0 * points / weight, weight))
    return rows


def load_labels(connection):
    """(player, season) -> label, for three label sets."""
    current, clean, prior = {}, {}, {}
    by_player = defaultdict(dict)
    for player, as_of, primary, secondary, group in connection.execute(
        "SELECT player_id, as_of_season_id, primary_archetype, secondary_archetype, position_group "
        "FROM player_archetypes WHERE scope = 'profile'"):
        current[(player, as_of)] = primary
        if primary in IMPACT_LABELS:
            clean[(player, as_of)] = secondary if secondary and secondary not in IMPACT_LABELS else FALLBACK[group]
        else:
            clean[(player, as_of)] = primary
        by_player[player][as_of] = primary
    seasons = sorted({s for _, s in current})
    for player, per_season in by_player.items():
        for season in seasons:
            earlier = [s for s in per_season if s < season]
            if earlier:
                prior[(player, season)] = per_season[max(earlier)]
    return current, clean, prior


def shuffled_labels(labels, seed):
    rng = np.random.default_rng(seed)
    by_season = defaultdict(list)
    for player, season in labels:
        by_season[season].append(player)
    result = {}
    for season, players in by_season.items():
        values = [labels[(p, season)] for p in players]
        rng.shuffle(values)
        result.update({(p, season): v for p, v in zip(players, values)})
    return result


# ---------------------------------------------------------------- design

class Base:
    """Player, home and season-intercept columns; shared by every model."""

    def __init__(self, rows):
        self.rows = rows
        self.players = sorted({p for r in rows for p in r[3] + r[4]})
        self.player_index = {p: i for i, p in enumerate(self.players)}
        self.seasons = sorted({r[1] for r in rows})
        n = len(self.players)
        self.n = n
        self.size = 2 * n + 1 + len(self.seasons)
        season_col = {s: 2 * n + 1 + i for i, s in enumerate(self.seasons)}
        ri, ci = [], []
        for k, (_, season, home, off, dfn, _, _) in enumerate(rows):
            cols = [self.player_index[p] for p in off] + [n + self.player_index[p] for p in dfn] + [season_col[season]]
            if home:
                cols.append(2 * n)
            ri += [k] * len(cols)
            ci += cols
        self.X = sparse.csr_matrix((np.ones(len(ci)), (ri, ci)), shape=(len(rows), self.size))
        self.y = np.array([r[5] for r in rows])
        self.w = np.array([r[6] for r in rows])
        self.games = np.array([r[0] for r in rows])
        self.row_season = np.array([r[1] for r in rows])
        self.unique_games, self.game_of_row = np.unique(self.games, return_inverse=True)
        rng = np.random.default_rng(SEED)
        order = rng.permutation(len(self.unique_games))
        game_fold = np.empty(len(self.unique_games), dtype=int)
        game_fold[order] = np.arange(len(order)) % FOLDS
        self.fold = game_fold[self.game_of_row]
        self.penalty = np.full(self.size, 1e-6)
        self.penalty_player = np.zeros(self.size, dtype=bool)
        self.penalty_player[: 2 * n] = True


def pair_names(players, labels, season):
    names = sorted(labels[(p, season)] for p in players if (p, season) in labels)
    return {f"{a} + {b}" for a, b in combinations(names, 2)}


def pair_matrix(base: Base, labels, names=None):
    """Offense and defense pair columns (2 * m)."""
    sets = [(pair_names(r[3], labels, r[1]), pair_names(r[4], labels, r[1])) for r in base.rows]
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


def individual_matrix(base: Base, labels):
    """Attacker x archetype of each teammate (offense), defender x archetype of each teammate (defense)."""
    keys = {}
    ri, ci = [], []
    for k, (_, season, _, off, dfn, _, _) in enumerate(base.rows):
        for side, lineup in (("off", off), ("def", dfn)):
            for p in lineup:
                for q in lineup:
                    if q == p or (q, season) not in labels:
                        continue
                    key = (p, labels[(q, season)], side)
                    col = keys.setdefault(key, len(keys))
                    ri.append(k)
                    ci.append(col)
    X = sparse.csr_matrix((np.ones(len(ci)), (ri, ci)), shape=(len(base.rows), len(keys)))
    return X, list(keys)


class Ridge:
    """Dense normal-equation ridge on [base | pairs] with per-fold sufficient statistics."""

    def __init__(self, base: Base, P=None):
        self.base = base
        self.X = base.X if P is None else sparse.hstack([base.X, P]).tocsr()
        self.size = self.X.shape[1]
        self.blocks = []
        for f in range(FOLDS):
            mask = base.fold == f
            Xm = self.X[mask]
            wm = base.w[mask]
            self.blocks.append(((Xm.T @ sparse.diags(wm) @ Xm).toarray(), Xm.T @ (wm * base.y[mask])))
        self.A = sum(b[0] for b in self.blocks)
        self.b = sum(b[1] for b in self.blocks)

    def penalties(self, lam_player, lam_pair):
        pen = np.full(self.size, 1e-6)
        pen[: 2 * self.base.n] = lam_player
        pen[self.base.size:] = lam_pair
        return pen

    def solve(self, A, b, lam_player, lam_pair):
        return np.linalg.solve(A + np.diag(self.penalties(lam_player, lam_pair)), b)

    def cv_errors(self, lam_player, lam_pair):
        """Weighted squared error of every row when its fold is held out."""
        err = np.zeros(len(self.base.y))
        for f in range(FOLDS):
            beta = self.solve(self.A - self.blocks[f][0], self.b - self.blocks[f][1], lam_player, lam_pair)
            mask = self.base.fold == f
            resid = self.base.y[mask] - self.X[mask] @ beta
            err[mask] = self.base.w[mask] * resid ** 2
        return err


def mse(base, err):
    return float(err.sum() / base.w.sum())


def game_bootstrap_gain(base, err_a, err_b, draws, rng):
    """90 % interval of (MSE_a - MSE_b) by resampling whole games."""
    g = base.game_of_row
    ga = np.bincount(g, weights=err_a)
    gb = np.bincount(g, weights=err_b)
    gw = np.bincount(g, weights=base.w)
    n = len(ga)
    values = []
    for _ in range(draws):
        c = np.bincount(rng.integers(0, n, n), minlength=n)
        values.append(((ga - gb) * c).sum() / (gw * c).sum())
    return float(np.percentile(values, 5)), float(np.percentile(values, 95))


# ---------------------------------------------------------------- steps

def choose_penalties(base, labels, report):
    log("step 1: choosing penalties by 5-fold CV")
    player_only = Ridge(base)
    grid = {}
    for lp in PLAYER_LAMBDAS:
        grid[(lp, None)] = mse(base, player_only.cv_errors(lp, 0))
        log(f"  player lambda {lp:6d}, no pairs: CV MSE {grid[(lp, None)]:.2f}")
    P, names = pair_matrix(base, labels)
    with_pairs = Ridge(base, P)
    for lp in PLAYER_LAMBDAS:
        for lq in PAIR_LAMBDAS:
            grid[(lp, lq)] = mse(base, with_pairs.cv_errors(lp, lq))
            log(f"  player lambda {lp:6d}, pair lambda {lq:6d}: CV MSE {grid[(lp, lq)]:.2f}")
    lp0 = min(PLAYER_LAMBDAS, key=lambda lp: grid[(lp, None)])
    lp1, lq1 = min(((lp, lq) for lp in PLAYER_LAMBDAS for lq in PAIR_LAMBDAS), key=lambda k: grid[k])
    report["penalties"] = {"player_only_lambda": lp0, "player_lambda": lp1, "pair_lambda": lq1,
                           "grid": {f"{k[0]}|{k[1]}": v for k, v in grid.items()}}
    log(f"  chosen: player-only lambda {lp0}; with pairs player {lp1}, pair {lq1}")
    return lp0, lp1, lq1, player_only, with_pairs, names


def gain_test(base, player_only, with_pairs, lp0, lp1, lq1, draws, rng, report, key="gain"):
    e0 = player_only.cv_errors(lp0, 0)
    e1 = with_pairs.cv_errors(lp1, lq1)
    intercept_only = Ridge(base).cv_errors(1e9, 0)
    lo, hi = game_bootstrap_gain(base, e0, e1, draws, rng)
    result = {"mse_intercepts_only": mse(base, intercept_only), "mse_players": mse(base, e0),
              "mse_players_pairs": mse(base, e1), "gain": mse(base, e0) - mse(base, e1),
              "gain_ci90": [lo, hi], "rapm_gain_over_intercepts": mse(base, intercept_only) - mse(base, e0)}
    result["gain_share_of_rapm_gain"] = result["gain"] / result["rapm_gain_over_intercepts"]
    report[key] = result
    log(f"  MSE intercepts {result['mse_intercepts_only']:.2f}, players {result['mse_players']:.2f}, "
        f"players+pairs {result['mse_players_pairs']:.2f}")
    log(f"  gain from pairs {result['gain']:+.2f} (90 % CI {lo:+.2f} .. {hi:+.2f}), "
        f"{100 * result['gain_share_of_rapm_gain']:.1f} % of what RAPM adds over intercepts")
    return e0


def permutation_test(base, labels, e0, lp1, lq1, count, report, key="permutation"):
    log(f"step 3: permutation test with {count} label shuffles")
    P, _ = pair_matrix(base, labels)
    real = mse(base, e0) - mse(base, Ridge(base, P).cv_errors(lp1, lq1))
    null = []
    started = time.monotonic()
    for seed in range(count):
        P, _ = pair_matrix(base, shuffled_labels(labels, 1000 + seed))
        null.append(mse(base, e0) - mse(base, Ridge(base, P).cv_errors(lp1, lq1)))
        if (seed + 1) % 10 == 0 or seed == 0:
            eta = (time.monotonic() - started) / (seed + 1) * (count - seed - 1)
            log(f"  {seed + 1}/{count}: last shuffled gain {null[-1]:+.2f}, max so far {max(null):+.2f} "
                f"(about {eta / 60:.0f} min left)")
    p = (1 + sum(g >= real for g in null)) / (1 + count)
    report[key] = {"real_gain": real, "shuffles": count, "null_mean": float(np.mean(null)),
                   "null_p95": float(np.percentile(null, 95)), "null_max": float(max(null)), "p_value": p}
    log(f"  real gain {real:+.2f}; shuffled mean {np.mean(null):+.2f}, 95th pct {np.percentile(null, 95):+.2f}, "
        f"max {max(null):+.2f}; p = {p:.4f}")


def forward_test(base, labels, lp0, lp1, lq1, draws, rng, report, key, title):
    """Train on all seasons before the target, test on the target season; repeated for every season.
    Gains are reported for the chosen pair penalty and for every penalty in the grid."""
    log(f"step 4b: forward test, {title}")
    P, _ = pair_matrix(base, labels)
    X1 = sparse.hstack([base.X, P]).tocsr()
    seasons = base.seasons
    lambdas = sorted(set(PAIR_LAMBDAS) | {lq1})
    err0 = np.zeros(len(base.y))
    err1 = {lq: np.zeros(len(base.y)) for lq in lambdas}
    tested = np.zeros(len(base.y), dtype=bool)
    per_season = {}

    def fit(X, train, lam_p, lam_q, target):
        Xt = X[train]
        A = (Xt.T @ sparse.diags(base.w[train]) @ Xt).toarray()
        b = Xt.T @ (base.w[train] * base.y[train])
        pen = np.full(X.shape[1], 1e-6)
        pen[: 2 * base.n] = lam_p
        pen[base.size:] = lam_q
        beta = np.linalg.solve(A + np.diag(pen), b)
        # the target season has no trained intercept: use the latest trained season's
        col = 2 * base.n + 1 + seasons.index(target)
        beta[col] = beta[col - 1]
        return beta

    for target in seasons[1:]:
        train = base.row_season < target
        test = base.row_season == target
        r0 = base.y[test] - base.X[test] @ fit(base.X, train, lp0, 0, target)
        err0[test] = base.w[test] * r0 ** 2
        for lq in lambdas:
            r1 = base.y[test] - X1[test] @ fit(X1, train, lp1, lq, target)
            err1[lq][test] = base.w[test] * r1 ** 2
        tested |= test
        per_season[str(target)] = float((err0[test].sum() - err1[lq1][test].sum()) / base.w[test].sum())
        log(f"  season {target}: gain from pairs {per_season[str(target)]:+.2f}")
    sub = Base.__new__(Base)
    sub.__dict__.update(base.__dict__)
    sub.w = np.where(tested, base.w, 0.0)
    denominator = base.w[tested].sum()
    by_lambda = {str(lq): float((err0.sum() - err1[lq].sum()) / denominator) for lq in lambdas}
    lo, hi = game_bootstrap_gain(sub, err0, err1[lq1], draws, rng)
    report[key] = {"gain": by_lambda[str(lq1)], "gain_ci90": [lo, hi], "per_season": per_season,
                   "gain_by_pair_lambda": by_lambda}
    log(f"  all tested seasons: gain {by_lambda[str(lq1)]:+.2f} (90 % CI {lo:+.2f} .. {hi:+.2f}); "
        f"by pair lambda: " + ", ".join(f"{k}: {v:+.2f}" for k, v in by_lambda.items()))


def pair_effects(base, labels, lp1, lq1, draws, rng):
    log(f"step 5: pair effects with {draws} game bootstrap resamples")
    P, names = pair_matrix(base, labels)
    model = Ridge(base, P)
    beta = model.solve(model.A, model.b, lp1, lq1)
    m = len(names)
    off = beta[base.size: base.size + m]
    dfn = -beta[base.size + m:]
    exposure = np.asarray(P.T @ base.w).ravel()
    n_games = len(base.unique_games)
    Xw_rows = model.X
    draws_off, draws_def = [], []
    started = time.monotonic()
    for i in range(draws):
        counts = np.bincount(rng.integers(0, n_games, n_games), minlength=n_games)
        wb = base.w * counts[base.game_of_row]
        A = (Xw_rows.T @ sparse.diags(wb) @ Xw_rows).toarray()
        b = Xw_rows.T @ (wb * base.y)
        bb = model.solve(A, b, lp1, lq1)
        draws_off.append(bb[base.size: base.size + m])
        draws_def.append(-bb[base.size + m:])
        if (i + 1) % 25 == 0:
            eta = (time.monotonic() - started) / (i + 1) * (draws - i - 1)
            log(f"  bootstrap {i + 1}/{draws} (about {eta / 60:.0f} min left)")
    draws_off, draws_def = np.array(draws_off), np.array(draws_def)
    se_off, se_def = draws_off.std(axis=0, ddof=1), draws_def.std(axis=0, ddof=1)
    se_net = (draws_off + draws_def).std(axis=0, ddof=1)
    rows = []
    for j, name in enumerate(names):
        a, b = name.split(" + ")
        net = off[j] + dfn[j]
        rows.append({"archetype_a": a, "archetype_b": b, "off_effect": float(off[j]), "def_effect": float(dfn[j]),
                     "net_effect": float(net), "off_se": float(se_off[j]), "def_se": float(se_def[j]),
                     "net_se": float(se_net[j]), "net_ci_low": float(net - Z90 * se_net[j]),
                     "net_ci_high": float(net + Z90 * se_net[j]), "off_possessions": float(exposure[j]),
                     "def_possessions": float(exposure[m + j])})
    return rows


def individual_effects(base, labels, lp1, lq1, draws, rng, report):
    log("step 6: individual deviations (player x partner archetype)")
    P, _ = pair_matrix(base, labels)
    I, keys = individual_matrix(base, labels)
    X = sparse.hstack([base.X, P, I]).tocsr()
    k_base, k_pair = base.size, P.shape[1]
    sqrt_w = np.sqrt(base.w)
    log(f"  {len(keys)} individual columns")

    def fit(lam_ind, row_mask=None, row_weight=None):
        # ridge with column-specific penalties via column scaling: b_j = c_j / sqrt(lam_j), damp = 1
        lam = np.full(X.shape[1], 1e-2)
        lam[: 2 * base.n] = lp1
        lam[k_base: k_base + k_pair] = lq1
        lam[k_base + k_pair:] = lam_ind
        scale = 1.0 / np.sqrt(lam)
        weight = base.w if row_weight is None else row_weight
        sw = np.sqrt(weight)
        Xs = sparse.diags(sw) @ X @ sparse.diags(scale)
        ys = sw * base.y
        if row_mask is not None:
            Xs, ys = Xs[row_mask], ys[row_mask]
        c = lsqr(Xs, ys, damp=1.0, atol=1e-7, btol=1e-7, iter_lim=3000)[0]
        return c * scale

    pair_only_err = Ridge(base, P).cv_errors(lp1, lq1)
    scores = {}
    for lam_ind in INDIVIDUAL_LAMBDAS:
        err = np.zeros(len(base.y))
        for f in range(FOLDS):
            beta = fit(lam_ind, row_mask=base.fold != f)
            mask = base.fold == f
            err[mask] = base.w[mask] * (base.y[mask] - X[mask] @ beta) ** 2
        scores[lam_ind] = mse(base, err)
        lo, hi = game_bootstrap_gain(base, pair_only_err, err, 500, rng)
        log(f"  individual lambda {lam_ind:7d}: CV MSE {scores[lam_ind]:.2f}, gain over pairs "
            f"{mse(base, pair_only_err) - scores[lam_ind]:+.2f} (90 % CI {lo:+.2f} .. {hi:+.2f})")
    best = min(scores, key=scores.get)
    report["individual"] = {"cv_mse": {str(k): v for k, v in scores.items()}, "lambda": best,
                            "mse_pairs": mse(base, pair_only_err),
                            "gain_over_pairs": mse(base, pair_only_err) - scores[best]}
    beta = fit(best)
    exposure = np.asarray(I.T @ base.w).ravel()
    estimates = beta[k_base + k_pair:]
    boot = []
    n_games = len(base.unique_games)
    started = time.monotonic()
    for i in range(draws):
        counts = np.bincount(rng.integers(0, n_games, n_games), minlength=n_games)
        boot.append(fit(best, row_weight=base.w * counts[base.game_of_row])[k_base + k_pair:])
        eta = (time.monotonic() - started) / (i + 1) * (draws - i - 1)
        log(f"  bootstrap {i + 1}/{draws} (about {eta / 60:.0f} min left)")
    se = np.array(boot).std(axis=0, ddof=1) if draws > 1 else np.full(len(keys), np.nan)
    rows = []
    for j, (player, partner, side) in enumerate(keys):
        sign = 1.0 if side == "off" else -1.0      # defense: positive = fewer points allowed
        rows.append({"player_id": player, "partner_archetype": partner, "side": side,
                     "deviation": float(sign * estimates[j]), "se": float(se[j]),
                     "possessions": float(exposure[j])})
    return rows


# ---------------------------------------------------------------- output

def write_tables(connection, pairs, individual, labels_sha256):
    ensure_schema(connection, {"synergy_pairs", "synergy_player_partners", "analytics_inputs"})
    with connection:
        record_labels_used(connection, "synergy_pairs", labels_sha256)
        record_labels_used(connection, "synergy_player_partners", labels_sha256)
        connection.execute("DELETE FROM synergy_pairs")
        connection.executemany(
            """INSERT INTO synergy_pairs (archetype_a, archetype_b, off_effect, def_effect, net_effect, off_se, def_se,
                   net_se, net_ci_low, net_ci_high, off_possessions, def_possessions)
               VALUES (:archetype_a, :archetype_b, :off_effect, :def_effect, :net_effect, :off_se, :def_se, :net_se,
                   :net_ci_low, :net_ci_high, :off_possessions, :def_possessions)""",
            [r for r in pairs if min(r["off_possessions"], r["def_possessions"]) >= MIN_PAIR_POSSESSIONS])
        connection.execute("DELETE FROM synergy_player_partners")
        if individual:
            connection.executemany(
                """INSERT INTO synergy_player_partners (player_id, partner_archetype, side, deviation, se, possessions)
                   VALUES (:player_id, :partner_archetype, :side, :deviation, :se, :possessions)""",
                [r for r in individual if r["possessions"] >= MIN_INDIVIDUAL_POSSESSIONS])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--permutations", type=int, default=499)
    parser.add_argument("--bootstrap", type=int, default=1000, help="game bootstrap resamples for pair effects")
    parser.add_argument("--individual-bootstrap", type=int, default=200)
    parser.add_argument("--skip-individual", action="store_true")
    parser.add_argument("--quick", action="store_true", help="few resamples, for a smoke test")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.quick:
        args.permutations, args.bootstrap, args.individual_bootstrap = 9, 20, 2
        global PLAYER_LAMBDAS, PAIR_LAMBDAS, INDIVIDUAL_LAMBDAS
        PLAYER_LAMBDAS, PAIR_LAMBDAS, INDIVIDUAL_LAMBDAS = [2000], [10000], [100000]

    started = time.monotonic()
    rng = np.random.default_rng(SEED)
    connection = connect(args.database, read_only=args.dry_run)
    log("loading possession segments and archetypes")
    rows = load_rows(connection, load_lineup_players(connection))
    labels_sha256 = archetype_labels_sha256(connection)
    current, clean, prior = load_labels(connection)
    base = Base(rows)
    log(f"  {len(rows)} segments, {base.n} players, {len(base.unique_games)} games, seasons {base.seasons}")
    report = {"generated": datetime.now().isoformat(timespec="seconds"), "segments": len(rows),
              "players": base.n, "games": int(len(base.unique_games)), "archetype_labels_sha256": labels_sha256,
              "settings": vars(args).copy()}

    lp0, lp1, lq1, player_only, with_pairs, _ = choose_penalties(base, current, report)
    log("step 2: out-of-sample gain from archetype pairs")
    e0 = gain_test(base, player_only, with_pairs, lp0, lp1, lq1, 2000, rng, report)
    permutation_test(base, current, e0, lp1, lq1, args.permutations, report)

    log("step 4a: labels without impact-based archetypes (Two-way, Lockdown defender)")
    P, _ = pair_matrix(base, clean)
    gain_test(base, player_only, Ridge(base, P), lp0, lp1, lq1, 2000, rng, report, key="gain_clean_labels")
    permutation_test(base, clean, e0, lp1, lq1, max(19, args.permutations // 4), report,
                     key="permutation_clean_labels")
    forward_test(base, prior, lp0, lp1, lq1, 2000, rng, report, "forward_test",
                 "labels from earlier seasons only (can synergy be predicted?)")
    forward_test(base, current, lp0, lp1, lq1, 2000, rng, report, "forward_test_current_labels",
                 "labels as of the target season (do pair effects carry over to a new season?)")
    forward_test(base, clean, lp0, lp1, lq1, 2000, rng, report, "forward_test_current_clean_labels",
                 "labels as of the target season, without impact-based archetypes")

    pairs = pair_effects(base, current, lp1, lq1, args.bootstrap, rng)
    shown = sorted((r for r in pairs if min(r["off_possessions"], r["def_possessions"]) >= 3000),
                   key=lambda r: r["net_effect"])
    log("  pairs with >= 3000 possessions each side, lowest and highest net effect (per 100, 90 % CI):")
    for r in shown[:8] + shown[-8:]:
        flag = "*" if r["net_ci_low"] > 0 or r["net_ci_high"] < 0 else " "
        log(f"  {flag} {r['archetype_a'] + ' + ' + r['archetype_b']:50s} {r['net_effect']:+.2f} "
            f"[{r['net_ci_low']:+.2f}, {r['net_ci_high']:+.2f}]")
    significant = [r for r in pairs if min(r["off_possessions"], r["def_possessions"]) >= MIN_PAIR_POSSESSIONS
                   and (r["net_ci_low"] > 0 or r["net_ci_high"] < 0)]
    tested = [r for r in pairs if min(r["off_possessions"], r["def_possessions"]) >= MIN_PAIR_POSSESSIONS]
    report["pairs"] = {"written": len(tested), "interval_excludes_zero": len(significant),
                       "expected_by_chance_at_90pct": 0.10 * len(tested)}
    log(f"  {len(significant)} of {len(tested)} pairs have a 90 % interval excluding 0 "
        f"(about {0.10 * len(tested):.0f} expected by chance alone)")

    individual = []
    if not args.skip_individual:
        individual = individual_effects(base, current, lp1, lq1, args.individual_bootstrap, rng, report)

    report["runtime_minutes"] = (time.monotonic() - started) / 60
    if args.dry_run:
        log("dry run: nothing written")
    else:
        write_tables(connection, pairs, individual, labels_sha256)
        REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
        log(f"written: synergy_pairs, synergy_player_partners, {REPORT_PATH}")
    log(f"done in {report['runtime_minutes']:.0f} min")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
