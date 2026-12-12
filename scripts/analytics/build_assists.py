"""Who assisted whom: assist_links, player_game_playmaking, assist_pairs.

1. assist_links: one row per assist event, linked to the basket it set up through the assist's
   previousAction. Field-goal assists take location and context from shot_tags. Free-throw assists
   (the passer is credited when the shooter is fouled and makes a free throw; LiveStats links them to
   the first made free throw of the trip) are worth the made free throws of that trip. And-one free
   throws are not assist points.
2. player_game_playmaking: per player and game, assists by type and zone, assist points, assists and
   assisted points received. Every player_game_stats row is present (zeros), with pts and off_poss
   copied so the season view needs no join.
3. assist_pairs: per team-season and ordered pair passer -> scorer, offensive possessions together,
   assists, assist points, and passer-scorer chemistry:

     assists(A -> B) ~ Poisson(shared_poss(A, B) * exp(passer_A + scorer_B))

   fitted per team-season. passer_A is how much A assists anybody, scorer_B how much B finishes
   anybody's passes; the expected count also accounts for how long the two share the floor.
   chemistry = assists / expected beyond that, shrunk by empirical Bayes: true multipliers are taken as
   Gamma(s, s) (mean 1), s by method of moments from the over-dispersion of all pairs of the league,
   posterior mean (assists + s) / (expected + s). With no over-dispersion every pair is 1.

   Tests (report data/assist_report.json):
   - split half: games of each team-season split at random, model fitted in each half separately,
     log ratio of the pair in one half vs the other (pairs with >= MIN_EXPECTED expected assists in
     both halves); 90 % interval from a bootstrap over team-seasons;
   - season to season: same pair, same team, consecutive seasons, each season fitted on its own.

Usage:
  py scripts/analytics/build_assists.py            # rebuild the tables + report
  py scripts/analytics/build_assists.py --dry-run  # build, validate, report; write no tables
Requires possessions, possession_segments, shot_tags and player_game_stats.
"""

from __future__ import annotations

import argparse
import bisect
from collections import Counter, defaultdict
import json
import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    DEFAULT_DATABASE_PATH, ROOT_DIR, connect, ensure_schema, load_lineup_players, subtype_sql,
)
from build_shot_tags import load_game_events  # noqa: E402

REPORT_PATH = ROOT_DIR / "data" / "assist_report.json"
SEED = 11
SPLITS = 20
BOOTSTRAP = 500
MIN_EXPECTED = 3.0          # expected assists in each half for the split-half test
MIN_EXPECTED_SEASON = 5.0   # expected assists in each season for the season-to-season test
IPF_ITERATIONS = 200
ZONES = ("rim", "paint", "midrange", "corner3", "above_break3")


# ---------------------------------------------------------------- links

def link_game(connection, game_id: str, league: int, season: int, join: str, subtype: str,
              problems: Counter) -> list[tuple]:
    events = load_game_events(connection, game_id, join, subtype)
    by_action = {e["action_number"]: e for e in events}
    shots = {row[0]: row for row in connection.execute(
        "SELECT action_number, event_id, possession_id, shot_type, shot_subtype, zone, points, made, "
        "is_transition, seconds_into_possession, is_garbage_time FROM shot_tags WHERE game_id = ?", (game_id,))}
    possessions = connection.execute(
        "SELECT possession_id, offense_team_id, start_action_number, is_garbage_time FROM possessions "
        "WHERE game_id = ? ORDER BY possession_number", (game_id,)).fetchall()
    position_of = {e["action_number"]: e["position"] for e in events}
    starts, poss = [], []
    for possession_id, offense, start_action, garbage in possessions:
        if start_action in position_of:
            starts.append(position_of[start_action])
            poss.append((possession_id, str(offense), garbage))

    rows = []
    for a in events:
        if a["type"] != "assist":
            continue
        target = by_action.get(a["previous"]) if a["previous"] is not None else None
        if target is None:
            problems["no_target"] += 1
            continue
        if target["team_id"] != a["team_id"]:
            problems["target_other_team"] += 1
            continue
        if not a["player_id"] or not target["player_id"]:
            problems["unknown_player"] += 1
            continue
        if a["player_id"] == target["player_id"]:
            problems["self_assist"] += 1
            continue
        if target["type"] in ("2pt", "3pt"):
            shot = shots.get(target["action_number"])
            if shot is None or not shot[7]:
                problems["fg_not_made_or_untagged"] += 1
                continue
            rows.append((a["event_id"], game_id, league, season, int(a["team_id"]), shot[2], int(a["player_id"]),
                         int(target["player_id"]), shot[1], "fg", shot[3], shot[5], shot[4], shot[6],
                         shot[8], shot[9], shot[10]))
        elif target["type"] == "freethrow":
            if target["result"] != "made":
                problems["ft_not_made"] += 1
                continue
            trip = [e for e in events if e["type"] == "freethrow" and e["player_id"] == target["player_id"]
                    and e["period"] == target["period"] and e["clock"] == target["clock"]
                    and e["subtype"] not in (None, "1of1")]
            points = sum(1 for e in trip if e["result"] == "made") or 1
            index = bisect.bisect_right(starts, target["position"]) - 1
            possession = poss[index] if index >= 0 and poss[index][1] == target["team_id"] else None
            rows.append((a["event_id"], game_id, league, season, int(a["team_id"]),
                         possession[0] if possession else None, int(a["player_id"]), int(target["player_id"]),
                         target["event_id"], "ft", "ft", "ft", target["subtype"], points, 0, None,
                         int(possession[2]) if possession else 0))
        else:
            problems[f"target_{target['type']}"] += 1
    return rows


