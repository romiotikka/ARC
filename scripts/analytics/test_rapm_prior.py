"""Does the box-score prior make RAPM better? Next-season prediction test.

For every league and every season t that has a following season t+1:
  1. Fit RAPM on data up to season t, once plain (shrunk towards 0) and once with the box-score
     prior (shrunk towards the box-score prediction, build_rapm.Design with features). Box-score
     features come only from the same seasons as the fit. lambda by the usual game-level CV.
     Two scopes: "season" (season t only) and "multi" (all seasons <= t, older ones down-weighted).
  2. Predict every possession segment of season t+1 from the ten players' values. Players not
     seen up to season t count 0 in both models. An offset and a home term are fitted on t+1 for
     each model and for the baseline (players ignored), so only the player values are compared.
  3. Score = share of the baseline's squared error removed (gain, %), overall and on segments
     where at least one player had < 1,000 possessions up to t (where the prior should help).
     The box - plain difference gets a 90 % interval from a bootstrap of the t+1 games.

Nothing is written to the database. Report: data/rapm_prior_report.json.
Usage: py scripts/analytics/test_rapm_prior.py [--league 1] [--bootstrap 1000]
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import sys
import time

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_rapm import (DECAY, DEF_FEATURES, OFF_FEATURES, SEED, Design, choose_lambda, fit_scope,  # noqa: E402
                        load_box_features, load_segments, scope_features)
from common import DEFAULT_DATABASE_PATH, ROOT_DIR, connect, load_lineup_players  # noqa: E402

REPORT_PATH = ROOT_DIR / "data" / "rapm_prior_report.json"
LOW_POSS = 1000.0


def fitted_values(design: Design, rng) -> tuple[dict, dict, float, dict]:
    lam, _ = choose_lambda(design, rng)
    fit = fit_scope(design, lam, 0, rng)
    off_coef, def_coef = design.player_values(fit["beta"])
    values = {p: (off_coef[i], def_coef[i]) for i, p in enumerate(design.players)}
    poss = {p: design.poss_off[i] + design.poss_def[i] for i, p in enumerate(design.players)}
    gammas = {}
    if "gamma_off" in fit:
        gammas = {"offense": dict(zip(OFF_FEATURES, map(float, fit["gamma_off"]))),
                  "defense_points_allowed": dict(zip(DEF_FEATURES, map(float, fit["gamma_def"])))}
    return values, poss, lam, gammas


def per_game_sse(test_games: dict, models: dict[str, dict]) -> tuple[list[str], dict[str, np.ndarray]]:
    """Per test game: weighted SSE for each model after fitting offset + home on the whole test season."""
    rows = [(g, off, dfn, home, y, w) for g, game in test_games.items() for off, dfn, home, y, w in game["rows"]]
    w = np.array([r[5] for r in rows])
    y = np.array([r[4] for r in rows])
    home = np.array([r[3] for r in rows], dtype=float)
    game_ids = sorted(test_games)
    gidx = {g: i for i, g in enumerate(game_ids)}
    gi = np.array([gidx[r[0]] for r in rows])
    x = np.column_stack([np.ones(len(rows)), home])
    sse = {}
    for name, values in models.items():
        pred = np.array([sum(values.get(p, (0.0, 0.0))[0] for p in r[1]) + sum(values.get(p, (0.0, 0.0))[1] for p in r[2])
                         for r in rows]) if values is not None else np.zeros(len(rows))
        target = y - pred
        coef = np.linalg.lstsq(x * np.sqrt(w)[:, None], target * np.sqrt(w), rcond=None)[0]
        resid = target - x @ coef
        sse[name] = np.bincount(gi, weights=w * resid * resid, minlength=len(game_ids))
    return game_ids, sse


def gain(sse_model: np.ndarray, sse_base: np.ndarray) -> float:
    return 100.0 * (1.0 - sse_model.sum() / sse_base.sum())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--league", type=int, action="append", help="only these league ids")
    parser.add_argument("--bootstrap", type=int, default=1000)
    args = parser.parse_args()
    started = time.time()
    connection = connect(args.database, read_only=True)
    print("loading segments and box-score features ...", flush=True)
    games = load_segments(connection, load_lineup_players(connection))
    box = load_box_features(connection)
    rng = np.random.default_rng(SEED)

    by_league_season = defaultdict(list)
    for game_id, game in games.items():
        by_league_season[(game["league"], game["season"])].append(game_id)
    leagues = sorted({l for l, _ in by_league_season if not args.league or l in args.league})
    results = []
    totals = defaultdict(lambda: defaultdict(list))   # scope -> name -> per-game sse arrays (all tests)
    for league in leagues:
        seasons = sorted(s for l, s in by_league_season if l == league)
        for t, t_next in zip(seasons, seasons[1:]):
            test_games = {g: games[g] for g in by_league_season[(league, t_next)]}
            for scope in ("season", "multi"):
                train_seasons = [t] if scope == "season" else [s for s in seasons if s <= t]
                season_weights = {s: DECAY ** (train_seasons.index(t) - train_seasons.index(s)) for s in train_seasons}
                weights = {g: season_weights[s] for s in train_seasons for g in by_league_season[(league, s)]}
                subset = {g: games[g] for g in weights}
                plain, poss, lam_plain, _ = fitted_values(Design(subset, weights, train_seasons), rng)
                features = scope_features(box, league, season_weights)
                boxed, _, lam_box, gammas = fitted_values(
                    Design(subset, weights, train_seasons, features, len(OFF_FEATURES), len(DEF_FEATURES)), rng)
                game_ids, sse = per_game_sse(test_games, {"base": None, "plain": plain, "box": boxed})
                # segments involving a low-sample player (< LOW_POSS up to t, seen at least once)
                low_games = {g: {**games[g], "rows": [r for r in games[g]["rows"]
                                                       if any(0 < poss.get(p, 0) < LOW_POSS for p in r[0] + r[1])]}
                             for g in test_games}
                low_games = {g: v for g, v in low_games.items() if v["rows"]}
                _, sse_low = per_game_sse(low_games, {"base": None, "plain": plain, "box": boxed})
                diff = []
                for _ in range(args.bootstrap):
                    i = rng.integers(0, len(game_ids), len(game_ids))
                    diff.append(gain(sse["box"][i], sse["base"][i]) - gain(sse["plain"][i], sse["base"][i]))
                row = {
                    "league": league, "train_up_to": t, "test_season": t_next, "scope": scope,
                    "test_games": len(game_ids), "lambda_plain": lam_plain, "lambda_box": lam_box,
                    "gain_plain": gain(sse["plain"], sse["base"]), "gain_box": gain(sse["box"], sse["base"]),
                    "gain_plain_low_sample": gain(sse_low["plain"], sse_low["base"]),
                    "gain_box_low_sample": gain(sse_low["box"], sse_low["base"]),
                    "box_minus_plain_90": [float(np.percentile(diff, 5)), float(np.percentile(diff, 95))] if diff else None,
                    "box_weights": gammas,
                }
                results.append(row)
                for name in ("base", "plain", "box"):
                    totals[scope][name].append(sse[name])
                ci = row["box_minus_plain_90"]
                print(f"league {league} {scope:6} {t}->{t_next}: gain plain {row['gain_plain']:+.2f}% "
                      f"box {row['gain_box']:+.2f}%  (diff 90% [{ci[0]:+.2f}, {ci[1]:+.2f}])  "
                      f"low-sample segments: plain {row['gain_plain_low_sample']:+.2f}% box {row['gain_box_low_sample']:+.2f}%  "
                      f"lambda {lam_plain}/{lam_box}", flush=True)

    summary = {}
    for scope, parts in totals.items():
        base, plain, boxed = (np.concatenate(parts[n]) for n in ("base", "plain", "box"))
        diff = []
        for _ in range(args.bootstrap):
            i = rng.integers(0, len(base), len(base))
            diff.append(gain(boxed[i], base[i]) - gain(plain[i], base[i]))
        summary[scope] = {"gain_plain": gain(plain, base), "gain_box": gain(boxed, base),
                          "box_minus_plain_90": [float(np.percentile(diff, 5)), float(np.percentile(diff, 95))] if diff else None,
                          "test_games": int(len(base))}
        s = summary[scope]
        print(f"ALL {scope}: gain plain {s['gain_plain']:+.2f}%  box {s['gain_box']:+.2f}%  "
              f"box - plain 90% [{s['box_minus_plain_90'][0]:+.2f}, {s['box_minus_plain_90'][1]:+.2f}]  ({s['test_games']} test games)")
    REPORT_PATH.write_text(json.dumps({"generated": datetime.now().isoformat(timespec="seconds"),
                                       "summary": summary, "results": results,
                                       "runtime_minutes": (time.time() - started) / 60}, indent=2), encoding="utf-8")
    print(f"written {REPORT_PATH}; done in {(time.time() - started) / 60:.0f} min")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
