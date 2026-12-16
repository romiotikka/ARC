"""Player archetypes: a primary and a secondary label per player.

Profile
  Rates are pooled over seasons with recency weights (DECAY per season of age) and
  shrunk towards the league mean with the stabilization constants
  (stat_stabilization), so a profile reflects style, not one hot or cold season.
  Two scopes are written:
    profile  pooled over every season up to and including as_of_season_id
             (one row per player per season he played: the profile as known then)
    season   that season alone (how the player was used that season)

Functional position (not the listed position)
  big    height >= 205 cm, or tallest or second-tallest of the five on the floor
         >= 55 % of his minutes AND either rebounding/blocking at least average for
         players 196 cm+ (big_style >= 0) or stretch-big shooting (>= 40 % threes,
         >= 5.5 3PA/100): being tall in small lineups is not enough
  guard  height < 196 cm and almost never among the two tallest (< 15 %), or a
         ball handler up to 201 cm (AST% >= 20 %) who is among the two tallest
         < 35 % of his minutes and does not rebound like a forward
  wing   everyone else
  The on-floor height rank separates a 3/4 from a 4/5 of similar height and style.

Archetypes (definitions agreed with the domain expert; thresholds are rate
equivalents of per-game rules, calibrated for a starter's minutes):
  bigs    Stretch big (>= 40 % of FGA from three, >= 5.5 3PA/100 and shrunk 3P% >= .30),
          Passing big (>= 6 assists per 100 possessions, ~3.5 per game in 25-30
          minutes), Rim runner (few threes; dunks, alley-oops,
          tip-ins, offensive rebounds, blocks), Back-to-the-basket big (few threes;
          hooks, turnarounds and fadeaways close to the basket), Versatile big
  guards  Floor general (AST% >= 25 % and AST% / USG% >= 1.2), Pure scorer
          (USG% >= 24 %, AST% / USG% < 0.9), Shooter (>= 50 % of FGA from three,
          >= 55 % of makes assisted, AST% < 20 %), 3-and-D (shooter style and
          defensive RAPM, STL% or BLK% in the top quarter of the position),
          Slasher, Scoring guard (USG% >= 18 %, AST% < 17 %, not a shooter),
          Combo guard, Two-way guard
  wings   Point forward (AST% >= 24 %), Pure scorer, Shooter, 3-and-D, Slasher,
          Two-way forward, Versatile forward
  any     Hustler (style only: usage and scoring clearly below the position's
          average, offensive rebounds above it and steals or fouls drawn above it).
          Primary only for wings and bigs with no specific role; for guards and
          players with a role it is the secondary label.
          Role player (usage and scoring clearly below the position, no specific
          role; for wings and bigs also no rebounding, defensive or passing number
          that stands out). Impact (RAPM) is shown separately and is not part of any style label.
  guards  Pass-first guard (usage below the position, AST% / USG% >= 1.2)
  g/w     Off-the-dribble shooter (>= 45 % of FGA from three, < 50 % of makes assisted)
  second  Specialty tags: Rim protector (big, BLK% in the top 15 % of bigs, DRB%
          above average), Glass cleaner (ORB% and DRB% both in about the top 20 %
          of the position), Shot blocker (BLK% >= 3 % and clearly above the
          position), Foul magnet (FTA rate in the top 10 %), Transition player
          (share of shots in transition in the top 10 % and points per transition
          shot, shrunk, above average), Midrange specialist
          (midrange share in the top 10 %), Bench scorer (started < 30 % of his
          games, usage in the top 25 %); Rim runner for a stretch big who also
          finishes above the rim. Secondary order: another specific role, then a
          specialty tag, then generic and two-way labels.

The primary label is the first matching archetype in priority order; the secondary
label is the next match. fg3_quality = posterior probability that the player's true
3P% is above the league mean (beta-binomial with the 3P% stabilization prior).

Usage:
  py scripts/analytics/build_archetypes.py             # rebuild player_archetypes
  py scripts/analytics/build_archetypes.py --dry-run   # build and print, write nothing
Requires player_game_stats, shot_tags, player_rapm, stat_stabilization.
"""

from __future__ import annotations

import argparse
import bisect
from collections import Counter, defaultdict
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_DATABASE_PATH, connect, ensure_schema  # noqa: E402