# link row indices
L_GAME, L_LEAGUE, L_SEASON, L_TEAM, L_PASSER, L_SCORER = 1, 2, 3, 4, 6, 7
L_KIND, L_SHOT_TYPE, L_ZONE, L_POINTS, L_TRANSITION = 9, 10, 11, 13, 14


def playmaking_rows(connection, links: list[tuple]) -> list[tuple]:
    given = defaultdict(Counter)
    received = defaultdict(Counter)
    for link in links:
        g = given[(link[L_GAME], link[L_PASSER])]
        g["ast"] += 1
        g["ast_pts"] += link[L_POINTS]
        g["ast_" + link[L_KIND]] += 1
        if link[L_SHOT_TYPE] == "3pt":
            g["ast_3pt"] += 1
        if link[L_ZONE] in ZONES:
            g["ast_" + link[L_ZONE]] += 1
        g["ast_transition"] += link[L_TRANSITION] or 0
        r = received[(link[L_GAME], link[L_SCORER])]
        r["ast_received"] += 1
        r["ast_pts_received"] += link[L_POINTS]
    rows = []
    for game_id, player_id, team_id, league, season, pts, off_poss in connection.execute(
            "SELECT s.game_id, s.player_id, s.team_id, s.league_id, s.season_id, s.pts, s.off_poss "
            "FROM player_game_stats s"):
        g = given.get((game_id, player_id), Counter())
        r = received.get((game_id, player_id), Counter())
        rows.append((game_id, player_id, team_id, league, season, pts, off_poss,
                     g["ast"], g["ast_fg"], g["ast_ft"], g["ast_pts"], g["ast_3pt"],
                     g["ast_rim"], g["ast_paint"], g["ast_midrange"], g["ast_corner3"], g["ast_above_break3"],
                     g["ast_transition"], r["ast_received"], r["ast_pts_received"]))
    return rows


# ---------------------------------------------------------------- shared floor time

def shared_possessions(connection) -> dict:
    """(game_id, team_id) -> Counter of unordered player pairs -> offensive possessions together."""
    lineup_players = load_lineup_players(connection)
    out: dict = defaultdict(Counter)
    for game_id, team_id, lineup_id in connection.execute(
            "SELECT p.game_id, p.offense_team_id, s.offense_lineup_id FROM possession_segments s "
            "JOIN possessions p ON p.possession_id = s.possession_id "
            "WHERE s.ends_possession = 1 AND s.offense_lineup_id IS NOT NULL"):
        players = sorted(lineup_players.get(lineup_id, ()))
        counter = out[(game_id, team_id)]
        for i in range(len(players)):
            for j in range(i + 1, len(players)):
                counter[(players[i], players[j])] += 1
    return out


# ---------------------------------------------------------------- chemistry model

