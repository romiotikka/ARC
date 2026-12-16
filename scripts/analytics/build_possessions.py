"""Build the possessions and possession_segments tables from events + lineup_segments.

Possession rules (FIBA LiveStats play-by-play):
  * The ball belongs to a team when that team shoots (field goal or free throw),
    turns the ball over, or rebounds. A new possession starts when the owner changes.
    An offensive rebound therefore continues the possession, an and-one free throw
    belongs to the same possession as the made basket, and a defensive rebound
    starts the other team's possession.
  * Free throws from technical-type fouls (technical, coach/bench technical,
    disruptive) do not change the owner; their points are stored as the shooting
    team's points on the current possession (points or defense_points).
  * Held balls / lodged balls do not change the owner by themselves: the next
    shot, turnover or rebound decides.
  * A period end closes the open possession.

Lineups: every event is placed in the lineup segment that covers its position in
the event order used by the lineup reconstructor (logical period, clock desc,
action number). A possession is split into segments where either five changes;
points go to the fives on the floor when they were scored; the possession is
counted for the fives on the floor at its end.

Garbage time: possession starts in the last 2:00 of the game's final period with
an absolute margin of 25 or more.

Usage:
  py scripts/analytics/build_possessions.py                 # all games, replaces both tables
  py scripts/analytics/build_possessions.py --game estlatbl_2027212018
  py scripts/analytics/build_possessions.py --dry-run       # build + validate, write nothing

Each game is validated: points of both teams must equal the final score. A game
that fails is reported and not written.
"""

from __future__ import annotations

import argparse
import bisect
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sqlite3
import statistics
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DATABASE_PATH = ROOT_DIR / "data" / "arc2.db"
SCHEMA_PATH = ROOT_DIR / "database" / "schema.sql"

TECHNICAL_FOULS = {"technical", "coachtechnical", "benchtechnical", "disruptive"}
JUMP_BALL_RESETS = {"heldball", "lodgedball", "outofbounds", "outofboundsrebound"}
GARBAGE_SECONDS = 120
GARBAGE_MARGIN = 25


# --------------------------------------------------------------------------- helpers

def logical_period(period: int | None, period_type: str | None) -> int:
    period = int(period or 0)
    if (period_type or "REGULAR").upper() in {"OVERTIME", "OT"} and period in {1, 2, 3, 4}:
        return 4 + period
    return period


def clock_key(clock: str | None) -> tuple[int, int, int]:
    parts = re.findall(r"\d+", clock or "")
    values = [int(p) for p in parts[:3]] + [0] * (3 - len(parts[:3]))
    return values[0], values[1], values[2]


def clock_seconds(clock: str | None) -> float:
    minutes, seconds, hundredths = clock_key(clock)
    return minutes * 60 + seconds + hundredths / 100.0


@dataclass
class Event:
    action_number: int
    period: int
    clock: str
    team_id: str | None
    event_type: str
    subtype: str | None
    result: str | None
    points: int
    position: int = 0


@dataclass
class Possession:
    period: int
    offense: str
    defense: str
    start_type: str
    start_action: int | None
    start_clock: str
    offense_score_start: int
    defense_score_start: int
    events: list[Event] = field(default_factory=list)
    end_type: str = "period_end"
    points: int = 0
    defense_points: int = 0
    fga: int = 0
    fg3a: int = 0
    fta: int = 0
    oreb: int = 0
    turnovers: int = 0
    # (event, team) of every scoring event, for segment crediting
    scoring: list[tuple[Event, str, int]] = field(default_factory=list)


# --------------------------------------------------------------------------- loading

