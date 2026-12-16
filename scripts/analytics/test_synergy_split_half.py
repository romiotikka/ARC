"""Leak-free in-season synergy test: archetypes from one half of the games, results from the other.

Why: a season's archetype labels are computed from the same games whose results the synergy model
predicts, so a player's good or bad stretch moves both his label and the outcome. Tests that use
same-season labels (including the label-shuffle permutation test) cannot rule this out.

Design:
  1. Within each season, games are sorted by date and split alternately into half A and half B.
  2. Archetypes are rebuilt (build_archetypes.build) on a temporary database that holds only the
     games of one half, for every season (profiles pool earlier seasons' games of the same half).
     RAPM is left out of these builds (it would carry the other games' results), so the
     impact-based archetypes (Two-way, Lockdown defender) and the RAPM path of 3-and-D are off.
  3. Each possession segment gets the labels built from the OTHER half of its season
     ("cross-half": the labels never saw the game being predicted).
  4. RAPM + archetype pairs, 5-fold cross-validation with whole games held out, against
     players-only RAPM. 90 % interval from a game bootstrap of the held-out errors.
  5. Controls with the same model: labels from the SAME half (leaky) and from ALL games
     without RAPM (leaky, as in analyze_synergy.py).
  6. Permutation test for the cross-half labels: labels shuffled between players of the same
     season (separately in each half's label set), same CV.

Usage:
  py scripts/analytics/test_synergy_split_half.py                    # about 30-60 min
  py scripts/analytics/test_synergy_split_half.py --permutations 19  # quicker
Writes data/synergy_split_half_report.json; the database is only read.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
from itertools import combinations
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time

import numpy as np
from scipy import sparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_archetypes  # noqa: E402
from analyze_synergy import Base, Ridge, game_bootstrap_gain, load_rows, mse  # noqa: E402
from common import DEFAULT_DATABASE_PATH, ROOT_DIR, connect, load_lineup_players  # noqa: E402

SEED = 20261212
PLAYER_LAMBDA = 1000
PAIR_PLAYER_LAMBDA = 2000
PAIR_LAMBDAS = [10000, 20000, 50000]
TABLES_FILTERED = {           # table -> how its rows link to a game
    "player_game_stats": "game_id",
    "shot_tags": "game_id",
    "lineup_segments": "game_id",
}
TABLES_COPIED = ["players", "lineups", "stat_stabilization"]
REPORT_PATH = ROOT_DIR / "data" / "synergy_split_half_report.json"


def log(message: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


def game_halves(connection) -> dict:
    """game_id -> 0/1, alternating by date within each season."""
    halves, by_season = {}, defaultdict(list)
    for game_id, season, date in connection.execute("SELECT game_id, season_id, game_date FROM games"):
        by_season[season].append((date or "", game_id))
    for season, games in by_season.items():
        for i, (_, game_id) in enumerate(sorted(games)):
            halves[game_id] = i % 2
    return halves


def labels_from_games(source: Path, game_ids, with_rapm: bool = False) -> dict:
    """Rebuild archetypes on a temporary database holding only the given games."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "subset.db"
        conn = sqlite3.connect(path)
        conn.execute("ATTACH DATABASE ? AS src", (str(source.resolve()),))
        conn.execute("CREATE TABLE keep_games (game_id TEXT PRIMARY KEY)")
        conn.executemany("INSERT INTO keep_games VALUES (?)", [(str(g),) for g in game_ids])
        conn.execute("CREATE TABLE games AS SELECT * FROM src.games WHERE CAST(game_id AS TEXT) IN (SELECT game_id FROM keep_games)")
        for table, column in TABLES_FILTERED.items():
            conn.execute(f"CREATE TABLE {table} AS SELECT * FROM src.{table} "
                         f"WHERE CAST({column} AS TEXT) IN (SELECT game_id FROM keep_games)")
        for table in TABLES_COPIED:
            conn.execute(f"CREATE TABLE {table} AS SELECT * FROM src.{table}")
        if with_rapm:
            conn.execute("CREATE TABLE player_rapm AS SELECT * FROM src.player_rapm")
        else:
            conn.execute("CREATE TABLE player_rapm AS SELECT * FROM src.player_rapm WHERE 0")
        conn.commit()
        conn.execute("DETACH DATABASE src")
        rows = build_archetypes.build(conn)
        conn.close()
    return {(r["player_id"], r["as_of_season_id"]): r["primary"] for r in rows if r["scope"] == "profile"}


def pair_matrix(base: Base, labels_for_row, names=None):
    """Offense and defense archetype-pair columns; labels_for_row(k) gives the label dict for row k."""
    sets = []
    for k, r in enumerate(base.rows):
        lab = labels_for_row(k)
        pairs = []
        for lineup in (r[3], r[4]):
            got = sorted(lab[(p, r[1])] for p in lineup if (p, r[1]) in lab)
            pairs.append({f"{a} + {b}" for a, b in combinations(got, 2)})
        sets.append(pairs)
    if names is None:
        names = sorted({q for a, b in sets for q in a | b})
    index = {q: i for i, q in enumerate(names)}
    m = len(names)
    ri, ci = [], []
    for k, (off_pairs, def_pairs) in enumerate(sets):
        for q in off_pairs:
            ri.append(k)
            ci.append(index[q])
        for q in def_pairs:
            ri.append(k)
            ci.append(m + index[q])
    return sparse.csr_matrix((np.ones(len(ci)), (ri, ci)), shape=(len(base.rows), 2 * m)), names