DECAY = 0.6
MIN_MINUTES = 150            # minutes in the pooled window (or season) to get a label
Z_REFERENCE_MINUTES = 600    # players used to define "average for the position"
DUNK_MOVES = ("dunk", "alleyoop", "alleyoopdunk", "tipindunk", "tipinlayup")
POST_MOVES = ("hookshot", "turnaroundjumpshot", "fadeaway")
POST_MAX_DISTANCE_M = 5.0
PASSING_BIG_AST_PER100 = 6.0  # ~3.5 assists per game for a big playing 25-30 minutes (1.9 possessions/min)
TOP_QUARTER = 0.75
TALL_GUARD_MAX_CM = 201
BENCH_START_SHARE = 0.30
LOCKDOWN_MAX_ORAPM = 1.0     # with offensive RAPM at or above this, a proven defender is two-way instead
Z_CI = 1.645                 # 90 % interval
LOCKDOWN_MIN_DEF_POSS = 1500 # defensive possessions behind the RAPM estimate (about a full season)
TRANSITION_PPS_K = 100       # shrinkage (in transition shots) for points per transition shot     # bench scorer: started fewer than 30 % of his games           # 3-and-D: defence better than 75 % of the position
SELF_CREATED_MOVES = ("pullupjumpshot", "stepbackjumpshot", "floatingjumpshot")

PRIORITY = [
    "Stretch big", "Passing big", "Rim runner", "Back-to-the-basket big",
    "Floor general", "Point forward", "Pure scorer", "3-and-D", "Shooter", "Off-the-dribble shooter", "Slasher",
    "Pass-first guard", "Scoring guard", "Combo guard", "Lockdown defender", "Hustler", "Role player",
    "Two-way guard", "Two-way forward", "Two-way big", "Rim runner (secondary)",
]
SPECIALTY_TAGS = ["Bench scorer", "Rim protector", "Glass cleaner", "Shot blocker", "Foul magnet",
                  "Transition player", "Midrange specialist"]
PRIORITY += SPECIALTY_TAGS
SECONDARY_ONLY = {"Rim runner (secondary)", *SPECIALTY_TAGS}
# secondary label: another specific role first, then a specialty, then generic/impact labels
SECONDARY_ORDER = [
    "Lockdown defender", "Stretch big", "Passing big", "Rim runner", "Rim runner (secondary)", "Back-to-the-basket big",
    "Floor general", "Point forward", "Pure scorer", "3-and-D", "Shooter", "Off-the-dribble shooter", "Slasher",
    "Pass-first guard", "Hustler", *SPECIALTY_TAGS,
    "Scoring guard", "Combo guard", "Two-way guard", "Two-way forward", "Two-way big",
]
GENERIC = {"Combo guard"}
FALLBACK = {"guard": "Combo guard", "wing": "Versatile forward", "big": "Versatile big"}
COUNT_COLUMNS = [
    "seconds_on", "off_poss", "def_poss", "pts", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "oreb", "dreb",
    "ast", "stl", "blk", "tov", "pf", "pfd", "team_fgm_on", "team_fga_on", "team_fta_on", "team_tov_on",
    "team_oreb_on", "team_dreb_on", "opp_oreb_on", "opp_dreb_on", "opp_fg2a_on",
]
SHOT_COLUMNS = ["c3a", "ab3a", "rima", "painta", "mida", "fgmade", "astmade", "trans", "putb", "dunks", "posts", "selfc",
                "trans_pts"]