def subtype_sql(connection: sqlite3.Connection) -> tuple[str, str]:
    event_columns = {row[1] for row in connection.execute("PRAGMA table_info(events)")}
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    parts, join = [], ""
    if "source_event_occurrence_id" in event_columns and "source_event_occurrences" in tables:
        join = "LEFT JOIN source_event_occurrences seo ON seo.event_occurrence_id = e.source_event_occurrence_id"
        parts.append("NULLIF(LOWER(seo.subtype), '')")
    parts.append("NULLIF(LOWER(json_extract(e.metadata_json, '$.subType')), '')")
    parts.append("NULLIF(LOWER(e.shot_move), '')")
    return join, "COALESCE(" + ", ".join(parts) + ")"


def load_events(connection: sqlite3.Connection, game_id: str, join: str, subtype: str) -> list[Event]:
    rows = connection.execute(
        f"""
        SELECT e.action_number, e.period, e.period_type, e.clock, e.team_id, e.event_type,
               {subtype} AS subtype, e.event_result, COALESCE(e.points, 0) AS points
        FROM events e {join}
        WHERE e.game_id = ? AND e.action_number IS NOT NULL
        """,
        (game_id,),
    ).fetchall()
    events = [Event(int(r[0]), logical_period(r[1], r[2]), r[3] or "", None if r[4] is None else str(r[4]), (r[5] or "").lower(),
                    r[6], r[7], int(r[8] or 0)) for r in rows]
    # same order as scripts/core/lineup_reconstructor.py extract_sorted_events
    events.sort(key=lambda e: (e.period, tuple(-v for v in clock_key(e.clock)), e.action_number))
    for position, event in enumerate(events):
        event.position = position
    return events


class LineupIndex:
    """Lineup on the floor for (team, event position)."""

    def __init__(self, connection: sqlite3.Connection, game_id: str, events: list[Event]) -> None:
        position_of = {e.action_number: e.position for e in events}
        self.by_team_period: dict[tuple[str, int], tuple[list[int], list[int]]] = {}
        grouped: dict[tuple[str, int], list[tuple[int, int]]] = defaultdict(list)
        for team_id, period, start_action, lineup_id in connection.execute(
            "SELECT team_id, period, start_action_number, lineup_id FROM lineup_segments WHERE game_id = ?",
            (game_id,),
        ):
            start = position_of.get(start_action)
            if start is None:
                continue
            grouped[(str(team_id), int(period))].append((start, int(lineup_id)))
        for key, items in grouped.items():
            items.sort()
            self.by_team_period[key] = ([s for s, _ in items], [l for _, l in items])

    def lineup(self, team_id: str, event: Event) -> int | None:
        entry = self.by_team_period.get((str(team_id), event.period))
        if not entry:
            return None
        starts, lineups = entry
        index = bisect.bisect_right(starts, event.position) - 1
        return lineups[max(index, 0)]


# --------------------------------------------------------------------------- possession builder

def owner_of(event: Event) -> str | None:
    """Team that has the ball according to this event, if it says so."""
    if event.team_id is None:
        return None
    if event.event_type in ("2pt", "3pt", "freethrow", "turnover", "rebound"):
        return event.team_id
    if event.event_type == "jumpball" and event.subtype == "won":
        return event.team_id
    return None


def period_end_type(last_terminal: str) -> str:
    if last_terminal in ("made_fg", "made_ft"):
        return last_terminal
    if last_terminal in ("turnover", "steal"):
        return "turnover"
    return "period_end"


