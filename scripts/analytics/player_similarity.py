"""Player similarity search ("plays like") on archetype style profiles.

Each player-profile (player_archetypes, scope 'profile': shrunk, multi-season
pooled) becomes a vector of style features: shot profile, usage, passing,
rebounding, defensive activity and height. Impact (RAPM) and shooting accuracy
are left out on purpose: "plays like" means the same role, not the same quality.
Features are standardized over all profiles with at least MIN_MINUTES, so
height and position are part of the style.

Similarity = 100 * exp(-(d / d0)^2), d = Euclidean distance between the
standardized vectors, d0 = median distance between two random profiles: a
random pair scores about 37, an identical style 100.

Validation (--validate): on single-season rows (scope 'season'), find each
player's NEXT season among all next-season rows. Reports how often the player
himself is the nearest neighbour or in the top 10, against the chance rate.
This measures whether the profile captures something stable about a player.
Height (constant across seasons) helps a player find himself, so --validate
also reports the result without it.

  py scripts/analytics/player_similarity.py "Maidoh"                 # top 10 for the latest profile
  py scripts/analytics/player_similarity.py "Maidoh" --top 20 --season 20242025
  py scripts/analytics/player_similarity.py --validate                # writes data/similarity_report.json
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import random
import sqlite3
import statistics
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DATABASE = ROOT_DIR / "data" / "arc2.db"
REPORT_PATH = ROOT_DIR / "data" / "similarity_report.json"

STYLE_FEATURES = [
    "fg3a_rate", "rim_rate", "midrange_rate", "post_rate", "dunk_rate", "fta_rate",
    "transition_rate", "self_created_rate", "assisted_share",
    "usg_pct", "ast_pct", "orb_pct", "drb_pct", "stl_pct", "blk_pct", "pfd_rate",
    "height_cm",
]
LABELS = {
    "fg3a_rate": "3PA share", "rim_rate": "rim shots", "midrange_rate": "midrange", "post_rate": "post-ups",
    "dunk_rate": "dunks", "fta_rate": "FT rate", "transition_rate": "transition", "self_created_rate": "pull-ups",
    "assisted_share": "assisted makes", "usg_pct": "usage", "ast_pct": "assist %", "orb_pct": "off. rebounds",
    "drb_pct": "def. rebounds", "stl_pct": "steals", "blk_pct": "blocks", "pfd_rate": "fouls drawn",
    "height_cm": "height",
}
OPTIONAL_FEATURES = {"height_cm"}  # often unknown for BNXT/PLK players: compared only when both have it
MIN_MINUTES = 300
LEAGUES = {1: "EstLat", 2: "BNXT", 3: "PLK"}


def load_rows(connection: sqlite3.Connection, scope: str, min_minutes: float) -> list[dict]:
    rows = []
    for player, season, primary, secondary, minutes, features in connection.execute(
            "SELECT player_id, as_of_season_id, primary_archetype, secondary_archetype, minutes, features_json "
            "FROM player_archetypes WHERE scope = ? AND minutes >= ?", (scope, min_minutes)):
        f = json.loads(features)
        if any(f.get(name) is None for name in STYLE_FEATURES if name not in OPTIONAL_FEATURES):
            continue
        rows.append({"player_id": player, "season_id": season, "primary": primary, "secondary": secondary,
                     "minutes": minutes, "f": f})
    return rows


def standardize(rows: list[dict]) -> tuple[dict, dict]:
    mean, sd = {}, {}
    for name in STYLE_FEATURES:
        values = [r["f"][name] for r in rows if r["f"].get(name) is not None]
        mean[name] = statistics.fmean(values)
        sd[name] = statistics.pstdev(values) or 1.0
    for r in rows:
        r["z"] = [None if r["f"].get(name) is None else (r["f"][name] - mean[name]) / sd[name]
                  for name in STYLE_FEATURES]
    return mean, sd


def distance(a: list, b: list) -> float:
    """Euclidean distance over the features both have, scaled up to the full feature count."""
    pairs = [(x, y) for x, y in zip(a, b) if x is not None and y is not None]
    return math.sqrt(sum((x - y) ** 2 for x, y in pairs) * len(a) / len(pairs))


def typical_distance(rows: list[dict], samples: int = 20000, seed: int = 7) -> float:
    rng = random.Random(seed)
    return statistics.median(distance(rng.choice(rows)["z"], rng.choice(rows)["z"]) for _ in range(samples))


def similarity(d: float, d0: float) -> float:
    return 100.0 * math.exp(-(d / d0) ** 2)


def drivers(query: list[float], match: list[float], n: int = 3) -> tuple[list[str], list[str]]:
    """Shared distinctive traits (both clearly above/below average) and the biggest differences."""
    both = [i for i in range(len(STYLE_FEATURES)) if query[i] is not None and match[i] is not None]
    shared = sorted((i for i in both if abs(query[i]) >= 0.75 and query[i] * match[i] > 0),
                    key=lambda i: abs(query[i] - match[i]))
    differ = sorted(both, key=lambda i: -abs(query[i] - match[i]))
    fmt = lambda i: f"{'high' if query[i] > 0 else 'low'} {LABELS[STYLE_FEATURES[i]]}"
    return [fmt(i) for i in shared[:n]], [
        f"{LABELS[STYLE_FEATURES[i]]} ({query[i]:+.1f} vs {match[i]:+.1f})" for i in differ[:n]]


def player_context(connection: sqlite3.Connection) -> tuple[dict, dict]:
    names = dict(connection.execute("SELECT player_id, canonical_name FROM players"))
    teams: dict[tuple, str] = {}
    for player, season, league, team, n in connection.execute(
            """SELECT pg.player_id, g.season_id, g.league_id, COALESCE(t.canonical_name, pg.team_name), COUNT(*)
               FROM player_games pg JOIN games g USING (game_id) LEFT JOIN teams t ON t.team_id = pg.team_id
               GROUP BY 1, 2, 3, 4 ORDER BY 5"""):
        teams[(player, season)] = f"{team} ({LEAGUES.get(league, league)})"  # most games wins (ordered)
    return names, teams


def search(args: argparse.Namespace, connection: sqlite3.Connection) -> int:
    rows = load_rows(connection, "profile", args.min_minutes)
    standardize(rows)
    d0 = typical_distance(rows)
    names, teams = player_context(connection)
    tokens = args.player.casefold().split()
    matches = [r for r in rows if args.player == str(r["player_id"])
               or all(token in str(names.get(r["player_id"], "")).casefold() for token in tokens)]
    if args.season:
        matches = [r for r in matches if r["season_id"] == args.season]
    if not matches:
        print(f"no profile with >= {args.min_minutes:.0f} minutes for {args.player!r}")
        return 1
    players = {r["player_id"] for r in matches}
    if len(players) > 1:
        print("several players match; use the ARC id:")
        for pid in sorted(players):
            print(f"  {pid}  {names.get(pid)}")
        return 1
    query = max(matches, key=lambda r: r["season_id"])
    pid = query["player_id"]
    print(f"{names.get(pid)} (ARC {pid}), profile as of {query['season_id']}, {teams.get((pid, query['season_id']), '')}")
    print(f"  {query['primary']}{' / ' + query['secondary'] if query['secondary'] else ''}, {query['minutes']:.0f} min")
    # one entry per other player: his closest profile season
    best: dict[int, tuple[float, dict]] = {}
    for r in rows:
        if r["player_id"] == pid:
            continue
        d = distance(query["z"], r["z"])
        if r["player_id"] not in best or d < best[r["player_id"]][0]:
            best[r["player_id"]] = (d, r)
    print(f"\n  {'sim':>4}  player, season, team, archetype")
    for d, r in sorted(best.values(), key=lambda item: item[0])[:args.top]:
        shared, differ = drivers(query["z"], r["z"])
        print(f"  {similarity(d, d0):4.0f}  {names.get(r['player_id'])}, {r['season_id']}, "
              f"{teams.get((r['player_id'], r['season_id']), '?')}, {r['primary']}")
        print(f"        shares: {', '.join(shared) or '-'};  differs: {', '.join(differ)}")
    return 0


def validate(connection: sqlite3.Connection, min_minutes: float) -> int:
    global STYLE_FEATURES
    full = STYLE_FEATURES
    result = validate_features(connection, min_minutes)
    STYLE_FEATURES = [name for name in full if name != "height_cm"]
    try:
        print("\nwithout height (constant across seasons, so it flatters the test):")
        result["without_height"] = validate_features(connection, min_minutes)
    finally:
        STYLE_FEATURES = full
    REPORT_PATH.write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(f"report: {REPORT_PATH}")
    return 0


def validate_features(connection: sqlite3.Connection, min_minutes: float) -> dict:
    rows = load_rows(connection, "season", min_minutes)
    standardize(rows)
    by_season: dict[int, list[dict]] = {}
    for r in rows:
        by_season.setdefault(r["season_id"], []).append(r)
    seasons = sorted(by_season)
    ranks, pool_sizes, per_pair = [], [], []
    for this, nxt in zip(seasons, seasons[1:]):
        candidates = by_season[nxt]
        nxt_index = {r["player_id"]: r for r in candidates}
        season_ranks = []
        for r in by_season[this]:
            target = nxt_index.get(r["player_id"])
            if target is None:
                continue
            d_self = distance(r["z"], target["z"])
            rank = 1 + sum(distance(r["z"], c["z"]) < d_self for c in candidates if c is not target)
            season_ranks.append(rank)
            pool_sizes.append(len(candidates))
        ranks += season_ranks
        per_pair.append({"from": this, "to": nxt, "players": len(season_ranks), "pool": len(candidates),
                         "top1": round(sum(k == 1 for k in season_ranks) / max(1, len(season_ranks)), 3),
                         "top10": round(sum(k <= 10 for k in season_ranks) / max(1, len(season_ranks)), 3)})
    n = len(ranks)
    pool = statistics.fmean(pool_sizes)
    report = {
        "method": "single-season style vectors; player's next season ranked among all next-season rows",
        "min_minutes": min_minutes, "features": STYLE_FEATURES, "players": n, "mean_pool": round(pool),
        "top1": round(sum(k == 1 for k in ranks) / n, 3), "top10": round(sum(k <= 10 for k in ranks) / n, 3),
        "median_rank": statistics.median(ranks),
        "median_rank_percentile": round(statistics.median(k / p for k, p in zip(ranks, pool_sizes)), 4),
        "chance_top1": round(1 / pool, 4), "chance_top10": round(10 / pool, 4),
        "by_season_pair": per_pair,
    }
    print(f"{n} player season-pairs, pool about {pool:.0f} players per season")
    print(f"  own next season is the nearest neighbour: {report['top1']:.1%} (chance {report['chance_top1']:.2%})")
    print(f"  own next season in the top 10:            {report['top10']:.1%} (chance {report['chance_top10']:.1%})")
    print(f"  median rank {report['median_rank']} of {pool:.0f} (top {report['median_rank_percentile']:.1%})")
    for row in per_pair:
        print(f"    {row['from']} -> {row['to']}: {row['players']} players, top1 {row['top1']:.1%}, top10 {row['top10']:.1%}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("player", nargs="?", help="name (part) or ARC player id")
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--season", type=int, help="profile as of this season (default: latest)")
    parser.add_argument("--min-minutes", type=float, default=MIN_MINUTES)
    parser.add_argument("--validate", action="store_true")
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE)
    args = parser.parse_args()
    connection = sqlite3.connect(f"file:{args.database}?mode=ro", uri=True)
    if args.validate:
        return validate(connection, args.min_minutes)
    if not args.player:
        parser.error("give a player name, or --validate")
    return search(args, connection)


if __name__ == "__main__":
    sys.exit(main())