def load_season_totals(connection):
    """(player, season) -> counters, plus on-floor height rank."""
    totals: dict[tuple, Counter] = defaultdict(Counter)
    for row in connection.execute(
            f"SELECT player_id, season_id, COALESCE(starter, 0), {', '.join(COUNT_COLUMNS)} FROM player_game_stats"):
        counter = totals[(row[0], row[1])]
        counter["games"] += 1
        counter["starts"] += 1 if row[2] else 0
        for column, value in zip(COUNT_COLUMNS, row[3:]):
            counter[column] += value or 0
    dunk = ", ".join(f"'{m}'" for m in DUNK_MOVES)
    post = ", ".join(f"'{m}'" for m in POST_MOVES)
    selfc = ", ".join(f"'{m}'" for m in SELF_CREATED_MOVES)
    for row in connection.execute(
        f"""
        SELECT s.player_id, g.season_id,
               SUM(zone = 'corner3'), SUM(zone = 'above_break3'), SUM(zone = 'rim'), SUM(zone = 'paint'),
               SUM(zone = 'midrange'), SUM(made), SUM(made * is_assisted), SUM(is_transition), SUM(is_putback),
               SUM(LOWER(shot_subtype) IN ({dunk})),
               SUM(LOWER(shot_subtype) IN ({post}) AND distance_m <= {POST_MAX_DISTANCE_M}),
               SUM(LOWER(shot_subtype) IN ({selfc})),
               SUM(is_transition * points)
        FROM shot_tags s JOIN games g ON g.game_id = s.game_id
        WHERE s.player_id IS NOT NULL
        GROUP BY s.player_id, g.season_id
        """
    ):
        counter = totals[(row[0], row[1])]
        for column, value in zip(SHOT_COLUMNS, row[2:]):
            counter[column] += value or 0

    heights = dict(connection.execute("SELECT player_id, height_cm FROM players"))
    lineups = {r[0]: r[1:] for r in connection.execute(
        "SELECT lineup_id, player_1, player_2, player_3, player_4, player_5 FROM lineups")}
    for lineup_id, season_id, seconds in connection.execute(
        """
        SELECT ls.lineup_id, g.season_id, SUM(ls.duration_seconds)
        FROM lineup_segments ls JOIN games g ON g.game_id = ls.game_id
        GROUP BY ls.lineup_id, g.season_id
        """
    ):
        players = lineups.get(lineup_id)
        if not players or not seconds or any(heights.get(p) is None for p in players):
            continue
        for p in players:
            counter = totals[(p, season_id)]
            counter["height_known_seconds"] += seconds
            taller = sum(1 for q in players if heights[q] > heights[p])
            tied = sum(1 for q in players if heights[q] == heights[p])
            # ties share the remaining top-two slots: three players at 198 cm behind a 205 cm
            # centre each get 1/3 of the one slot left
            counter["tallest_two_seconds"] += seconds * min(1.0, max(0, 2 - taller) / tied)
    return totals


def profile_features(t: Counter, k: dict, mean: dict) -> dict | None:
    if t["seconds_on"] <= 0 or t["fga"] + t["fta"] <= 0:
        return None

    def shrink(num, den, stat, k_default=None, mean_default=None):
        kk = k.get(stat) if k.get(stat) is not None else k_default
        mm = mean.get(stat) if mean.get(stat) is not None else mean_default
        return (num + kk * mm) / (den + kk)

    fga = t["fga"]
    poss = max((t["off_poss"] + t["def_poss"]) / 2.0, 1.0)
    alpha = t["fg3m"] + k["fg3_pct"] * mean["fg3_pct"]
    beta_ = t["fg3a"] - t["fg3m"] + k["fg3_pct"] * (1 - mean["fg3_pct"])
    return {
        "minutes": t["seconds_on"] / 60.0,
        "fg3a_rate": shrink(t["fg3a"], fga, "fg3a_rate"),
        "rim_rate": shrink(t["rima"], fga, "rim_rate"),
        "midrange_rate": shrink(t["mida"], fga, "midrange_rate"),
        "dunk_rate": shrink(t["dunks"], fga, None, 30, 0.035),
        "post_rate": shrink(t["posts"], fga, None, 30, 0.062),
        "self_created_rate": shrink(t["selfc"], fga, None, 30, 0.10),
        "assisted_share": shrink(t["astmade"], t["fgmade"], "assisted_rate"),
        "ast_pct": shrink(t["ast"], t["team_fgm_on"] - t["fgm"], "ast_pct"),
        "usg_pct": shrink(t["fga"] + 0.44 * t["fta"] + t["tov"],
                          t["team_fga_on"] + 0.44 * t["team_fta_on"] + t["team_tov_on"], "usg_pct"),
        "fta_rate": shrink(t["fta"], fga, "fta_rate"),
        "orb_pct": shrink(t["oreb"], t["team_oreb_on"] + t["opp_dreb_on"], "orb_pct"),
        "drb_pct": shrink(t["dreb"], t["team_dreb_on"] + t["opp_oreb_on"], "drb_pct"),
        "blk_pct": shrink(t["blk"], t["opp_fg2a_on"], "blk_pct"),
        "stl_pct": shrink(t["stl"], t["def_poss"], "stl_pct"),
        "pfd_rate": shrink(t["pfd"], poss, "pfd_per_poss"),
        "transition_rate": shrink(t["trans"], fga, "transition_rate"),
        # points per transition shot, shrunk towards the league's transition average
        "transition_pps": (t["trans_pts"] + TRANSITION_PPS_K * mean["_transition_pps"]) / (t["trans"] + TRANSITION_PPS_K),
        "start_share": t["starts"] / t["games"] if t["games"] else 0.0,
        "fg3_pct": shrink(t["fg3m"], t["fg3a"], "fg3_pct"),
        "fg3_quality": beta_tail(alpha, beta_, mean["fg3_pct"]),
        "fg3a_per100": 100.0 * t["fg3a"] / poss,
        "ast_per100": 100.0 * t["ast"] / poss,
        "pts_per100": 100.0 * t["pts"] / poss,
        "tallest_two_share": t["tallest_two_seconds"] / t["height_known_seconds"] if t["height_known_seconds"] else None,
    }