def shuffle(labels: dict, rng) -> dict:
    by_season = defaultdict(list)
    for (p, s) in labels:
        by_season[s].append(p)
    out = {}
    for s, players in by_season.items():
        values = [labels[(p, s)] for p in players]
        rng.shuffle(values)
        out.update({(p, s): v for p, v in zip(players, values)})
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--permutations", type=int, default=99)
    parser.add_argument("--bootstrap", type=int, default=1000)
    args = parser.parse_args()
    started = time.monotonic()
    rng = np.random.default_rng(SEED)
    source = Path(args.database)
    connection = connect(source, read_only=True)

    halves = game_halves(connection)
    log(f"{len(halves)} games split into halves A ({sum(1 for h in halves.values() if h == 0)}) "
        f"and B ({sum(1 for h in halves.values() if h == 1)})")
    log("rebuilding archetypes from half A, half B and all games (no RAPM)")
    lab = {}
    for name, games in (("A", [g for g, h in halves.items() if h == 0]),
                        ("B", [g for g, h in halves.items() if h == 1]),
                        ("all", list(halves))):
        lab[name] = labels_from_games(source, games)
        log(f"  {name}: {len(lab[name])} player-season labels")
    lab["current"] = {(p, s): a for p, s, a in connection.execute(
        "SELECT player_id, as_of_season_id, primary_archetype FROM player_archetypes WHERE scope = 'profile'")}

    # label agreement between halves: how stable is a label built from half the games
    common = [k for k in lab["A"] if k in lab["B"]]
    agreement = float(np.mean([lab["A"][k] == lab["B"][k] for k in common])) if common else float("nan")
    log(f"  same primary archetype from half A and half B: {100 * agreement:.0f} % of {len(common)} player-seasons")

    log("loading possession segments")
    rows = load_rows(connection, load_lineup_players(connection))
    base = Base(rows)
    row_half = np.array([halves[r[0]] for r in rows])
    log(f"  {len(rows)} segments, {base.n} players, {len(base.unique_games)} games")

    variants = {
        "cross_half": lambda k: lab["B"] if row_half[k] == 0 else lab["A"],
        "same_half": lambda k: lab["A"] if row_half[k] == 0 else lab["B"],
        "all_games_no_rapm": lambda k: lab["all"],
        "current_labels": lambda k: lab["current"],
    }
    player_only = Ridge(base)
    e0 = player_only.cv_errors(PLAYER_LAMBDA, 0)
    report = {"generated": datetime.now().isoformat(timespec="seconds"), "segments": len(rows),
              "label_agreement_between_halves": agreement, "variants": {},
              "settings": {"permutations": args.permutations, "bootstrap": args.bootstrap}}
    best_lambda = None
    for name, labels_for_row in variants.items():
        P, names = pair_matrix(base, labels_for_row)
        model = Ridge(base, P)
        result = {"pairs": len(names), "by_pair_lambda": {}}
        for lq in PAIR_LAMBDAS:
            e1 = model.cv_errors(PAIR_PLAYER_LAMBDA, lq)
            lo, hi = game_bootstrap_gain(base, e0, e1, args.bootstrap, rng)
            result["by_pair_lambda"][str(lq)] = {"gain": mse(base, e0) - mse(base, e1), "ci90": [lo, hi]}
            log(f"  {name:18s} pair lambda {lq:6d}: gain {mse(base, e0) - mse(base, e1):+.2f} ({lo:+.2f} .. {hi:+.2f})")
        report["variants"][name] = result
        if name == "cross_half":
            best_lambda = max(PAIR_LAMBDAS, key=lambda lq: result["by_pair_lambda"][str(lq)]["gain"])

    log(f"permutation test, cross-half labels, pair lambda {best_lambda}, {args.permutations} shuffles")
    real = report["variants"]["cross_half"]["by_pair_lambda"][str(best_lambda)]["gain"]
    null = []
    t0 = time.monotonic()
    for i in range(args.permutations):
        shuffled_a, shuffled_b = shuffle(lab["A"], rng), shuffle(lab["B"], rng)
        P, _ = pair_matrix(base, lambda k: shuffled_b if row_half[k] == 0 else shuffled_a)
        null.append(mse(base, e0) - mse(base, Ridge(base, P).cv_errors(PAIR_PLAYER_LAMBDA, best_lambda)))
        if (i + 1) % 10 == 0 or i == 0:
            eta = (time.monotonic() - t0) / (i + 1) * (args.permutations - i - 1)
            log(f"  {i + 1}/{args.permutations}: max shuffled gain so far {max(null):+.2f} (about {eta / 60:.0f} min left)")
    p = (1 + sum(g >= real for g in null)) / (1 + len(null))
    report["permutation_cross_half"] = {"pair_lambda": best_lambda, "real_gain": real, "null_mean": float(np.mean(null)),
                                        "null_p95": float(np.percentile(null, 95)), "null_max": float(max(null)),
                                        "p_value": p}
    log(f"  real gain {real:+.2f}; shuffled mean {np.mean(null):+.2f}, 95th pct {np.percentile(null, 95):+.2f}, "
        f"max {max(null):+.2f}; p = {p:.3f}")
    report["runtime_minutes"] = (time.monotonic() - started) / 60
    REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    log(f"written {REPORT_PATH}; done in {report['runtime_minutes']:.0f} min")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