def fit_team(counts: dict, exposure: dict) -> dict:
    """counts[(a, b)] assists a -> b, exposure[(a, b)] (unordered key sorted) shared possessions.
    Returns expected[(a, b)] for every ordered pair with exposure > 0."""
    players = sorted({p for pair in exposure for p in pair})
    index = {p: i for i, p in enumerate(players)}
    n = len(players)
    E = np.zeros((n, n))
    N = np.zeros((n, n))
    for (a, b), e in exposure.items():
        E[index[a], index[b]] = E[index[b], index[a]] = e
    for (a, b), c in counts.items():
        if a in index and b in index:
            N[index[a], index[b]] += c
    row, col = N.sum(1), N.sum(0)
    alpha, beta = np.ones(n), np.ones(n)  # exp(passer), exp(scorer)
    for _ in range(IPF_ITERATIONS):
        alpha = np.divide(row, E @ beta, out=np.zeros(n), where=(E @ beta) > 0)
        beta = np.divide(col, E.T @ alpha, out=np.zeros(n), where=(E.T @ alpha) > 0)
    mu = E * np.outer(alpha, beta)
    return {(players[i], players[j]): (float(N[i, j]), float(mu[i, j]), float(E[i, j]))
            for i in range(n) for j in range(n) if i != j and E[i, j] > 0}


def team_season_inputs(links, shared, game_keys, games_filter=None):
    """Per (league, season, team): counts and exposure over the games in games_filter (all if None)."""
    counts = defaultdict(Counter)
    exposure = defaultdict(Counter)
    for link in links:
        if games_filter is not None and link[L_GAME] not in games_filter:
            continue
        counts[(link[L_LEAGUE], link[L_SEASON], link[L_TEAM])][(link[L_PASSER], link[L_SCORER])] += 1
    for (game_id, team_id), pairs in shared.items():
        if games_filter is not None and game_id not in games_filter:
            continue
        league, season = game_keys[game_id]
        exposure[(league, season, team_id)].update(pairs)
    return counts, exposure


def fit_all(counts, exposure) -> dict:
    return {key: fit_team(counts.get(key, {}), exposure[key]) for key in exposure}


def dispersion(fits: dict) -> dict:
    """Over-dispersion of pair counts around the passer x scorer model, per league.

    With Gamma(s, s) multipliers, E[(n - mu)^2 / mu] = 1 + mu / s, so the Pearson chi2 exceeds its
    Poisson value (the residual degrees of freedom: pairs minus fitted passer and scorer effects) by
    sum(mu) / s:  1/s = (chi2 - df) / sum(mu)."""
    by_league = defaultdict(lambda: {"chi2": 0.0, "df": 0, "mu": 0.0, "pairs": 0})
    for (league, _, _), pairs in fits.items():
        acc = by_league[league]
        passers, scorers, used = set(), set(), 0
        for (a, b), (n, mu, _) in pairs.items():
            if mu > 0:
                acc["chi2"] += (n - mu) ** 2 / mu
                acc["mu"] += mu
                passers.add(a)
                scorers.add(b)
                used += 1
        acc["pairs"] += used
        acc["df"] += max(used - (len(passers) + len(scorers) - 1), 0)
    out = {}
    for league, acc in by_league.items():
        inv_s = max((acc["chi2"] - acc["df"]) / acc["mu"], 0.0) if acc["mu"] else 0.0
        out[league] = {"inv_s": inv_s, "multiplier_sd": math.sqrt(inv_s), "pairs": acc["pairs"],
                       "pearson_chi2_per_df": acc["chi2"] / max(acc["df"], 1)}
    return out


def log_ratio(n: float, mu: float) -> float:
    return math.log((n + 0.5) / (mu + 0.5))


def bootstrap_corr(groups: list[list[tuple[float, float]]], rng) -> tuple[float, float, float, int]:
    xs = np.array([x for g in groups for x, _ in g])
    ys = np.array([y for g in groups for _, y in g])
    r = float(np.corrcoef(xs, ys)[0, 1]) if len(xs) > 2 else float("nan")
    sizes = np.array([len(g) for g in groups])
    offsets = np.concatenate([[0], np.cumsum(sizes)])
    boots = []
    for _ in range(BOOTSTRAP):
        pick = rng.integers(0, len(groups), len(groups))
        idx = np.concatenate([np.arange(offsets[i], offsets[i + 1]) for i in pick])
        if len(idx) > 2:
            boots.append(float(np.corrcoef(xs[idx], ys[idx])[0, 1]))
    lo, hi = np.percentile(boots, [5, 95]) if boots else (float("nan"), float("nan"))
    return r, float(lo), float(hi), len(xs)


