"""Read-only audit: is arc2.db ready for the analytics layer?

Checks, per league/season where it matters:
  1. games        - coverage of events, lineup segments, dates
  2. event_types  - event_type x subtype distribution
  3. fields       - fill rate of the columns analytics needs
  4. subtypes     - can rebound/foul/turnover subtypes be recovered
  5. qualifiers   - LiveStats qualifiers (fastbreak, 2ndchance, ...) in metadata_json
  6. assists      - assist -> shot linkage via previousAction
  7. shots        - x/y ranges, court side, heuristic distance vs 2pt/3pt label
  8. box_recon    - play-by-play sums vs player_games / team_games / games scores
  9. possessions  - box-score estimate vs play-by-play possession changes
 10. lineups      - lineup_segments time coverage per team-game
 11. players      - height / birth date / position coverage

Usage:
  python scripts/diagnostics/audit_analytics_readiness.py
  python scripts/diagnostics/audit_analytics_readiness.py --database data/arc2.db --output data/analytics_readiness.json

Prints a short summary; the full report goes to --output (JSON).
Nothing is written to the database (opened with mode=ro).
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import re
import sqlite3
import statistics
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DATABASE_PATH = ROOT_DIR / "data" / "arc2.db"
DEFAULT_OUTPUT_PATH = ROOT_DIR / "data" / "analytics_readiness.json"

SHOT_TYPES = ("2pt", "3pt")
REGULAR_PERIOD_SECONDS = 600
OVERTIME_SECONDS = 300
EXAMPLES = 15

# FIBA court, used only for the heuristic shot-distance check in section 7.
COURT_LENGTH_M = 28.0
COURT_WIDTH_M = 15.0
BASKET_FROM_BASELINE_M = 1.575
THREE_POINT_M = 6.75
CORNER_THREE_M = 6.60
RIM_SUBTYPES = {"layup", "drivinglayup", "reverselayup", "dunk", "alleyoopdunk", "tipinlayup", "tipindunk", "putback"}


# --------------------------------------------------------------------------- helpers

def connect_read_only(database_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{database_path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?", (name,)
    ).fetchone() is not None


def columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def pct(part: float, whole: float) -> float | None:
    return round(100.0 * part / whole, 2) if whole else None


def quantiles(values: list[float]) -> dict | None:
    if not values:
        return None
    values = sorted(values)
    def q(p: float) -> float:
        return round(values[min(len(values) - 1, max(0, int(round(p * (len(values) - 1)))))], 3)
    return {"n": len(values), "min": round(values[0], 3), "p05": q(0.05), "p25": q(0.25),
            "median": q(0.5), "p75": q(0.75), "p95": q(0.95), "max": round(values[-1], 3)}


def parse_minutes(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    match = re.fullmatch(r"(\d+):(\d{1,2})(?::\d+)?", text)
    if match:
        return int(match.group(1)) + int(match.group(2)) / 60.0
    try:
        return float(text)
    except ValueError:
        return None


def subtype_expression(connection: sqlite3.Connection) -> tuple[str, str]:
    """SQL join + expression that recovers the LiveStats subType for any event."""
    join = ""
    parts = []
    if table_exists(connection, "source_event_occurrences") and "source_event_occurrence_id" in columns(connection, "events"):
        join = "LEFT JOIN source_event_occurrences seo ON seo.event_occurrence_id = e.source_event_occurrence_id"
        parts.append("NULLIF(LOWER(seo.subtype), '')")
    parts.append("NULLIF(LOWER(json_extract(e.metadata_json, '$.subType')), '')")
    parts.append("NULLIF(LOWER(e.shot_move), '')")
    return join, "COALESCE(" + ", ".join(parts) + ")"


def game_scope(connection: sqlite3.Connection) -> dict[str, tuple]:
    rows = connection.execute(
        """
        SELECT g.game_id, g.league_id, g.season_id,
               COALESCE(l.name, CAST(g.league_id AS TEXT)) AS league,
               COALESCE(s.label, CAST(g.season_id AS TEXT)) AS season
        FROM games g
        LEFT JOIN leagues l ON l.league_id = g.league_id
        LEFT JOIN seasons s ON s.season_id = g.season_id
        """
    ).fetchall()
    return {row["game_id"]: (row["league"], row["season"]) for row in rows}


def scope_key(scope: dict[str, tuple], game_id: str) -> str:
    league, season = scope.get(game_id, ("?", "?"))
    return f"{league} {season}"


# --------------------------------------------------------------------------- 1. games

def audit_games(connection: sqlite3.Connection) -> dict:
    rows = connection.execute(
        """
        SELECT COALESCE(l.name, CAST(g.league_id AS TEXT)) AS league,
               COALESCE(s.label, CAST(g.season_id AS TEXT)) AS season,
               COUNT(*) AS games,
               SUM(CASE WHEN g.game_date IS NULL OR TRIM(g.game_date) = '' THEN 1 ELSE 0 END) AS without_date,
               SUM(CASE WHEN EXISTS (SELECT 1 FROM events e WHERE e.game_id = g.game_id) THEN 1 ELSE 0 END) AS with_events,
               SUM(CASE WHEN EXISTS (SELECT 1 FROM player_games p WHERE p.game_id = g.game_id) THEN 1 ELSE 0 END) AS with_box,
               SUM(CASE WHEN EXISTS (SELECT 1 FROM lineup_segments ls WHERE ls.game_id = g.game_id) THEN 1 ELSE 0 END) AS with_lineups,
               SUM(CASE WHEN g.home_score IS NULL OR g.away_score IS NULL THEN 1 ELSE 0 END) AS without_score
        FROM games g
        LEFT JOIN leagues l ON l.league_id = g.league_id
        LEFT JOIN seasons s ON s.season_id = g.season_id
        GROUP BY g.league_id, g.season_id
        ORDER BY league, season
        """
    ).fetchall()
    statuses = Counter(
        row[0] for row in connection.execute("SELECT COALESCE(status, '(null)') FROM games")
    )
    competition = Counter(
        row[0] for row in connection.execute("SELECT COALESCE(competition_type, '(null)') FROM games")
    )
    return {
        "by_league_season": [dict(row) for row in rows],
        "status": dict(statuses),
        "competition_type": dict(competition),
    }


# --------------------------------------------------------------------------- 2. event types

def audit_event_types(connection: sqlite3.Connection, join: str, subtype: str) -> dict:
    rows = connection.execute(
        f"""
        SELECT e.event_type AS event_type, {subtype} AS subtype, COUNT(*) AS n,
               SUM(CASE WHEN e.player_id IS NULL THEN 1 ELSE 0 END) AS without_player,
               SUM(CASE WHEN e.team_id IS NULL THEN 1 ELSE 0 END) AS without_team
        FROM events e {join}
        GROUP BY e.event_type, subtype
        ORDER BY e.event_type, n DESC
        """
    ).fetchall()
    results = Counter(
        (row[0], row[1]) for row in connection.execute(
            "SELECT COALESCE(event_type,'(null)'), COALESCE(event_result,'(null)') FROM events"
        )
    )
    return {
        "type_subtype": [dict(row) for row in rows],
        "type_result": [{"event_type": k[0], "event_result": k[1], "n": v} for k, v in sorted(results.items())],
    }


# --------------------------------------------------------------------------- 3. field fill

def audit_fields(connection: sqlite3.Connection, scope: dict) -> dict:
    event_columns = columns(connection, "events")
    wanted = [c for c in ("x", "y", "coordinate_system", "distance", "shot_clock", "contested",
                          "possession_team_id_after", "event_secondary_player_id", "period_type",
                          "clock", "metadata_json", "source_event_occurrence_id") if c in event_columns]
    fill_expr = ", ".join(f"SUM(CASE WHEN e.{c} IS NOT NULL THEN 1 ELSE 0 END) AS {c}" for c in wanted)

    all_events = connection.execute(f"SELECT COUNT(*) AS n, {fill_expr} FROM events e").fetchone()
    shots = connection.execute(
        f"SELECT COUNT(*) AS n, {fill_expr} FROM events e WHERE e.shot_type IN ('2pt','3pt')"
    ).fetchone()

    # x/y coverage of field-goal attempts per league-season
    per_scope: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for row in connection.execute(
        "SELECT game_id, COUNT(*) AS n, SUM(CASE WHEN x IS NOT NULL AND y IS NOT NULL THEN 1 ELSE 0 END) AS xy "
        "FROM events WHERE shot_type IN ('2pt','3pt') GROUP BY game_id"
    ):
        bucket = per_scope[scope_key(scope, row["game_id"])]
        bucket[0] += row["n"]
        bucket[1] += row["xy"]

    coordinate_systems = Counter(
        row[0] for row in connection.execute(
            "SELECT COALESCE(coordinate_system,'(null)') FROM events WHERE shot_type IN ('2pt','3pt')"
        )
    ) if "coordinate_system" in event_columns else {}

    clock_patterns = Counter()
    for (clock,) in connection.execute("SELECT clock FROM events WHERE clock IS NOT NULL LIMIT 200000"):
        clock_patterns[re.sub(r"\d", "9", str(clock))] += 1

    def as_pct(row) -> dict:
        return {c: pct(row[c], row["n"]) for c in wanted} | {"n": row["n"]}

    return {
        "all_events_fill_pct": as_pct(all_events),
        "field_goal_attempts_fill_pct": as_pct(shots),
        "fga_xy_pct_by_league_season": {k: {"fga": v[0], "with_xy_pct": pct(v[1], v[0])} for k, v in sorted(per_scope.items())},
        "fga_coordinate_system": dict(coordinate_systems),
        "clock_patterns": dict(clock_patterns.most_common(10)),
    }


# --------------------------------------------------------------------------- 4. subtypes

def audit_subtypes(connection: sqlite3.Connection, join: str, subtype: str) -> dict:
    result = {}
    for event_type in ("rebound", "foul", "turnover", "freethrow", "jumpball", "substitution"):
        rows = connection.execute(
            f"SELECT {subtype} AS subtype, COUNT(*) AS n FROM events e {join} "
            f"WHERE e.event_type = ? GROUP BY subtype ORDER BY n DESC",
            (event_type,),
        ).fetchall()
        total = sum(row["n"] for row in rows)
        missing = sum(row["n"] for row in rows if row["subtype"] is None)
        result[event_type] = {
            "total": total,
            "subtype_missing_pct": pct(missing, total),
            "subtypes": {str(row["subtype"]): row["n"] for row in rows},
        }
    result["note"] = (
        "events has no subtype column; subtype is recovered from source_event_occurrences "
        "(or metadata/shot_move). Analytics needs it for OREB/DREB, foul types and turnover types."
    )
    return result


# --------------------------------------------------------------------------- 5. qualifiers

def audit_qualifiers(connection: sqlite3.Connection, scope: dict) -> dict:
    per_scope: dict[str, Counter] = defaultdict(Counter)
    made_fg_per_scope: Counter = Counter()
    qualifier_points: dict[tuple[str, int], Counter] = defaultdict(Counter)
    malformed = 0
    rows = connection.execute(
        """
        SELECT game_id, team_id, event_type, event_result, points, metadata_json
        FROM events
        WHERE metadata_json IS NOT NULL AND event_type IN ('2pt','3pt','freethrow')
        """
    )
    for row in rows:
        key = scope_key(scope, row["game_id"])
        try:
            qualifiers = json.loads(row["metadata_json"]).get("qualifier") or []
        except (json.JSONDecodeError, AttributeError):
            malformed += 1
            continue
        if isinstance(qualifiers, str):
            qualifiers = [qualifiers]
        if row["event_type"] in SHOT_TYPES and row["event_result"] == "made":
            made_fg_per_scope[key] += 1
            for qualifier in qualifiers:
                per_scope[key][qualifier] += 1
        if row["event_result"] == "made" and row["points"]:
            for qualifier in qualifiers:
                qualifier_points[(row["game_id"], row["team_id"])][qualifier] += row["points"]

    # compare qualifier-derived points with box-score team totals
    box_fields = {"fastbreak": "points_fast_break", "2ndchance": "points_second_chance",
                  "fromturnover": "points_from_turnovers", "pointsinthepaint": "points_in_paint"}
    team_columns = columns(connection, "team_games")
    recon = {}
    for qualifier, column in box_fields.items():
        if column not in team_columns:
            continue
        compared = equal = 0
        diffs = []
        for row in connection.execute(f"SELECT game_id, team_id, {column} AS box FROM team_games WHERE {column} IS NOT NULL"):
            pbp = qualifier_points.get((row["game_id"], row["team_id"]), Counter()).get(qualifier, 0)
            compared += 1
            if pbp == row["box"]:
                equal += 1
            else:
                diffs.append(pbp - row["box"])
        recon[qualifier] = {"team_games_compared": compared, "equal_pct": pct(equal, compared),
                            "diff_pbp_minus_box": quantiles(diffs)}

    return {
        "made_fg_qualifier_share_pct_by_league_season": {
            key: {q: pct(n, made_fg_per_scope[key]) for q, n in counter.most_common()}
            | {"_made_fg": made_fg_per_scope[key]}
            for key, counter in sorted(per_scope.items())
        },
        "qualifier_points_vs_team_box": recon,
        "malformed_metadata_rows": malformed,
    }


# --------------------------------------------------------------------------- 6. assists

def audit_assists(connection: sqlite3.Connection) -> dict:
    made_fg = {}
    for row in connection.execute(
        "SELECT game_id, action_number, team_id, player_id, event_type, event_result FROM events "
        "WHERE event_type IN ('2pt','3pt','freethrow')"
    ):
        made_fg[(row["game_id"], row["action_number"])] = row

    status = Counter()
    examples = defaultdict(list)
    assisted_shots = set()
    for row in connection.execute(
        "SELECT game_id, action_number, team_id, player_id, metadata_json FROM events WHERE event_type = 'assist'"
    ):
        previous = None
        if row["metadata_json"]:
            try:
                previous = json.loads(row["metadata_json"]).get("previousAction")
            except json.JSONDecodeError:
                previous = None
        try:
            previous = int(previous) if previous not in (None, "") else None
        except (TypeError, ValueError):
            previous = None
        if previous is None:
            outcome = "no_previousAction"
        else:
            shot = made_fg.get((row["game_id"], previous))
            if shot is None:
                outcome = "previousAction_not_a_field_goal"
            elif shot["event_result"] != "made":
                outcome = "linked_shot_missed"
            elif shot["team_id"] != row["team_id"]:
                outcome = "linked_shot_other_team"
            elif shot["player_id"] is not None and shot["player_id"] == row["player_id"]:
                outcome = "self_assist"
            elif shot["event_type"] == "freethrow":
                outcome = "ok_free_throw"  # FIBA: pass leading to a fouled shooter who scores a FT
            else:
                outcome = "ok"
                assisted_shots.add((row["game_id"], previous))
        status[outcome] += 1
        if not outcome.startswith("ok") and len(examples[outcome]) < EXAMPLES:
            examples[outcome].append({"game_id": row["game_id"], "action_number": row["action_number"]})

    made_total = sum(1 for r in made_fg.values() if r["event_result"] == "made" and r["event_type"] in SHOT_TYPES)
    relationships = {}
    if table_exists(connection, "event_relationships"):
        relationships = {
            f"{row[0]} ({row[1]})": row[2] for row in connection.execute(
                "SELECT relationship_type, source_field, COUNT(*) FROM event_relationships GROUP BY 1, 2 ORDER BY 3 DESC"
            )
        }
    return {
        "assist_link_status": dict(status),
        "made_fg_total": made_total,
        "made_fg_assisted_pct": pct(len(assisted_shots), made_total),
        "event_relationships": relationships,
        "examples": dict(examples),
    }


# --------------------------------------------------------------------------- 7. shots

def heuristic_distance_m(x: float, y: float) -> float:
    """Assumes LiveStats 0..100 x along the length, 0..100 y across; nearest basket."""
    basket_x = BASKET_FROM_BASELINE_M / COURT_LENGTH_M * 100.0
    bx = basket_x if x <= 50 else 100.0 - basket_x
    dx = (x - bx) * COURT_LENGTH_M / 100.0
    dy = (y - 50.0) * COURT_WIDTH_M / 100.0
    return math.hypot(dx, dy)


def audit_shots(connection: sqlite3.Connection, join: str, subtype: str) -> dict:
    rows = connection.execute(
        f"""
        SELECT e.game_id, e.team_id, e.period, e.period_type, e.shot_type, e.event_result,
               e.x, e.y, e.coordinate_system, {subtype} AS subtype
        FROM events e {join}
        WHERE e.shot_type IN ('2pt','3pt') AND e.x IS NOT NULL AND e.y IS NOT NULL
        """
    ).fetchall()
    if not rows:
        return {"shots_with_xy": 0}

    xs = [r["x"] for r in rows]
    ys = [r["y"] for r in rows]
    by_system = Counter(r["coordinate_system"] for r in rows)

    # Which half do a team's shots land in? If coordinates were normalized to one basket,
    # share_left would be ~0 or ~100 for every team-half; if raw, it flips at halftime.
    side: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        half = "OT" if (r["period_type"] or "").upper() == "OVERTIME" else ("H1" if (r["period"] or 0) <= 2 else "H2")
        bucket = side[(r["game_id"], r["team_id"], half)]
        bucket[0] += 1
        bucket[1] += 1 if r["x"] <= 50 else 0
    shares = [100.0 * v[1] / v[0] for v in side.values() if v[0] >= 5]
    mixed_team_halves = sum(1 for s in shares if 15 < s < 85)

    flips = 0
    comparable = 0
    for (game_id, team_id, half), v in side.items():
        if half != "H1" or v[0] < 5:
            continue
        other = side.get((game_id, team_id, "H2"))
        if not other or other[0] < 5:
            continue
        comparable += 1
        if (v[1] / v[0] > 0.5) != (other[1] / other[0] > 0.5):
            flips += 1

    distances_by_type = defaultdict(list)
    distances_rim = []
    for r in rows:
        d = heuristic_distance_m(r["x"], r["y"])
        distances_by_type[r["shot_type"]].append(d)
        if r["subtype"] in RIM_SUBTYPES:
            distances_rim.append(d)

    three = distances_by_type.get("3pt", [])
    two = distances_by_type.get("2pt", [])
    return {
        "shots_with_xy": len(rows),
        "coordinate_system": dict(by_system),
        "x_range": quantiles(xs),
        "y_range": quantiles(ys),
        "team_halves_with_mixed_sides": {"team_halves": len(shares), "mixed": mixed_team_halves,
                                         "mixed_pct": pct(mixed_team_halves, len(shares))},
        "team_side_flips_at_halftime": {"comparable_team_games": comparable, "flipped": flips,
                                        "flipped_pct": pct(flips, comparable)},
        "heuristic_distance_m": {
            "assumption": "x,y in 0..100 of a 28x15 m FIBA court, basket 1.575 m from baseline, nearest basket",
            "rim_subtypes": quantiles(distances_rim),
            "2pt": quantiles(two),
            "3pt": quantiles(three),
            "3pt_closer_than_6.4m_pct": pct(sum(1 for d in three if d < CORNER_THREE_M - 0.2), len(three)),
            "2pt_farther_than_7.0m_pct": pct(sum(1 for d in two if d > THREE_POINT_M + 0.25), len(two)),
        },
    }


# --------------------------------------------------------------------------- 8. box reconciliation

PLAYER_STATS = ("points", "fgm", "fga", "tpm", "tpa", "ftm", "fta", "off_reb", "def_reb",
                "assists", "steals", "blocks", "turnovers", "personal_fouls", "fouls_drawn")


def audit_box_reconciliation(connection: sqlite3.Connection, join: str, subtype: str) -> dict:
    pbp_sql = f"""
        SELECT e.game_id, e.player_id,
          SUM(CASE WHEN e.event_result='made' AND e.shot_type IS NOT NULL THEN COALESCE(e.points,0) ELSE 0 END) AS points,
          SUM(CASE WHEN e.shot_type IN ('2pt','3pt') AND e.event_result='made' THEN 1 ELSE 0 END) AS fgm,
          SUM(CASE WHEN e.shot_type IN ('2pt','3pt') THEN 1 ELSE 0 END) AS fga,
          SUM(CASE WHEN e.shot_type='3pt' AND e.event_result='made' THEN 1 ELSE 0 END) AS tpm,
          SUM(CASE WHEN e.shot_type='3pt' THEN 1 ELSE 0 END) AS tpa,
          SUM(CASE WHEN e.shot_type='freethrow' AND e.event_result='made' THEN 1 ELSE 0 END) AS ftm,
          SUM(CASE WHEN e.shot_type='freethrow' THEN 1 ELSE 0 END) AS fta,
          SUM(CASE WHEN e.event_type='rebound' AND {subtype}='offensive' THEN 1 ELSE 0 END) AS off_reb,
          SUM(CASE WHEN e.event_type='rebound' AND {subtype}='defensive' THEN 1 ELSE 0 END) AS def_reb,
          SUM(CASE WHEN e.event_type='assist' THEN 1 ELSE 0 END) AS assists,
          SUM(CASE WHEN e.event_type='steal' THEN 1 ELSE 0 END) AS steals,
          SUM(CASE WHEN e.event_type='block' THEN 1 ELSE 0 END) AS blocks,
          SUM(CASE WHEN e.event_type='turnover' THEN 1 ELSE 0 END) AS turnovers,
          SUM(CASE WHEN e.event_type='foul' THEN 1 ELSE 0 END) AS personal_fouls,
          SUM(CASE WHEN e.event_type='foulon' THEN 1 ELSE 0 END) AS fouls_drawn
        FROM events e {join}
        WHERE e.player_id IS NOT NULL
        GROUP BY e.game_id, e.player_id
    """
    pbp = {(row["game_id"], row["player_id"]): row for row in connection.execute(pbp_sql)}
    available = [s for s in PLAYER_STATS if s in columns(connection, "player_games")]

    mismatches = Counter()
    examples = defaultdict(list)
    compared = 0
    box_without_pbp_with_stats = 0
    for row in connection.execute(
        f"SELECT game_id, player_id, player_name, minutes, {', '.join(available)} FROM player_games WHERE player_id IS NOT NULL"
    ):
        events_row = pbp.get((row["game_id"], row["player_id"]))
        if events_row is None:
            if any((row[s] or 0) for s in available):
                box_without_pbp_with_stats += 1
            continue
        compared += 1
        for stat in available:
            if row[stat] is None:
                continue
            if row[stat] != events_row[stat]:
                mismatches[stat] += 1
                if len(examples[stat]) < EXAMPLES:
                    examples[stat].append({"game_id": row["game_id"], "player_id": row["player_id"],
                                           "player": row["player_name"], "box": row[stat], "pbp": events_row[stat]})

    # team points: pbp vs team_games vs games score
    team_points = {
        (row[0], row[1]): row[2] for row in connection.execute(
            "SELECT game_id, team_id, SUM(CASE WHEN event_result='made' AND shot_type IS NOT NULL THEN COALESCE(points,0) ELSE 0 END) "
            "FROM events WHERE team_id IS NOT NULL GROUP BY 1, 2"
        )
    }
    team_bad = []
    team_compared = 0
    for row in connection.execute(
        """
        SELECT tg.game_id, tg.team_id, tg.points AS box_points,
               CASE WHEN tg.team_id = g.home_team_id THEN g.home_score
                    WHEN tg.team_id = g.away_team_id THEN g.away_score END AS game_score
        FROM team_games tg JOIN games g ON g.game_id = tg.game_id
        """
    ):
        pbp_points = team_points.get((row["game_id"], row["team_id"]))
        if pbp_points is None:
            continue
        team_compared += 1
        if not (pbp_points == row["box_points"] == row["game_score"]):
            team_bad.append({"game_id": row["game_id"], "team_id": row["team_id"], "pbp": pbp_points,
                             "team_games": row["box_points"], "games_score": row["game_score"]})

    # minutes per team-game
    team_minutes: dict[tuple, float] = defaultdict(float)
    unparsable_minutes = 0
    for row in connection.execute("SELECT game_id, team_id, minutes FROM player_games"):
        value = parse_minutes(row["minutes"])
        if value is None:
            if row["minutes"] not in (None, ""):
                unparsable_minutes += 1
            continue
        team_minutes[(row["game_id"], row["team_id"])] += value
    expected = game_lengths(connection)
    minute_diffs = [total - expected[g] * 5 / 60 for (g, _), total in team_minutes.items() if g in expected]

    return {
        "player_games_compared": compared,
        "player_games_with_box_stats_but_no_events": box_without_pbp_with_stats,
        "mismatch_count_by_stat": {s: mismatches.get(s, 0) for s in available},
        "mismatch_pct_by_stat": {s: pct(mismatches.get(s, 0), compared) for s in available},
        "examples": dict(examples),
        "team_points": {"compared": team_compared, "inconsistent": len(team_bad), "examples": team_bad[:EXAMPLES]},
        "team_minutes_minus_expected": quantiles(minute_diffs),
        "unparsable_minutes_values": unparsable_minutes,
    }


def game_lengths(connection: sqlite3.Connection) -> dict[str, int]:
    """Expected game length in seconds: 4 regular periods + overtimes seen in events."""
    result = {}
    for row in connection.execute(
        """
        SELECT game_id,
               MAX(CASE WHEN UPPER(COALESCE(period_type,'REGULAR')) = 'OVERTIME' THEN period ELSE 0 END) AS overtimes
        FROM events GROUP BY game_id
        """
    ):
        result[row["game_id"]] = 4 * REGULAR_PERIOD_SECONDS + (row["overtimes"] or 0) * OVERTIME_SECONDS
    return result


# --------------------------------------------------------------------------- 9. possessions

def audit_possessions(connection: sqlite3.Connection) -> dict:
    tg_columns = columns(connection, "team_games")
    needed = {"field_goals_attempted", "off_reb", "turnovers", "free_throws_attempted"}
    if not needed <= tg_columns:
        return {"skipped": f"team_games lacks {sorted(needed - tg_columns)}"}
    team_off = "COALESCE(team_off_reb,0)" if "team_off_reb" in tg_columns else "0"
    team_tov = "COALESCE(team_turnovers,0)" if "team_turnovers" in tg_columns else "0"

    estimate = {}
    for row in connection.execute(
        f"""
        SELECT game_id, team_id,
               field_goals_attempted - (off_reb + {team_off}) + (turnovers + {team_tov}) + 0.44 * free_throws_attempted AS poss
        FROM team_games WHERE field_goals_attempted IS NOT NULL
        """
    ):
        estimate[(row["game_id"], row["team_id"])] = row["poss"]

    # play-by-play: count runs of possession_team_id_after per team
    pbp_counts: Counter = Counter()
    null_after = 0
    total = 0
    last: dict[str, object] = {}
    for row in connection.execute(
        """
        SELECT game_id, possession_team_id_after AS team
        FROM events
        ORDER BY game_id,
                 CASE WHEN UPPER(COALESCE(period_type,'REGULAR'))='OVERTIME' THEN 100 + period ELSE period END,
                 action_number
        """
    ):
        total += 1
        if row["team"] is None:
            null_after += 1
            continue
        if last.get(row["game_id"]) != row["team"]:
            pbp_counts[(row["game_id"], row["team"])] += 1
            last[row["game_id"]] = row["team"]

    ratios = []
    home_away_gap = []
    by_game: dict[str, list[float]] = defaultdict(list)
    for key, value in estimate.items():
        by_game[key[0]].append(value)
        if key in pbp_counts and value:
            ratios.append(pbp_counts[key] / value)
    for values in by_game.values():
        if len(values) == 2:
            home_away_gap.append(abs(values[0] - values[1]))

    return {
        "formula": "FGA - OREB(incl. team) + TOV(incl. team) + 0.44*FTA",
        "box_estimate_per_team_game": quantiles(list(estimate.values())),
        "box_estimate_gap_between_teams": quantiles(home_away_gap),
        "possession_team_id_after_null_pct": pct(null_after, total),
        "pbp_possession_runs_over_box_estimate": quantiles(ratios),
        "note": "pbp runs are raw changes of possession_team_id_after (ordered by period and action_number); "
                "a ratio near 1.0 means the stored possession arrow is usable as a starting point.",
    }


# --------------------------------------------------------------------------- 10. lineups

def audit_lineups(connection: sqlite3.Connection, scope: dict) -> dict:
    expected = game_lengths(connection)
    covered = {
        (row[0], row[1]): row[2] for row in connection.execute(
            "SELECT game_id, team_id, SUM(COALESCE(duration_seconds,0)) FROM lineup_segments GROUP BY 1, 2"
        )
    }
    teams_per_game = Counter(g for g, _ in covered)
    diffs = []
    bad = []
    for (game_id, team_id), seconds in covered.items():
        if game_id not in expected:
            continue
        diff = seconds - expected[game_id]
        diffs.append(diff)
        if abs(diff) > 5 and len(bad) < EXAMPLES:
            bad.append({"game_id": game_id, "team_id": team_id, "segment_seconds": seconds, "expected": expected[game_id]})
    games_with_events_no_segments = [g for g in expected if teams_per_game.get(g, 0) == 0]
    games_one_team_only = [g for g, n in teams_per_game.items() if n == 1]
    null_duration = connection.execute("SELECT COUNT(*) FROM lineup_segments WHERE duration_seconds IS NULL").fetchone()[0]
    return {
        "team_games_with_segments": len(covered),
        "segment_seconds_minus_expected": quantiles(diffs),
        "team_games_off_by_more_than_5s": sum(1 for d in diffs if abs(d) > 5),
        "examples_off": bad,
        "games_with_events_but_no_segments": len(games_with_events_no_segments),
        "games_with_events_but_no_segments_examples": games_with_events_no_segments[:EXAMPLES],
        "games_with_segments_for_one_team_only": len(games_one_team_only),
        "segments_with_null_duration": null_duration,
    }


# --------------------------------------------------------------------------- 11. players

def audit_players(connection: sqlite3.Connection) -> dict:
    player_columns = columns(connection, "players")
    fields = [c for c in ("height_cm", "birth_date", "nationality", "weight_kg") if c in player_columns]
    fill = ", ".join(f"SUM(CASE WHEN p.{c} IS NOT NULL AND TRIM(CAST(p.{c} AS TEXT)) <> '' THEN 1 ELSE 0 END) AS {c}" for c in fields)
    active = connection.execute(
        f"""
        SELECT COUNT(*) AS n {(', ' + fill) if fill else ''}
        FROM players p
        WHERE EXISTS (SELECT 1 FROM player_games pg WHERE pg.player_id = p.player_id)
        """
    ).fetchone()
    regulars = connection.execute(
        f"""
        SELECT COUNT(*) AS n {(', ' + fill) if fill else ''}
        FROM players p
        WHERE (SELECT COUNT(*) FROM player_games pg WHERE pg.player_id = p.player_id) >= 10
        """
    ).fetchone()
    positions = Counter(
        row[0] for row in connection.execute("SELECT COALESCE(NULLIF(TRIM(position),''),'(null)') FROM player_games")
    )
    return {
        "players_with_games_fill_pct": {c: pct(active[c], active["n"]) for c in fields} | {"n": active["n"]},
        "players_with_10plus_games_fill_pct": {c: pct(regulars[c], regulars["n"]) for c in fields} | {"n": regulars["n"]},
        "player_games_position_values": dict(positions.most_common(20)),
    }


# --------------------------------------------------------------------------- main

def summarize(report: dict) -> list[str]:
    lines = []
    games = report["games"]["by_league_season"]
    lines.append("GAMES (league season: games / events / lineups / no date)")
    for row in games:
        lines.append(f"  {row['league']} {row['season']}: {row['games']} / {row['with_events']} / "
                     f"{row['with_lineups']} / {row['without_date']}")
    fields = report["fields"]["field_goal_attempts_fill_pct"]
    lines.append(f"FGA fill %: x={fields.get('x')} y={fields.get('y')} shot_clock={fields.get('shot_clock')} "
                 f"contested={fields.get('contested')} distance={fields.get('distance')}")
    lines.append(f"possession_team_id_after null %: {report['possessions'].get('possession_team_id_after_null_pct')}")
    for event_type in ("rebound", "foul", "turnover"):
        lines.append(f"{event_type} subtype missing %: {report['subtypes'][event_type]['subtype_missing_pct']}")
    lines.append(f"assist links: {report['assists']['assist_link_status']}  "
                 f"made FG assisted %: {report['assists']['made_fg_assisted_pct']}")
    recon = report["box_reconciliation"]
    lines.append(f"box vs pbp ({recon['player_games_compared']} player-games), mismatch %: {recon['mismatch_pct_by_stat']}")
    lines.append(f"team points inconsistent: {recon['team_points']['inconsistent']} / {recon['team_points']['compared']}")
    shots = report["shots"]
    if shots.get("shots_with_xy"):
        dist = shots["heuristic_distance_m"]
        lines.append(f"shots xy: {shots['shots_with_xy']}  halftime flip %: {shots['team_side_flips_at_halftime']['flipped_pct']}  "
                     f"rim median m: {(dist['rim_subtypes'] or {}).get('median')}  "
                     f"3pt<6.4m %: {dist['3pt_closer_than_6.4m_pct']}  2pt>7.0m %: {dist['2pt_farther_than_7.0m_pct']}")
    poss = report["possessions"]
    lines.append(f"possessions/team-game (box est.): {(poss.get('box_estimate_per_team_game') or {}).get('median')}  "
                 f"pbp/box ratio median: {(poss.get('pbp_possession_runs_over_box_estimate') or {}).get('median')}")
    lineups = report["lineups"]
    lines.append(f"lineups: team-games off >5s: {lineups['team_games_off_by_more_than_5s']} / {lineups['team_games_with_segments']}, "
                 f"games without segments: {lineups['games_with_events_but_no_segments']}")
    players = report["players"]["players_with_10plus_games_fill_pct"]
    lines.append(f"players (10+ games) fill %: {players}")
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only audit of arc2.db readiness for the analytics layer")
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH), help="SQLite database path")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH), help="Full JSON report path")
    args = parser.parse_args()

    database_path = Path(args.database)
    if not database_path.is_file():
        parser.error(f"database not found: {database_path}")

    connection = connect_read_only(database_path)
    try:
        join, subtype = subtype_expression(connection)
        scope = game_scope(connection)
        sections = [
            ("games", lambda: audit_games(connection)),
            ("event_types", lambda: audit_event_types(connection, join, subtype)),
            ("fields", lambda: audit_fields(connection, scope)),
            ("subtypes", lambda: audit_subtypes(connection, join, subtype)),
            ("qualifiers", lambda: audit_qualifiers(connection, scope)),
            ("assists", lambda: audit_assists(connection)),
            ("shots", lambda: audit_shots(connection, join, subtype)),
            ("box_reconciliation", lambda: audit_box_reconciliation(connection, join, subtype)),
            ("possessions", lambda: audit_possessions(connection)),
            ("lineups", lambda: audit_lineups(connection, scope)),
            ("players", lambda: audit_players(connection)),
        ]
        report = {"database": str(database_path), "read_only": True}
        for name, run in sections:
            print(f"... {name}", file=sys.stderr, flush=True)
            report[name] = run()
    finally:
        connection.close()

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print("\n".join(summarize(report)))
    print(f"\nfull report: {output_path}")


if __name__ == "__main__":
    main()