def beta_tail(a: float, b: float, x: float, steps: int = 400) -> float:
    """P(p > x) for p ~ Beta(a, b), by midpoint integration on a log scale (no scipy)."""
    log_norm = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    width = (1.0 - x) / steps
    total = 0.0
    for i in range(steps):
        p = x + (i + 0.5) * width
        total += math.exp(log_norm + (a - 1) * math.log(p) + (b - 1) * math.log(1 - p)) * width
    return min(1.0, max(0.0, total))


def functional_position(height, tallest_two, big_style, stretch_shooting=False, ast_pct=0.0) -> str:
    # a stretch big does not rebound like a big, so shooting like one also counts
    if (height or 0) >= 205 or ((tallest_two or 0) >= 0.55 and (big_style >= 0 or stretch_shooting)):
        return "big"
    # tall ball handlers who play with two bigger players and do not rebound like forwards
    if (height or 0) <= TALL_GUARD_MAX_CM and (tallest_two or 0) < 0.35 and big_style < 0 and ast_pct >= 0.20:
        return "guard"
    if height is not None and height < 196 and (tallest_two or 0) < 0.15:
        return "guard"
    if height is None and tallest_two is not None and tallest_two < 0.15:
        return "guard"
    return "wing"


Z_FEATURES = ["orb_pct", "drb_pct", "blk_pct", "stl_pct", "pfd_rate", "usg_pct", "pts_per100", "rim_rate", "fta_rate",
              "dunk_rate", "post_rate", "ast_pct"]


def add_position_z(rows: list[dict]) -> None:
    for group in ("guard", "wing", "big"):
        reference = [r for r in rows if r["position_group"] == group and r["minutes"] >= Z_REFERENCE_MINUTES]
        if len(reference) < 10:
            reference = [r for r in rows if r["position_group"] == group]
        for feature, column in (("drapm", "drapm_pctile"), ("stl_pct", "stl_pctile"), ("blk_pct", "blk_pctile")):
            ordered = sorted(r[feature] for r in reference)
            for r in rows:
                if r["position_group"] == group:
                    r[column] = bisect.bisect_left(ordered, r[feature]) / len(ordered)
        for feature in Z_FEATURES:
            values = [r[feature] for r in reference]
            mean = sum(values) / len(values)
            sd = (sum((v - mean) ** 2 for v in values) / len(values)) ** 0.5 or 1.0
            for r in rows:
                if r["position_group"] == group:
                    r["z_" + feature] = (r[feature] - mean) / sd


def add_percentile_thresholds(rows: list[dict]) -> None:
    """League-wide cut-offs for the specialty tags, from regular players of the same scope."""
    def quantile(values, q):
        values = sorted(values)
        return values[min(len(values) - 1, int(q * (len(values) - 1)))] if values else float("inf")
    for scope in ("profile", "season"):
        reference = [r for r in rows if r["scope"] == scope and r["minutes"] >= Z_REFERENCE_MINUTES]
        bigs = [r for r in reference if r["position_group"] == "big"]
        cut = {
            "midrange_top10": quantile([r["midrange_rate"] for r in reference], 0.90),
            "fta_top10": quantile([r["fta_rate"] for r in reference], 0.90),
            "big_blk_top15": quantile([r["blk_pct"] for r in bigs], 0.85),
            "transition_top10": quantile([r["transition_rate"] for r in reference], 0.90),
            "usage_top25": quantile([r["usg_pct"] for r in reference], 0.75),
            "transition_pps_mean": sum(r["transition_pps"] for r in reference) / len(reference),
        }
        for r in rows:
            if r["scope"] == scope:
                r["_cut"] = cut