def split_half_test(links, shared, game_keys, rng) -> dict:
    team_games = defaultdict(set)
    for game_id, team_id in shared:
        league, season = game_keys[game_id]
        team_games[(league, season, team_id)].add(game_id)
    rs = []
    groups_last = None
    all_games = sorted({g for games in team_games.values() for g in games})
    for _ in range(SPLITS):
        # one draw per game: a game belongs to two teams and must fall in the same half for both
        mask = rng.random(len(all_games)) < 0.5
        half_a = {g for g, m in zip(all_games, mask) if m}
        half_b = {g for g, m in zip(all_games, mask) if not m}
        fits_a = fit_all(*team_season_inputs(links, shared, game_keys, half_a))
        fits_b = fit_all(*team_season_inputs(links, shared, game_keys, half_b))
        groups = []
        for key, pairs_a in fits_a.items():
            pairs_b = fits_b.get(key, {})
            group = []
            for pair, (n_a, mu_a, _) in pairs_a.items():
                if pair in pairs_b and mu_a >= MIN_EXPECTED and pairs_b[pair][1] >= MIN_EXPECTED:
                    n_b, mu_b, _ = pairs_b[pair]
                    group.append((log_ratio(n_a, mu_a), log_ratio(n_b, mu_b)))
            if group:
                groups.append(group)
        xs = [x for g in groups for x, _ in g]
        ys = [y for g in groups for _, y in g]
        rs.append(float(np.corrcoef(xs, ys)[0, 1]))
        groups_last = groups
    r, lo, hi, pairs = bootstrap_corr(groups_last, rng)
    return {"r_mean_over_splits": round(float(np.mean(rs)), 3), "r_sd_over_splits": round(float(np.std(rs)), 3),
            "last_split": {"r": round(r, 3), "ci90": [round(lo, 3), round(hi, 3)], "pairs": pairs,
                           "team_seasons": len(groups_last)},
            "min_expected_per_half": MIN_EXPECTED}


def season_to_season_test(fits: dict, rng) -> dict:
    seasons = sorted({s for _, s, _ in fits})
    groups = defaultdict(list)
    for (league, season, team), pairs in fits.items():
        if season == seasons[-1]:
            continue
        nxt = fits.get((league, seasons[seasons.index(season) + 1], team))
        if not nxt:
            continue
        for pair, (n, mu, _) in pairs.items():
            if pair in nxt and mu >= MIN_EXPECTED_SEASON and nxt[pair][1] >= MIN_EXPECTED_SEASON:
                groups[(league, season, team)].append((log_ratio(n, mu), log_ratio(*nxt[pair][:2])))
    if not groups:
        return {}
    r, lo, hi, pairs = bootstrap_corr(list(groups.values()), rng)
    return {"r": round(r, 3), "ci90": [round(lo, 3), round(hi, 3)], "pairs": pairs,
            "min_expected_per_season": MIN_EXPECTED_SEASON}


# ---------------------------------------------------------------- main

PAIR_INSERT = """
INSERT INTO assist_pairs (league_id, season_id, team_id, passer_id, scorer_id, shared_off_poss, assists,
    ast_pts, ast_3pt, ast_rim, expected_assists, chemistry, chemistry_raw)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
LINK_INSERT = """
INSERT INTO assist_links (assist_event_id, game_id, league_id, season_id, team_id, possession_id, passer_id,
    scorer_id, target_event_id, kind, shot_type, zone, shot_subtype, points, is_transition,
    seconds_into_possession, is_garbage_time)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