def build_game(events: list[Event], home: str, away: str) -> tuple[list[Possession], dict]:
    other = {home: away, away: home}
    score = {home: 0, away: 0}
    possessions: list[Possession] = []
    current: Possession | None = None
    last_terminal = "period_start"          # how the current owner's ball may end
    technical_pending: Counter = Counter()  # team -> technical free throws owed
    unassigned_points = 0
    pending_scoring: list[tuple[Event, str, int]] = []  # technical free throws before the first possession of a period
    final_period = max((e.period for e in events), default=4)

    def close(end_type: str) -> None:
        nonlocal current
        if current is not None and current.events:
            current.end_type = end_type
            possessions.append(current)
        current = None

    def open_new(team: str, start_type: str, event: Event, start_clock: str) -> None:
        nonlocal current
        current = Possession(event.period, team, other[team], start_type, event.action_number,
                             start_clock, score[team], score[other[team]])
        for pending_event, pending_team, points in pending_scoring:
            current.events.append(pending_event)
            if pending_team == team:
                current.points += points
                current.fta += 1
                current.offense_score_start -= points
            else:
                current.defense_points += points
                current.defense_score_start -= points
            if points:
                current.scoring.append((pending_event, pending_team, points))
        pending_scoring.clear()

    for event in events:
        kind, sub = event.event_type, event.subtype or ""

        if kind == "period" and sub == "start":
            close("period_end")
            last_terminal = "period_start"
            technical_pending.clear()
            continue
        if kind == "period" and sub == "end":
            close(period_end_type(last_terminal))
            continue
        if kind == "foul" and sub in TECHNICAL_FOULS and event.team_id in other:
            technical_pending[other[event.team_id]] += 1
            continue
        if kind == "jumpball" and sub in JUMP_BALL_RESETS:
            # a held ball during live play may hand the ball over; after a made basket
            # or a turnover the ball already belongs to the other team
            if last_terminal in ("live", "missed_fg", "missed_ft", "period_start"):
                last_terminal = "jumpball"
            continue
        if kind == "steal" and last_terminal == "turnover":
            last_terminal = "steal"
            continue

        # technical free throws: points only, owner unchanged
        if kind == "freethrow" and event.team_id in other and technical_pending[event.team_id] > 0 and sub == "1of1":
            technical_pending[event.team_id] -= 1
            points = event.points if event.result == "made" else 0
            score[event.team_id] += points
            if current is None:
                pending_scoring.append((event, event.team_id, points))
            else:
                current.events.append(event)
                current.fta += 1 if event.team_id == current.offense else 0
                if event.team_id == current.offense:
                    current.points += points
                else:
                    current.defense_points += points
                if points:
                    current.scoring.append((event, event.team_id, points))
            continue

        team = owner_of(event)
        if team is None or team not in other:
            if current is not None:
                current.events.append(event)
            continue

        is_def_rebound = kind == "rebound" and sub != "offensive" and sub != "offensivedeadball"
        if current is None or current.offense != team:
            if current is not None:
                if is_def_rebound:
                    end_type = "def_rebound"
                elif last_terminal in ("made_fg", "made_ft"):
                    end_type = last_terminal
                elif last_terminal in ("turnover", "steal"):
                    end_type = "turnover"
                else:
                    end_type = "other"
                start_clock = current.events[-1].clock if current.events else event.clock
            else:
                end_type, start_clock = None, event.clock
            if is_def_rebound and current is not None:
                start_type = "def_rebound"
            else:
                start_type = {
                    "made_fg": "opp_made_fg", "made_ft": "opp_made_ft", "steal": "steal",
                    "turnover": "dead_ball_turnover", "jumpball": "jumpball", "period_start": "period_start",
                }.get(last_terminal, "other")
            if end_type is not None:
                close(end_type)
            open_new(team, start_type, event, start_clock)
            last_terminal = "live"

        assert current is not None
        current.events.append(event)
        if kind in ("2pt", "3pt"):
            current.fga += 1
            current.fg3a += 1 if kind == "3pt" else 0
            if event.result == "made":
                current.points += event.points
                score[team] += event.points
                current.scoring.append((event, team, event.points))
                last_terminal = "made_fg"
            else:
                last_terminal = "missed_fg"
        elif kind == "freethrow":
            current.fta += 1
            if event.result == "made":
                current.points += event.points
                score[team] += event.points
                current.scoring.append((event, team, event.points))
            match = re.fullmatch(r"(\d)of(\d)", sub)
            if match and match.group(1) == match.group(2):
                last_terminal = "made_ft" if event.result == "made" else "missed_ft"
        elif kind == "turnover":
            current.turnovers += 1
            last_terminal = "turnover"
        elif kind == "rebound" and not is_def_rebound:
            current.oreb += 1
            last_terminal = "live"
        elif kind == "rebound":
            last_terminal = "live"

    close(period_end_type(last_terminal))
    unassigned_points += sum(points for _, _, points in pending_scoring)

    for possession in possessions:
        if possession.period == final_period:
            start_left = clock_seconds(possession.start_clock)
            margin = abs(possession.offense_score_start - possession.defense_score_start)
            possession.is_garbage = start_left <= GARBAGE_SECONDS and margin >= GARBAGE_MARGIN
        else:
            possession.is_garbage = False

    return possessions, {"score": score, "unassigned_points": unassigned_points}