def matches(r: dict) -> list[str]:
    g = r["position_group"]
    big, guard, wing = g == "big", g == "guard", g == "wing"
    ratio = r["ast_pct"] / r["usg_pct"] if r["usg_pct"] else 0
    shooter_style = r["fg3a_rate"] >= 0.50 and r["assisted_share"] >= 0.55 and r["ast_pct"] < 0.20
    defensive = r["drapm_pctile"] >= TOP_QUARTER or r["stl_pctile"] >= TOP_QUARTER or r["blk_pctile"] >= TOP_QUARTER
    few_threes = r["fg3a_rate"] < 0.25
    cut = r["_cut"]
    low_usage = r["z_usg_pct"] < -0.5 and r["z_pts_per100"] < -0.3
    # finishing above the rim (dunks, alley-oops, tip-ins) above the position average and
    # at least as distinctive as post play; rebounding does not decide it either way
    rim_runner = r["z_dunk_rate"] > 0 and r["z_dunk_rate"] >= r["z_post_rate"]
    hits = {
        "Stretch big": big and r["fg3a_rate"] >= 0.40 and r["fg3a_per100"] >= 5.5 and r["fg3_pct"] >= 0.30,
        "Rim runner": big and few_threes and rim_runner,
        "Back-to-the-basket big": big and few_threes and not rim_runner,
        "Passing big": big and r["ast_per100"] >= PASSING_BIG_AST_PER100,
        "Floor general": guard and r["ast_pct"] >= 0.25 and ratio >= 1.2,
        "Point forward": wing and r["ast_pct"] >= 0.24,
        # scores much more than he creates for others: high usage, or a high scoring volume that does not
        # come from catch-and-shoot threes (those are shooters)
        "Pure scorer": not big and ratio < 0.9 and (r["usg_pct"] >= 0.24 or (r["z_pts_per100"] >= 1.0 and not shooter_style)),
        "3-and-D": not big and shooter_style and defensive,
        "Shooter": not big and shooter_style,
        "Slasher": not big and r["fg3a_rate"] < 0.45 and r["z_rim_rate"] > 0.5 and r["z_fta_rate"] > 0,
        "Pass-first guard": guard and r["z_usg_pct"] < -0.3 and ratio >= 1.2,
        "Off-the-dribble shooter": not big and r["fg3a_rate"] >= 0.45 and r["assisted_share"] < 0.50,
        "Scoring guard": guard and r["usg_pct"] >= 0.18 and r["ast_pct"] < 0.17 and not shooter_style,
        "Combo guard": guard and r["ast_pct"] >= 0.17 and r["usg_pct"] >= 0.18,
        # defence is the player's main value: top quarter of the position in defensive RAPM, the 90 %
        # interval of defensive RAPM above zero over at least a season of possessions, usage below the
        # position average and no clear offensive impact (a scorer who also defends is two-way)
        "Lockdown defender": not big and r["drapm_pctile"] >= TOP_QUARTER and r["drapm_lo"] > 0
                             and r["def_poss_rapm"] >= LOCKDOWN_MIN_DEF_POSS and r["z_usg_pct"] < 0
                             and r["orapm"] < LOCKDOWN_MAX_ORAPM,
        "Two-way guard": guard and r["drapm"] >= 1.5 and r["rapm_lo"] > -1,
        "Two-way forward": wing and r["drapm"] >= 1.5 and r["rapm_lo"] > -1,
        "Two-way big": big and r["drapm"] >= 1.5 and r["rapm_lo"] > -1,
        "Hustler": low_usage and r["z_orb_pct"] > 0.3 and (r["z_stl_pct"] > 0.3 or r["z_pfd_rate"] > 0.3),
        # low usage and nothing that stands out: a player with a clear secondary skill is not a role player
        # wings and bigs with a clear secondary skill are not role players; a low-usage guard is
        "Role player": low_usage and (guard or max(r["z_orb_pct"], r["z_drb_pct"], r["z_stl_pct"],
                                                   r["z_blk_pct"], r["z_ast_pct"]) < 0.5),
        "Rim runner (secondary)": big and not few_threes and r["z_dunk_rate"] > 0.3 and r["z_dunk_rate"] >= r["z_post_rate"],
        "Shot blocker": r["blk_pct"] >= 0.03 and r["z_blk_pct"] > 1.0,
        "Rim protector": big and r["blk_pct"] >= cut["big_blk_top15"] and r["z_drb_pct"] > 0,
        "Glass cleaner": r["z_orb_pct"] > 0.85 and r["z_drb_pct"] > 0.85,
        "Foul magnet": r["fta_rate"] >= cut["fta_top10"],
        "Midrange specialist": r["midrange_rate"] >= cut["midrange_top10"],
        "Transition player": r["transition_rate"] >= cut["transition_top10"] and r["transition_pps"] > cut["transition_pps_mean"],
        "Bench scorer": r["start_share"] < BENCH_START_SHARE and r["usg_pct"] >= cut["usage_top25"],
    }
    return [name for name in PRIORITY if hits[name]]


