"""Reliability and validation of the analytics layer.

1. Stabilization (split-half reliability). For each rate stat, every player-season's
   games are split at random into two halves; the correlation r between the halves
   across players estimates reliability at the half-season sample size n. Under the
   usual model r = n / (n + k), k = n (1 - r) / r is the sample size at which the
   stat is half signal, half noise. k is also the shrinkage constant:
       shrunk = (n * observed + k * league_mean) / (n + k)
   Averaged over SPLITS random splits. Written to stat_stabilization.
2. Year-to-year correlation of player stats (consecutive seasons, both seasons with
   at least MIN_MINUTES minutes): how much of a stat carries over.
3. RAPM out of sample: cross-validated error of the RAPM model vs a model with only
   the intercept and home court (no player information).

Usage:
  py scripts/analytics/validate_analytics.py                 # print + write stat_stabilization + JSON report
  py scripts/analytics/validate_analytics.py --dry-run
Requires player_game_stats, shot_tags, player_rapm (and numpy).
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_DATABASE_PATH, ROOT_DIR, connect, ensure_schema, load_lineup_players  # noqa: E402
import build_rapm  # noqa: E402

SPLITS = 30
MIN_HALF_DENOMINATOR = 20
MIN_MINUTES = 400
SEED = 7
REPORT_PATH = ROOT_DIR / "data" / "analytics_validation.json"

# stat: (numerator(row), denominator(row), unit of the denominator)
STATS = {
    "ts_pct":      (lambda r: r["pts"] / 2.0, lambda r: r["fga"] + 0.44 * r["fta"], "true shooting attempts"),
    "efg_pct":     (lambda r: r["fgm"] + 0.5 * r["fg3m"], lambda r: r["fga"], "FGA"),
    "fg2_pct":     (lambda r: r["fgm"] - r["fg3m"], lambda r: r["fga"] - r["fg3a"], "2PA"),
    "fg3_pct":     (lambda r: r["fg3m"], lambda r: r["fg3a"], "3PA"),
    "ft_pct":      (lambda r: r["ftm"], lambda r: r["fta"], "FTA"),
    "fg3a_rate":   (lambda r: r["fg3a"], lambda r: r["fga"], "FGA"),
    "fta_rate":    (lambda r: r["fta"], lambda r: r["fga"], "FGA"),
    "usg_pct":     (lambda r: r["fga"] + 0.44 * r["fta"] + r["tov"],
                    lambda r: r["team_fga_on"] + 0.44 * r["team_fta_on"] + r["team_tov_on"], "team plays on floor"),
    "ast_pct":     (lambda r: r["ast"], lambda r: r["team_fgm_on"] - r["fgm"], "teammate FGM on floor"),
    "tov_pct":     (lambda r: r["tov"], lambda r: r["fga"] + 0.44 * r["fta"] + r["tov"], "own plays"),
    "orb_pct":     (lambda r: r["oreb"], lambda r: r["team_oreb_on"] + r["opp_dreb_on"], "offensive rebound chances"),
    "drb_pct":     (lambda r: r["dreb"], lambda r: r["team_dreb_on"] + r["opp_oreb_on"], "defensive rebound chances"),
    "stl_pct":     (lambda r: r["stl"], lambda r: r["def_poss"], "defensive possessions"),
    "blk_pct":     (lambda r: r["blk"], lambda r: r["opp_fg2a_on"], "opponent 2PA on floor"),
    "pf_per_poss": (lambda r: r["pf"], lambda r: (r["off_poss"] + r["def_poss"]) / 2.0, "possessions"),
    "pfd_per_poss": (lambda r: r["pfd"], lambda r: (r["off_poss"] + r["def_poss"]) / 2.0, "possessions"),
    "plus_minus_per_poss": (lambda r: r["team_pts_on"] - r["opp_pts_on"],
                            lambda r: (r["off_poss"] + r["def_poss"]) / 2.0, "possessions"),
}
# from player_game_playmaking (scripts/analytics/build_assists.py), when it exists
PLAYMAKING_STATS = {
    "ast_pts_per_poss":        (lambda r: r["ast_pts"], lambda r: r["off_poss"], "offensive possessions"),
    "points_created_per_poss": (lambda r: r["pts"] + r["ast_pts"], lambda r: r["off_poss"], "offensive possessions"),
    "ast_3pt_share":           (lambda r: r["ast_3pt"], lambda r: r["ast_fg"], "field-goal assists"),
    "ast_rim_share":           (lambda r: r["ast_rim"], lambda r: r["ast_fg"], "field-goal assists"),
    "assisted_pts_share":      (lambda r: r["ast_pts_received"], lambda r: r["pts"], "points"),
}
PLAYMAKING_COLUMNS = ("ast_fg", "ast_pts", "ast_3pt", "ast_rim", "ast_pts_received")
SHOT_STATS = {
    "rim_rate":      ("zone = 'rim'", None, "FGA"),
    "midrange_rate": ("zone = 'midrange'", None, "FGA"),
    "rim_fg_pct":    ("made", "zone = 'rim'", "rim FGA"),
    "midrange_fg_pct": ("made", "zone = 'midrange'", "midrange FGA"),
    "corner3_fg_pct": ("made", "zone = 'corner3'", "corner 3PA"),
    "above_break3_fg_pct": ("made", "zone = 'above_break3'", "above-the-break 3PA"),
    "assisted_rate": ("is_assisted", "made", "made FG"),
    "transition_rate": ("is_transition", None, "FGA"),
}


def player_game_rows(connection) -> list[dict]:
    """player_game_stats rows, with the playmaking columns when player_game_playmaking exists."""
    connection.row_factory = None
    if has_playmaking(connection):
        extra = ", ".join(f"COALESCE(m.{c}, 0) AS {c}" for c in PLAYMAKING_COLUMNS)
        cursor = connection.execute(
            f"SELECT s.*, {extra} FROM player_game_stats s "
            "LEFT JOIN player_game_playmaking m ON m.game_id = s.game_id AND m.player_id = s.player_id")
    else:
        cursor = connection.execute("SELECT * FROM player_game_stats")
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def has_playmaking(connection) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'player_game_playmaking'").fetchone() is not None


def rate_stats(connection) -> dict:
    return {**STATS, **PLAYMAKING_STATS} if has_playmaking(connection) else dict(STATS)


def shot_rows(connection) -> list[dict]:
    rows = []
    for stat, (num_expr, den_expr, _) in SHOT_STATS.items():
        den = f"({den_expr})" if den_expr else "1"
        for player, game, league, season, num, d in connection.execute(
            f"""
            SELECT s.player_id, s.game_id, g.league_id, g.season_id, SUM(({num_expr}) * {den}), SUM({den})
            FROM shot_tags s JOIN games g ON g.game_id = s.game_id
            WHERE s.player_id IS NOT NULL GROUP BY s.player_id, s.game_id
            """
        ):
            rows.append({"stat": stat, "player_id": player, "game_id": game, "league_id": league,
                         "season_id": season, "num": num or 0, "den": d or 0})
    return rows


def split_half(per_player_games: dict, rng) -> dict:
    """per_player_games: (league, player, season) -> list of (num, den). Returns reliability summary."""
    rs, n_halves = [], []
    keys = [k for k, games in per_player_games.items() if len(games) >= 6]
    for _ in range(SPLITS):
        a_rates, b_rates, sizes = [], [], []
        for key in keys:
            games = per_player_games[key]
            mask = rng.random(len(games)) < 0.5
            a = [g for g, m in zip(games, mask) if m]
            b = [g for g, m in zip(games, mask) if not m]
            na, nb = sum(d for _, d in a), sum(d for _, d in b)
            if na < MIN_HALF_DENOMINATOR or nb < MIN_HALF_DENOMINATOR:
                continue
            a_rates.append(sum(n for n, _ in a) / na)
            b_rates.append(sum(n for n, _ in b) / nb)
            sizes.append((na + nb) / 2)
        if len(a_rates) >= 30:
            rs.append(float(np.corrcoef(a_rates, b_rates)[0, 1]))
            n_halves.append(float(np.mean(sizes)))
    if not rs:
        return {}
    r = float(np.mean(rs))
    n = float(np.mean(n_halves))
    k = n * (1 - r) / r if r > 0 else None
    total_num = sum(n_ for games in per_player_games.values() for n_, _ in games)
    total_den = sum(d for games in per_player_games.values() for _, d in games)
    return {"r_half": round(r, 3), "r_half_sd": round(float(np.std(rs)), 3), "n_half_mean": round(n, 1),
            "k_stabilization": None if k is None else round(k, 1), "players": len(a_rates),
            "league_mean": total_num / total_den if total_den else None}


def stabilization(connection, games: list[dict], shots: list[dict], rng) -> list[dict]:
    results = []
    leagues = sorted({g["league_id"] for g in games})
    for league in leagues:
        league_games = [g for g in games if g["league_id"] == league]
        for stat, (num, den, unit) in rate_stats(connection).items():
            per = defaultdict(list)
            for g in league_games:
                d = den(g)
                if d > 0:
                    per[(g["player_id"], g["season_id"])].append((num(g), d))
            summary = split_half(per, rng)
            if summary:
                results.append({"league_id": league, "stat": stat, "denominator": unit, **summary})
        for stat, (_, _, unit) in SHOT_STATS.items():
            per = defaultdict(list)
            for s in shots:
                if s["stat"] == stat and s["league_id"] == league and s["den"] > 0:
                    per[(s["player_id"], s["season_id"])].append((s["num"], s["den"]))
            summary = split_half(per, rng)
            if summary:
                results.append({"league_id": league, "stat": stat, "denominator": unit, **summary})
    return results


def year_to_year(connection, games: list[dict]) -> list[dict]:
    seasons = sorted({g["season_id"] for g in games})
    totals = defaultdict(lambda: defaultdict(float))
    for g in games:
        t = totals[(g["league_id"], g["player_id"], g["season_id"])]
        for key, value in g.items():
            if isinstance(value, (int, float)) and key not in ("player_id", "team_id", "opponent_team_id", "league_id", "season_id", "starter"):
                t[key] += value
    rapm = {(l, p, s): r for p, l, s, r in connection.execute(
        "SELECT player_id, league_id, season_id, rapm FROM player_rapm WHERE scope = 'season'")}
    out = []
    stats = rate_stats(connection)
    for stat in list(stats) + ["rapm"]:
        xs, ys = [], []
        for (league, player, season), t in totals.items():
            if season == seasons[-1] or t["seconds_on"] < MIN_MINUTES * 60:
                continue
            next_season = seasons[seasons.index(season) + 1]
            u = totals.get((league, player, next_season))
            if not u or u["seconds_on"] < MIN_MINUTES * 60:
                continue
            if stat == "rapm":
                a, b = rapm.get((league, player, season)), rapm.get((league, player, next_season))
            else:
                num, den, _ = stats[stat]
                a = num(t) / den(t) if den(t) else None
                b = num(u) / den(u) if den(u) else None
            if a is not None and b is not None:
                xs.append(a)
                ys.append(b)
        if len(xs) >= 20:
            out.append({"stat": stat, "pairs": len(xs), "r": round(float(np.corrcoef(xs, ys)[0, 1]), 3)})
    return out


def rapm_out_of_sample(connection) -> list[dict]:
    lineup_players = load_lineup_players(connection)
    games = build_rapm.load_segments(connection, lineup_players)
    by_season = defaultdict(list)
    for game_id, game in games.items():
        by_season[(game["league"], game["season"])].append(game_id)
    rng = np.random.default_rng(SEED)
    out = []
    original_grid = build_rapm.LAMBDA_GRID
    try:
        for (league, season), ids in sorted(by_season.items()):
            design = build_rapm.Design({g: games[g] for g in ids}, {g: 1.0 for g in ids}, [season])
            build_rapm.LAMBDA_GRID = original_grid + [1e12]   # 1e12 = no player information
            _, cv = build_rapm.choose_lambda(design, rng)
            best = min(original_grid, key=lambda l: cv[l])
            baseline = cv[1e12]
            out.append({"league_id": league, "season_id": season, "lambda": best,
                        "cv_mse": round(cv[best], 1), "baseline_mse": round(baseline, 1),
                        "out_of_sample_r2_pct": round(100 * (1 - cv[best] / baseline), 3)})
    finally:
        build_rapm.LAMBDA_GRID = original_grid
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--output", default=str(REPORT_PATH))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    connection = connect(args.database)
    rng = np.random.default_rng(SEED)
    games = player_game_rows(connection)
    shots = shot_rows(connection)

    stab = stabilization(connection, games, shots, rng)
    print("STABILIZATION (k = sample size where the stat is half signal; shrink with weight n / (n + k))")
    for row in sorted(stab, key=lambda r: (r["k_stabilization"] is None, r["k_stabilization"] or 0)):
        print(f"  {row['stat']:20s} r_half {row['r_half']:+.2f} at {row['n_half_mean']:7.1f} {row['denominator']:28s} "
              f"-> k = {row['k_stabilization']}")
    yoy = year_to_year(connection, games)
    print(f"YEAR TO YEAR (both seasons >= {MIN_MINUTES} min)")
    for row in sorted(yoy, key=lambda r: -r["r"]):
        print(f"  {row['stat']:20s} r = {row['r']:+.2f}  ({row['pairs']} player pairs)")
    oos = rapm_out_of_sample(connection)
    print("RAPM OUT OF SAMPLE (5-fold, whole games held out)")
    for row in oos:
        print(f"  {row['season_id']}: lambda {row['lambda']}, error {row['cv_mse']} vs {row['baseline_mse']} "
              f"without players -> {row['out_of_sample_r2_pct']} % of variance explained")

    Path(args.output).write_text(json.dumps({"stabilization": stab, "year_to_year": yoy, "rapm_out_of_sample": oos},
                                            indent=2), encoding="utf-8")
    print(f"report: {args.output}")
    if args.dry_run:
        print("dry run: stat_stabilization not written")
        return 0
    connection.execute("DROP TABLE IF EXISTS stat_stabilization")
    connection.commit()
    ensure_schema(connection, {"stat_stabilization"})
    with connection:
        connection.executemany(
            "INSERT INTO stat_stabilization (league_id, stat, denominator, k_stabilization, r_half, r_half_sd, "
            "n_half_mean, players, league_mean) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(r["league_id"], r["stat"], r["denominator"], r["k_stabilization"], r["r_half"], r["r_half_sd"],
              r["n_half_mean"], r["players"], r["league_mean"]) for r in stab],
        )
    print(f"written: {len(stab)} stat_stabilization rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