def segments_for(possession: Possession, lineups: LineupIndex) -> list[dict]:
    segments: list[dict] = []
    points_by_action = defaultdict(lambda: [0, 0])
    for event, team, points in possession.scoring:
        points_by_action[event.action_number][0 if team == possession.offense else 1] += points
    for event in possession.events:
        key = (lineups.lineup(possession.offense, event), lineups.lineup(possession.defense, event))
        if not segments or (segments[-1]["offense_lineup_id"], segments[-1]["defense_lineup_id"]) != key:
            segments.append({"offense_lineup_id": key[0], "defense_lineup_id": key[1],
                             "start_action_number": event.action_number, "end_action_number": event.action_number,
                             "points": 0, "defense_points": 0, "ends_possession": 0})
        segment = segments[-1]
        segment["end_action_number"] = event.action_number
        scored = points_by_action.pop(event.action_number, None)
        if scored:
            segment["points"] += scored[0]
            segment["defense_points"] += scored[1]
    if segments:
        segments[-1]["ends_possession"] = 1
    return segments


# --------------------------------------------------------------------------- main

def ensure_tables(connection: sqlite3.Connection) -> None:
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if {"possessions", "possession_segments"} <= tables:
        return
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    if "CREATE TABLE IF NOT EXISTS possessions" not in schema:
        sys.exit(f"{SCHEMA_PATH} has no possessions table; add database/possessions_schema.sql to it first")
    connection.executescript(schema)  # every statement is IF NOT EXISTS


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--game", action="append", help="only this game id (repeatable)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(Path(args.database))
    connection.execute("PRAGMA foreign_keys = ON")
    join, subtype = subtype_sql(connection)
    games = connection.execute(
        "SELECT game_id, home_team_id, away_team_id, home_score, away_score FROM games "
        "WHERE home_team_id IS NOT NULL AND away_team_id IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM events e WHERE e.game_id = games.game_id) ORDER BY game_id"
    ).fetchall()
    if args.game:
        games = [g for g in games if g[0] in set(args.game)]

    built: list[tuple[str, list[Possession], LineupIndex]] = []
    failures, warnings = [], []
    per_team_game, gaps = [], []
    start_types, end_types = Counter(), Counter()
    no_lineup_segments = 0
    for game_id, home, away, home_score, away_score in games:
        home, away = str(home), str(away)
        events = load_events(connection, game_id, join, subtype)
        possessions, info = build_game(events, home, away)
        score = info["score"]
        if (home_score is not None and score[home] != home_score) or (away_score is not None and score[away] != away_score):
            failures.append({"game_id": game_id, "pbp": [score[home], score[away]], "final": [home_score, away_score]})
            continue
        credited = Counter()
        for p in possessions:
            credited[p.offense] += p.points
            credited[p.defense] += p.defense_points
        if credited[home] != score[home] or credited[away] != score[away]:
            failures.append({"game_id": game_id, "possession_points": [credited[home], credited[away]],
                             "final": [home_score, away_score]})
            continue
        counted = Counter(p.offense for p in possessions)
        gap = abs(counted[home] - counted[away])
        gaps.append(gap)
        per_team_game.extend([counted[home], counted[away]])
        if gap > 3:
            warnings.append({"game_id": game_id, "possessions": [counted[home], counted[away]]})
        if info["unassigned_points"]:
            warnings.append({"game_id": game_id, "unassigned_points": info["unassigned_points"]})
        start_types.update(p.start_type for p in possessions)
        end_types.update(p.end_type for p in possessions)
        lineups = LineupIndex(connection, game_id, events)
        if not lineups.by_team_period:
            no_lineup_segments += 1
        built.append((game_id, possessions, lineups))

    print(f"games: {len(games)}  built: {len(built)}  score mismatch: {len(failures)}")
    if per_team_game:
        print(f"possessions per team-game: median {statistics.median(per_team_game)}  "
              f"min {min(per_team_game)}  max {max(per_team_game)}")
        print(f"possession gap between teams: median {statistics.median(gaps)}  max {max(gaps)}  "
              f"games with gap > 3: {sum(1 for g in gaps if g > 3)}")
    print(f"start types: {dict(start_types.most_common())}")
    print(f"end types: {dict(end_types.most_common())}")
    print(f"games without lineup segments: {no_lineup_segments}")
    for item in failures[:10]:
        print(f"  score mismatch: {item}")
    for item in warnings[:10]:
        print(f"  warning: {item}")

    if args.dry_run:
        print("dry run: nothing written")
        return 1 if failures else 0

    if not args.game:
        # full rebuild: recreate the derived tables so schema changes always apply
        # shot_tags points at possession ids, so it is dropped too (rebuild it with build_shot_tags.py)
        existing = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "shot_tags" in existing:
            print("note: shot_tags depends on possessions and is dropped; run build_shot_tags.py (or run_all.py)")
        for table in ("shot_tags", "possession_segments", "possessions"):
            connection.execute(f"DROP TABLE IF EXISTS {table}")
        connection.commit()
    ensure_tables(connection)
    try:
        connection.execute("BEGIN")
        game_ids = [g for g, _, _ in built] + [f["game_id"] for f in failures]
        for game_id in game_ids:
            connection.execute("DELETE FROM possession_segments WHERE possession_id IN "
                               "(SELECT possession_id FROM possessions WHERE game_id = ?)", (game_id,))
            connection.execute("DELETE FROM possessions WHERE game_id = ?", (game_id,))
        segments_written = 0
        for game_id, possessions, lineups in built:
            for number, p in enumerate(possessions, start=1):
                duration = max(0.0, clock_seconds(p.start_clock) - clock_seconds(p.events[-1].clock))
                cursor = connection.execute(
                    """
                    INSERT INTO possessions (game_id, period, possession_number, offense_team_id, defense_team_id,
                        start_action_number, end_action_number, start_clock, end_clock, duration_seconds,
                        start_type, end_type, points, defense_points, fga, fg3a, fta, oreb, turnovers,
                        offense_score_start, defense_score_start, is_garbage_time)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (game_id, p.period, number, p.offense, p.defense, p.start_action, p.events[-1].action_number,
                     p.start_clock, p.events[-1].clock, round(duration, 2), p.start_type, p.end_type,
                     p.points, p.defense_points, p.fga, p.fg3a, p.fta, p.oreb, p.turnovers,
                     p.offense_score_start, p.defense_score_start, int(p.is_garbage)),
                )
                possession_id = cursor.lastrowid
                for index, segment in enumerate(segments_for(p, lineups), start=1):
                    connection.execute(
                        """
                        INSERT INTO possession_segments (possession_id, segment_number, offense_lineup_id, defense_lineup_id,
                            start_action_number, end_action_number, points, defense_points, ends_possession)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (possession_id, index, segment["offense_lineup_id"], segment["defense_lineup_id"],
                         segment["start_action_number"], segment["end_action_number"], segment["points"],
                         segment["defense_points"], segment["ends_possession"]),
                    )
                    segments_written += 1
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    print(f"written: {sum(len(p) for _, p, _ in built)} possessions, {segments_written} segments")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