LOW_USAGE_LABELS = {"Hustler", "Role player"}


def label(r: dict) -> tuple[str, str | None]:
    hits = matches(r)
    if "Lockdown defender" in hits:
        hits = [h for h in hits if not h.startswith("Two-way")]
    roles = [h for h in hits if h not in SECONDARY_ONLY and h not in LOW_USAGE_LABELS]
    specific = [h for h in roles if h not in GENERIC]
    if specific:
        primary = specific[0]
    elif "Hustler" in hits and r["position_group"] != "guard":
        primary = "Hustler"                      # a guard is a role player first, hustler second
    elif "Role player" in hits:
        primary = "Role player"
    elif roles:
        primary = roles[0]
    else:
        primary = FALLBACK[r["position_group"]]
    shooters = {"Shooter", "3-and-D", "Off-the-dribble shooter"}
    rest = [h for h in SECONDARY_ORDER if h in hits and h != primary
            and not (h in shooters and primary in shooters)
            and not (h == "Rim protector" and primary == "Shot blocker")]
    if primary == "Rim protector" or "Rim protector" in rest:
        rest = [h for h in rest if h != "Shot blocker"]      # rim protector already says it
    secondary = rest[0] if rest else None
    if secondary == "Rim runner (secondary)":
        secondary = "Rim runner"
    return primary, (secondary if secondary != primary else None)


