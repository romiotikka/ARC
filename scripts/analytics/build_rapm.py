"""Regularized adjusted plus-minus (RAPM) with game-bootstrap uncertainty.

Model (one observation per possession segment, garbage time excluded):
    100 * points = intercept + home + sum(offense coefficients of the 5 attackers)
                                    + sum(defense coefficients of the 5 defenders) + error
weighted by the segment's share of a possession (a possession split by a
substitution counts 1/n for each of its n segments). Coefficients are shrunk
towards 0 with ridge penalty lambda (league-average player).

  orapm = offense coefficient           (points per 100 possessions added on offense)
  drapm = -(defense coefficient)        (points per 100 prevented on defense; positive = good)
  rapm  = orapm + drapm

lambda is chosen by 5-fold cross-validation with whole games held out.
Uncertainty: B bootstrap resamples of whole games; *_se is the bootstrap standard
deviation and rapm_ci_low/high = rapm -/+ 1.645 * rapm_se (90 % interval). Percentile
intervals are not used: ridge estimates are biased towards 0, so the bootstrap
distribution is not centred on the estimate.

Scopes written to player_rapm:
  season   one model per league-season
  multi    all seasons of a league together, older seasons down-weighted
           (weight = DECAY ** seasons_before_latest), season-specific intercepts

Usage:
  py scripts/analytics/build_rapm.py                  # all scopes, B = 200
  py scripts/analytics/build_rapm.py --bootstrap 50   # faster
  py scripts/analytics/build_rapm.py --dry-run        # fit and print, write nothing
  py scripts/analytics/build_rapm.py --prior box      # shrink towards the box-score prediction
Requires numpy, possessions and possession_segments.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_DATABASE_PATH, connect, ensure_schema, load_lineup_players  # noqa: E402

LAMBDA_GRID = [250, 500, 1000, 2000, 3000, 5000, 8000, 12000, 20000]
FOLDS = 5
DECAY = 0.6
SEED = 20261206
Z90 = 1.645  # two-sided 90 % normal interval from the bootstrap standard error


def load_segments(connection, lineup_players: dict) -> dict[str, dict]:
    """game_id -> {season, league, rows: [(off_players, def_players, offense_is_home, y, weight)]}"""
    possession_parts = defaultdict(int)
    for possession_id, n in connection.execute(
        "SELECT possession_id, COUNT(*) FROM possession_segments GROUP BY possession_id"):
        possession_parts[possession_id] = n
    games: dict[str, dict] = {}
    for game_id, league_id, season_id, home, possession_id, offense, off_lineup, def_lineup, points in connection.execute(
        """
        SELECT p.game_id, g.league_id, g.season_id, g.home_team_id, p.possession_id, p.offense_team_id,
               s.offense_lineup_id, s.defense_lineup_id, s.points
        FROM possession_segments s
        JOIN possessions p ON p.possession_id = s.possession_id
        JOIN games g ON g.game_id = p.game_id
        WHERE p.is_garbage_time = 0
        """
    ):
        off_players = lineup_players.get(off_lineup)
        def_players = lineup_players.get(def_lineup)
        if not off_players or not def_players:
            continue
        weight = 1.0 / possession_parts[possession_id]
        game = games.setdefault(game_id, {"league": league_id, "season": season_id, "rows": []})
        # y is points per 100 possessions of this piece: 100 * points / weight
        game["rows"].append((off_players, def_players, int(str(offense) == str(home)), 100.0 * points / weight, weight))
    return games


OFF_FEATURES = ["usg_pct", "ts_pct", "scoring", "ast_pct", "tov_pct", "orb_pct", "fta_rate", "fg3a_rate"]
DEF_FEATURES = ["drb_pct", "stl_pct", "blk_pct", "pf_per100"]
FG3A_RATE_K = 50.0     # FGA; pulls small samples towards the league share of threes
PF_PER100_K = 300.0    # defensive possessions


def load_box_features(connection) -> dict[tuple[int, int], dict[int, tuple[np.ndarray, np.ndarray, float]]]:
    """(league, season) -> player -> (offense z-vector, defense z-vector, possessions).

    Rates are the shrunk season rates (v_player_season_shrunk); fg3a_rate and fouls per
    100 are shrunk here. scoring = usage x (TS% - league TS%), the volume-weighted
    efficiency term of box plus-minus. Each feature is standardized within the league-season,
    weighted by possessions, so the box-score weights are comparable across leagues.
    """
    rows = defaultdict(list)
    for (player, league, season, usg, ts, ast, tov, orb, drb, stl, blk, fta_rate,
         fga, fg3a_rate, poss, def_poss, pf_per100) in connection.execute(
        """
        SELECT s.player_id, s.league_id, s.season_id, s.usg_pct, s.ts_pct, s.ast_pct, s.tov_pct, s.orb_pct,
               s.drb_pct, s.stl_pct, s.blk_pct, s.fta_rate, r.fga, r.fg3a_rate, r.poss, r.def_poss, r.pf_per100
        FROM v_player_season_shrunk s
        JOIN v_player_season_rates r ON r.player_id = s.player_id AND r.league_id = s.league_id AND r.season_id = s.season_id
        """
    ):
        if not poss:
            continue
        rows[(league, season)].append(dict(
            player=int(player), poss=float(poss), def_poss=float(def_poss or 0), fga=float(fga or 0),
            usg_pct=usg, ts_pct=ts, ast_pct=ast, tov_pct=tov, orb_pct=orb, drb_pct=drb, stl_pct=stl,
            blk_pct=blk, fta_rate=fta_rate, fg3a_rate=fg3a_rate, pf_per100=pf_per100))
    result = {}
    for key, players in rows.items():
        w = np.array([p["poss"] for p in players])

        def wmean(name):
            values = np.array([np.nan if p[name] is None else p[name] for p in players], dtype=float)
            ok = ~np.isnan(values)
            return float(np.average(values[ok], weights=w[ok])) if ok.any() else 0.0

        league_ts, league_3ar, league_pf = wmean("ts_pct"), wmean("fg3a_rate"), wmean("pf_per100")
        for p in players:
            for name, mean in (("ts_pct", league_ts), ("usg_pct", None), ("ast_pct", None), ("tov_pct", None),
                               ("orb_pct", None), ("drb_pct", None), ("stl_pct", None), ("blk_pct", None),
                               ("fta_rate", None)):
                if p[name] is None:
                    p[name] = mean if mean is not None else wmean(name)
            p["fg3a_rate"] = ((p["fg3a_rate"] or 0) * p["fga"] + FG3A_RATE_K * league_3ar) / (p["fga"] + FG3A_RATE_K)
            p["pf_per100"] = ((p["pf_per100"] or 0) * p["def_poss"] + PF_PER100_K * league_pf) / (p["def_poss"] + PF_PER100_K)
            p["scoring"] = p["usg_pct"] * (p["ts_pct"] - league_ts)
        matrix = {}
        for name in OFF_FEATURES + DEF_FEATURES:
            values = np.array([p[name] for p in players], dtype=float)
            mean = np.average(values, weights=w)
            sd = np.sqrt(np.average((values - mean) ** 2, weights=w)) or 1.0
            matrix[name] = (values - mean) / sd
        result[key] = {
            p["player"]: (np.array([matrix[f][i] for f in OFF_FEATURES]),
                          np.array([matrix[f][i] for f in DEF_FEATURES]), p["poss"])
            for i, p in enumerate(players)
        }
    return result


def scope_features(box: dict, league: int, season_weights: dict[int, float]) -> dict[int, tuple[np.ndarray, np.ndarray]]:
    """Player features for a scope: the possession- and season-weighted mean of season vectors."""
    sums: dict[int, list] = {}
    for season, weight in season_weights.items():
        for player, (off, dfn, poss) in box.get((league, season), {}).items():
            entry = sums.setdefault(player, [np.zeros(len(OFF_FEATURES)), np.zeros(len(DEF_FEATURES)), 0.0])
            entry[0] += weight * poss * off
            entry[1] += weight * poss * dfn
            entry[2] += weight * poss
    return {p: (o / t, d / t) for p, (o, d, t) in sums.items() if t > 0}


class Design:
    """Per-game sufficient statistics (X'WX block, X'Wy) so fits and bootstraps are sums.

    With ``features`` (player -> (offense vector, defense vector), standardized box-score
    rates) each player's coefficient is split into a box-score part and a residual:
        offense_i = gamma_off . f_off(i) + u_off(i),   defense_i = gamma_def . f_def(i) + u_def(i)
    Only the residuals u are penalized, so a player is shrunk towards what his box score
    predicts instead of towards 0. The weights gamma are estimated from the lineup data
    itself (unpenalized columns holding the sum of the five attackers' / defenders'
    features), so no separately fitted prior and no circularity. Players without
    features get f = 0 (the league-average prediction).
    """

    def __init__(self, games: dict[str, dict], game_weight: dict[str, float], season_intercepts: list[int],
                 features: dict | None = None, n_off_features: int = 0, n_def_features: int = 0):
        players = sorted({p for g in games.values() for r in g["rows"] for p in r[0] + r[1]})
        self.players = players
        index = {p: i for i, p in enumerate(players)}
        n = len(players)
        self.n_players = n
        self.season_cols = {s: 2 * n + 1 + i for i, s in enumerate(season_intercepts)}
        base = 2 * n + 1 + len(season_intercepts)          # offense, defense, home, intercepts
        features = features or {}
        self.n_off_features = n_off_features if features else 0
        self.n_def_features = n_def_features if features else 0
        self.off_feature_cols = list(range(base, base + self.n_off_features))
        self.def_feature_cols = list(range(base + self.n_off_features, base + self.n_off_features + self.n_def_features))
        self.size = base + self.n_off_features + self.n_def_features
        self.penalized = np.zeros(self.size, dtype=bool)
        self.penalized[: 2 * n] = True
        zero_off, zero_def = np.zeros(self.n_off_features), np.zeros(self.n_def_features)
        self.f_off = np.array([features.get(p, (zero_off, zero_def))[0] for p in players]).reshape(n, self.n_off_features)
        self.f_def = np.array([features.get(p, (zero_off, zero_def))[1] for p in players]).reshape(n, self.n_def_features)
        self.blocks = {}
        self.poss_off = np.zeros(n)
        self.poss_def = np.zeros(n)
        feature_cols = self.off_feature_cols + self.def_feature_cols
        for game_id, game in games.items():
            gw = game_weight.get(game_id, 1.0)
            if gw <= 0:
                continue
            columns: dict[int, int] = {c: i for i, c in enumerate(feature_cols)}
            entries = []
            for off_players, def_players, home, y, w in game["rows"]:
                oi = [index[p] for p in off_players]
                di = [index[p] for p in def_players]
                cols = oi + [n + i for i in di] + [self.season_cols[game["season"]]]
                if home:
                    cols.append(2 * n)
                fvals = (np.concatenate([self.f_off[oi].sum(axis=0), self.f_def[di].sum(axis=0)])
                         if feature_cols else None)
                entries.append((cols, fvals, y, w * gw))
                for i in oi:
                    self.poss_off[i] += w
                for i in di:
                    self.poss_def[i] += w
            for cols, _, _, _ in entries:
                for c in cols:
                    columns.setdefault(c, len(columns))
            x = np.zeros((len(entries), len(columns)))
            yv = np.empty(len(entries))
            wv = np.empty(len(entries))
            nf = len(feature_cols)
            for r, (cols, fvals, y, w) in enumerate(entries):
                x[r, [columns[c] for c in cols]] = 1.0
                if nf:
                    x[r, :nf] = fvals
                yv[r] = y
                wv[r] = w
            xw = x * wv[:, None]
            self.blocks[game_id] = (np.array(list(columns)), x.T @ xw, xw.T @ yv, float(wv @ (yv * yv)), float(wv.sum()))

    def player_values(self, beta) -> tuple[np.ndarray, np.ndarray]:
        """Total offense and defense coefficients per player (box-score part + residual)."""
        n = self.n_players
        off, dfn = beta[:n].copy(), beta[n: 2 * n].copy()
        if self.n_off_features:
            off += self.f_off @ beta[self.off_feature_cols]
        if self.n_def_features:
            dfn += self.f_def @ beta[self.def_feature_cols]
        return off, dfn

    def accumulate(self, counts: dict[str, int]):
        a = np.zeros((self.size, self.size))
        b = np.zeros(self.size)
        for game_id, count in counts.items():
            if count == 0 or game_id not in self.blocks:
                continue
            cols, xtwx, xtwy, _, _ = self.blocks[game_id]
            a[np.ix_(cols, cols)] += count * xtwx
            b[cols] += count * xtwy
        return a, b

    def solve(self, a, b, lam: float):
        penalty = np.where(self.penalized, lam, 1e-6)
        return np.linalg.solve(a + np.diag(penalty), b)

    def sse(self, beta, game_ids) -> tuple[float, float]:
        total, weight = 0.0, 0.0
        for game_id in game_ids:
            cols, xtwx, xtwy, ytwy, wsum = self.blocks[game_id]
            bl = beta[cols]
            total += ytwy - 2 * bl @ xtwy + bl @ xtwx @ bl
            weight += wsum
        return total, weight


def choose_lambda(design: Design, rng) -> tuple[float, dict]:
    game_ids = list(design.blocks)
    rng.shuffle(game_ids)
    folds = [game_ids[i::FOLDS] for i in range(FOLDS)]
    scores = {}
    for lam in LAMBDA_GRID:
        total, weight = 0.0, 0.0
        for fold in folds:
            held = set(fold)
            a, b = design.accumulate({g: 0 if g in held else 1 for g in game_ids})
            beta = design.solve(a, b, lam)
            s, w = design.sse(beta, fold)
            total += s
            weight += w
        scores[lam] = total / weight
    best = min(scores, key=scores.get)
    return best, scores


def fit_scope(design: Design, lam: float, bootstrap: int, rng) -> dict:
    game_ids = list(design.blocks)
    a, b = design.accumulate({g: 1 for g in game_ids})
    beta = design.solve(a, b, lam)
    n = design.n_players
    draws = []
    for _ in range(bootstrap):
        sample = rng.integers(0, len(game_ids), len(game_ids))
        counts = defaultdict(int)
        for i in sample:
            counts[game_ids[i]] += 1
        a_b, b_b = design.accumulate(counts)
        draws.append(np.concatenate(design.player_values(design.solve(a_b, b_b, lam))))
    draws = np.array(draws) if draws else np.zeros((0, 2 * n))
    off, dfn = design.player_values(beta)
    dfn = -dfn
    result = {"beta": beta, "orapm": off, "drapm": dfn, "rapm": off + dfn, "home": beta[2 * n]}
    if design.n_off_features or design.n_def_features:
        result["gamma_off"] = beta[design.off_feature_cols]
        result["gamma_def"] = beta[design.def_feature_cols]
    if len(draws):
        o_d, d_d = draws[:, :n], -draws[:, n:]
        r_d = o_d + d_d
        result.update({
            "orapm_se": o_d.std(axis=0, ddof=1), "drapm_se": d_d.std(axis=0, ddof=1), "rapm_se": r_d.std(axis=0, ddof=1),
        })
        result["rapm_ci_low"] = result["rapm"] - Z90 * result["rapm_se"]
        result["rapm_ci_high"] = result["rapm"] + Z90 * result["rapm_se"]
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--bootstrap", type=int, default=200)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--prior", choices=["none", "box"], default="box",
                        help="shrink towards 0 (none) or towards the box-score prediction (box)")
    args = parser.parse_args()

    connection = connect(args.database)
    lineup_players = load_lineup_players(connection)
    games = load_segments(connection, lineup_players)
    names = dict(connection.execute("SELECT player_id, canonical_name FROM players"))
    rng = np.random.default_rng(SEED)
    box = load_box_features(connection) if args.prior == "box" else None

    by_league_season = defaultdict(list)
    for game_id, game in games.items():
        by_league_season[(game["league"], game["season"])].append(game_id)

    scopes = []
    for (league, season), ids in sorted(by_league_season.items()):
        scopes.append(("season", league, season, {g: 1.0 for g in ids}, [season], {season: 1.0}))
    for league in sorted({l for l, _ in by_league_season}):
        seasons = sorted(s for l, s in by_league_season if l == league)
        latest = seasons[-1]
        weights = {}
        season_weights = {}
        for season in seasons:
            age = seasons.index(latest) - seasons.index(season)
            season_weights[season] = DECAY ** age
            for g in by_league_season[(league, season)]:
                weights[g] = DECAY ** age
        scopes.append(("multi", league, latest, weights, seasons, season_weights))

    output = []
    for scope, league, season, weights, intercepts, season_weights in scopes:
        subset = {g: games[g] for g in weights}
        features = scope_features(box, league, season_weights) if box is not None else None
        design = Design(subset, weights, intercepts, features, len(OFF_FEATURES), len(DEF_FEATURES))
        lam, cv = choose_lambda(design, rng)
        fit = fit_scope(design, lam, args.bootstrap, rng)
        label = f"{scope} {league} {season}"
        baseline = cv[max(LAMBDA_GRID)]
        print(f"{label}: CV MSE by lambda {{{', '.join(f'{k}: {v:.0f}' for k, v in cv.items())}}}")
        print(f"{label}: games {len(subset)}, players {design.n_players}, lambda {lam}, "
              f"CV MSE {cv[lam]:.0f} (vs {baseline:.0f} at lambda {max(LAMBDA_GRID)}), home {fit['home']:+.2f}")
        if "gamma_off" in fit:
            print(f"{label}: box weights offense " + ", ".join(f"{n} {v:+.2f}" for n, v in zip(OFF_FEATURES, fit["gamma_off"]))
                  + " | defense (points allowed) " + ", ".join(f"{n} {v:+.2f}" for n, v in zip(DEF_FEATURES, fit["gamma_def"])))
        order = np.argsort(-fit["rapm"])
        eligible = [i for i in order if design.poss_off[i] + design.poss_def[i] >= 2000]
        for i in eligible[:5]:
            ci = (f" [{fit['rapm_ci_low'][i]:+.1f}, {fit['rapm_ci_high'][i]:+.1f}]" if "rapm_ci_low" in fit else "")
            print(f"    {names.get(design.players[i], design.players[i])}: {fit['rapm'][i]:+.1f}{ci}  "
                  f"(O {fit['orapm'][i]:+.1f}, D {fit['drapm'][i]:+.1f}, poss {design.poss_off[i] + design.poss_def[i]:.0f})")
        for i in range(design.n_players):
            output.append((
                int(design.players[i]), scope, league, season, float(lam), args.bootstrap,
                round(float(design.poss_off[i]), 1), round(float(design.poss_def[i]), 1),
                float(fit["orapm"][i]), float(fit["drapm"][i]), float(fit["rapm"][i]),
                *(float(fit[k][i]) if k in fit else None for k in ("orapm_se", "drapm_se", "rapm_se", "rapm_ci_low", "rapm_ci_high")),
            ))

    if args.dry_run:
        print("dry run: nothing written")
        return 0
    connection.execute("DROP TABLE IF EXISTS player_rapm")
    connection.commit()
    ensure_schema(connection, {"player_rapm"})
    with connection:
        connection.executemany(
            """
            INSERT INTO player_rapm (player_id, scope, league_id, season_id, lambda, bootstrap_samples,
                off_poss, def_poss, orapm, drapm, rapm, orapm_se, drapm_se, rapm_se, rapm_ci_low, rapm_ci_high)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            output,
        )
    print(f"written: {len(output)} player_rapm rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