PLAYMAKING_INSERT = """
INSERT INTO player_game_playmaking (game_id, player_id, team_id, league_id, season_id, pts, off_poss, ast, ast_fg,
    ast_ft, ast_pts, ast_3pt, ast_rim, ast_paint, ast_midrange, ast_corner3, ast_above_break3, ast_transition,
    ast_received, ast_pts_received)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--output", default=str(REPORT_PATH))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    rng = np.random.default_rng(SEED)

    connection = connect(args.database)
    join, subtype = subtype_sql(connection)
    game_keys = {g: (l, s) for g, l, s in connection.execute(
        "SELECT game_id, league_id, season_id FROM games WHERE game_id IN (SELECT DISTINCT game_id FROM shot_tags)")}
    problems: Counter = Counter()
    links = []
    for number, game_id in enumerate(sorted(game_keys), start=1):
        links.extend(link_game(connection, game_id, *game_keys[game_id], join, subtype, problems))
        if number % 200 == 0:
            print(f"  {number}/{len(game_keys)} games", file=sys.stderr)

    total_events = connection.execute(
        "SELECT COUNT(*) FROM events WHERE event_type = 'assist' AND game_id IN (SELECT DISTINCT game_id FROM shot_tags)"
    ).fetchone()[0]
    playmaking = playmaking_rows(connection, links)
    box = {(g, p): a for g, p, a in connection.execute("SELECT game_id, player_id, ast FROM player_game_stats")}
    mismatched = sum(1 for r in playmaking if r[7] != box.get((r[0], r[1]), 0))
    print(f"assist events: {total_events}, linked: {len(links)} ({100 * len(links) / max(1, total_events):.2f} %), "
          f"not linked: {dict(problems)}")
    print(f"player-games whose linked assists differ from the box score: {mismatched} of {len(playmaking)}")
    kinds = Counter((l[L_KIND], l[L_ZONE]) for l in links)
    print(f"by type: {dict(kinds.most_common())}")
    print(f"points per assist: {sum(l[L_POINTS] for l in links) / len(links):.3f}")

    shared = shared_possessions(connection)
    counts, exposure = team_season_inputs(links, shared, game_keys)
    fits = fit_all(counts, exposure)
    disp = dispersion(fits)
    for league, d in disp.items():
        print(f"league {league}: chemistry multiplier SD {d['multiplier_sd']:.3f} (1/s = {d['inv_s']:.4f}), "
              f"Pearson chi2 per df {d['pearson_chi2_per_df']:.3f}, {d['pairs']} pairs")
    print("split-half test (fitting each half separately; this takes a minute)...", file=sys.stderr)
    split = split_half_test(links, shared, game_keys, rng)
    print(f"split half: r = {split['r_mean_over_splits']} (sd over splits {split['r_sd_over_splits']}); "
          f"last split {split['last_split']}")
    yoy = season_to_season_test(fits, rng)
    print(f"season to season (same pair and team): {yoy}")

    detail = defaultdict(Counter)
    for link in links:
        d = detail[(link[L_LEAGUE], link[L_SEASON], link[L_TEAM], link[L_PASSER], link[L_SCORER])]
        d["pts"] += link[L_POINTS]
        d["3pt"] += link[L_SHOT_TYPE] == "3pt"
        d["rim"] += link[L_ZONE] == "rim"
    pair_rows = []
    for (league, season, team), pairs in fits.items():
        inv_s = disp[league]["inv_s"]
        for (passer, scorer), (n, mu, e) in pairs.items():
            d = detail.get((league, season, team, passer, scorer), Counter())
            chem = (n + 1 / inv_s) / (mu + 1 / inv_s) if inv_s > 0 else 1.0
            pair_rows.append((league, season, team, passer, scorer, int(e), int(n), d["pts"], d["3pt"], d["rim"],
                              round(mu, 3), round(chem, 4), round(n / mu, 4) if mu > 0 else None))

    names = dict(connection.execute("SELECT player_id, canonical_name FROM players"))
    strong = sorted((r for r in pair_rows if r[10] >= 10), key=lambda r: -r[11])
    def show(r):
        return {"passer": names.get(r[3]), "scorer": names.get(r[4]), "season_id": r[1], "team_id": r[2],
                "shared_off_poss": r[5], "assists": r[6], "expected": r[10], "chemistry": r[11]}
    report = {
        "links": {"assist_events": total_events, "linked": len(links), "not_linked": dict(problems),
                  "box_score_mismatched_player_games": mismatched, "by_type": {f"{k}/{z}": v for (k, z), v in kinds.items()},
                  "points_per_assist": round(sum(l[L_POINTS] for l in links) / len(links), 3)},
        "chemistry": {"dispersion": {str(k): v for k, v in disp.items()}, "split_half": split,
                      "season_to_season": yoy,
                      "top_pairs": [show(r) for r in strong[:15]], "bottom_pairs": [show(r) for r in strong[-15:]]},
    }
    Path(args.output).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"report: {args.output}")
    if args.dry_run:
        print("dry run: nothing written")
        return 0

    for table in ("assist_links", "player_game_playmaking", "assist_pairs"):
        connection.execute(f"DROP TABLE IF EXISTS {table}")
    connection.execute("DROP VIEW IF EXISTS v_player_season_playmaking")
    connection.commit()
    ensure_schema(connection, {"assist_links", "player_game_playmaking", "assist_pairs", "v_player_season_playmaking"})
    try:
        connection.execute("BEGIN")
        connection.executemany(LINK_INSERT, links)
        connection.executemany(PLAYMAKING_INSERT, playmaking)
        connection.executemany(PAIR_INSERT, pair_rows)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    print(f"written: {len(links)} assist_links, {len(playmaking)} player_game_playmaking, {len(pair_rows)} assist_pairs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