def build(connection) -> list[dict]:
    k = dict(connection.execute("SELECT stat, k_stabilization FROM stat_stabilization"))
    mean = dict(connection.execute("SELECT stat, league_mean FROM stat_stabilization"))
    mean["_transition_pps"] = connection.execute(
        "SELECT 1.0 * SUM(points) / COUNT(*) FROM shot_tags WHERE is_transition = 1").fetchone()[0] or 1.0
    if "fg3_pct" not in k:
        sys.exit("stat_stabilization is empty: run validate_analytics.py first")
    totals = load_season_totals(connection)
    seasons = sorted({s for _, s in totals})
    heights = dict(connection.execute("SELECT player_id, height_cm FROM players"))
    impact_sql = ("SELECT player_id, season_id, rapm, orapm, drapm, drapm_se, rapm_ci_low, def_poss "
                  "FROM player_rapm WHERE scope = ?")
    rapm_season = {(p, s): rest for p, s, *rest in connection.execute(impact_sql, ("season",))}
    rapm_multi = {p: rest for p, _, *rest in connection.execute(impact_sql, ("multi",))}

    by_player = defaultdict(dict)
    for (player, season), counter in totals.items():
        by_player[player][season] = counter

    rows = []
    for player, per_season in by_player.items():
        played = sorted(per_season)
        for as_of in played:
            for scope in ("profile", "season"):
                pooled = Counter()
                if scope == "season":
                    pooled.update(per_season[as_of])
                else:
                    for season in played:
                        if season > as_of:
                            continue
                        weight = DECAY ** (seasons.index(as_of) - seasons.index(season))
                        for key, value in per_season[season].items():
                            pooled[key] += weight * value
                features = profile_features(pooled, k, mean)
                if not features or features["minutes"] < MIN_MINUTES:
                    continue
                impact = rapm_season.get((player, as_of)) if scope == "season" else (
                    rapm_multi.get(player) if as_of == played[-1] else rapm_season.get((player, as_of)))
                rapm, orapm, drapm, drapm_se, rapm_lo, def_poss_rapm = impact or (0.0, 0.0, 0.0, 99.0, 0.0, 0)
                rows.append({"player_id": player, "as_of_season_id": as_of, "scope": scope, **features,
                             "height_cm": heights.get(player), "rapm": rapm, "orapm": orapm, "drapm": drapm,
                             "drapm_lo": drapm - Z_CI * drapm_se, "rapm_lo": rapm_lo, "def_poss_rapm": def_poss_rapm})

    # big style: rebounding and rim protection relative to all non-guard-sized players
    for scope in ("profile", "season"):
        pool = [r for r in rows if r["scope"] == scope and (r["height_cm"] or 0) >= 196 and r["minutes"] >= Z_REFERENCE_MINUTES]
        stats = {}
        for feature in ("drb_pct", "orb_pct", "blk_pct"):
            values = [r[feature] for r in pool]
            m = sum(values) / len(values)
            stats[feature] = (m, (sum((v - m) ** 2 for v in values) / len(values)) ** 0.5 or 1.0)
        for r in rows:
            if r["scope"] == scope:
                r["big_style"] = sum((r[f] - m) / sd for f, (m, sd) in stats.items()) / len(stats)
                r["position_group"] = functional_position(
                    r["height_cm"], r["tallest_two_share"], r["big_style"],
                    r["fg3a_rate"] >= 0.40 and r["fg3a_per100"] >= 5.5, r["ast_pct"])

    for scope in ("profile", "season"):
        add_position_z([r for r in rows if r["scope"] == scope])
    add_percentile_thresholds(rows)
    for r in rows:
        r["primary"], r["secondary"] = label(r)
        r.pop("_cut", None)
    return rows


def stability(rows: list[dict], scope: str) -> tuple[float, int]:
    by = defaultdict(dict)
    for r in rows:
        if r["scope"] == scope and r["minutes"] >= 300:
            by[r["player_id"]][r["as_of_season_id"]] = r["primary"]
    seasons = sorted({r["as_of_season_id"] for r in rows})
    same = pairs = 0
    for per in by.values():
        for season, primary in per.items():
            i = seasons.index(season)
            if i + 1 < len(seasons) and seasons[i + 1] in per:
                pairs += 1
                same += per[seasons[i + 1]] == primary
    return (same / pairs if pairs else 0.0), pairs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    connection = connect(args.database)
    rows = build(connection)
    latest = [r for r in rows if r["scope"] == "profile"]
    current = {}
    for r in latest:
        if r["player_id"] not in current or r["as_of_season_id"] > current[r["player_id"]]["as_of_season_id"]:
            current[r["player_id"]] = r
    print(f"rows: {len(rows)}  players with a current profile: {len(current)}")
    print("current primary:", dict(Counter(r["primary"] for r in current.values()).most_common()))
    print("current secondary:", dict(Counter(r["secondary"] for r in current.values()).most_common()))
    for scope in ("profile", "season"):
        share, pairs = stability(rows, scope)
        print(f"year-to-year same primary ({scope}, >= 300 min): {share:.0%} of {pairs} player pairs")
    if args.dry_run:
        print("dry run: nothing written")
        return 0

    connection.execute("DROP TABLE IF EXISTS player_archetypes")
    connection.commit()
    ensure_schema(connection, {"player_archetypes"})
    keep = {"player_id", "as_of_season_id", "scope", "position_group", "primary", "secondary", "minutes", "fg3_quality",
            "tallest_two_share"}
    with connection:
        connection.executemany(
            """
            INSERT INTO player_archetypes (player_id, as_of_season_id, scope, position_group, primary_archetype,
                secondary_archetype, minutes, tallest_two_share, fg3_quality, features_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(r["player_id"], r["as_of_season_id"], r["scope"], r["position_group"], r["primary"], r["secondary"],
              round(r["minutes"], 1), r["tallest_two_share"], r["fg3_quality"],
              json.dumps({key: (round(v, 4) if isinstance(v, float) else v) for key, v in r.items() if key not in keep},
                         sort_keys=True))
             for r in rows],
        )
    print(f"written: {len(rows)} player_archetypes rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
