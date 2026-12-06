"""Build shot_tags: one row per field-goal attempt with location and context.

Location (from LiveStats x/y on a 28 x 15 m FIBA court, nearest basket):
  distance_m, zone = rim (<= 1.5 m) | paint | midrange | corner3 | above_break3.
  The 2pt/3pt split always follows the official shot_type.

Context (from the possessions table and the event stream):
  seconds_into_possession  time since the offense gained the ball
  is_transition            live-ball start (defensive rebound or steal) and shot within 8 s
  is_second_chance         an offensive rebound earlier in the same possession
  is_putback               offensive rebound by the team within 3 s before the shot
  is_assisted / assist_player_id   assist event whose previousAction is this shot
  is_blocked / block_player_id     block event whose previousAction is this shot
  is_clutch                last 5:00 of the 4th period or overtime, margin <= 5 before the shot
  is_garbage_time          copied from the possession
  margin_before            shooter's team score minus opponent's, before the shot
  ls_fastbreak, ls_second_chance   LiveStats' own qualifiers, kept for comparison

Usage:
  py scripts/analytics/build_shot_tags.py            # rebuild the whole table
  py scripts/analytics/build_shot_tags.py --dry-run  # build and validate only
Requires the possessions table (scripts/analytics/build_possessions.py).
"""

from __future__ import annotations

import argparse
import bisect
from collections import Counter, defaultdict
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    DEFAULT_DATABASE_PATH, clock_seconds, connect, ensure_schema, logical_period, order_key,
    shot_geometry, shot_zone, subtype_sql,
)

TRANSITION_SECONDS = 8.0
PUTBACK_SECONDS = 3.0
CLUTCH_SECONDS = 300.0
CLUTCH_MARGIN = 5
LIVE_BALL_STARTS = {"def_rebound", "steal"}


def load_game_events(connection, game_id: str, join: str, subtype: str) -> list[dict]:
    rows = connection.execute(
        f"""
        SELECT e.event_id, e.action_number, e.period, e.period_type, e.clock, e.team_id, e.player_id,
               e.event_type, {subtype} AS subtype, e.event_result, e.shot_type, COALESCE(e.points, 0),
               e.x, e.y, e.metadata_json
        FROM events e {join}
        WHERE e.game_id = ? AND e.action_number IS NOT NULL
        """,
        (game_id,),
    ).fetchall()
    events = []
    for r in rows:
        meta = {}
        if r[14]:
            try:
                meta = json.loads(r[14])
            except json.JSONDecodeError:
                meta = {}
        previous = meta.get("previousAction")
        try:
            previous = int(previous) if previous not in (None, "") else None
        except (TypeError, ValueError):
            previous = None
        qualifiers = meta.get("qualifier") or []
        if isinstance(qualifiers, str):
            qualifiers = [qualifiers]
        events.append({
            "event_id": r[0], "action_number": int(r[1]), "period": logical_period(r[2], r[3]), "clock": r[4] or "",
            "team_id": None if r[5] is None else str(r[5]), "player_id": None if r[6] is None else str(r[6]),
            "type": (r[7] or "").lower(), "subtype": r[8], "result": r[9], "shot_type": r[10], "points": int(r[11]),
            "x": r[12], "y": r[13], "previous": previous, "qualifiers": set(qualifiers),
        })
    events.sort(key=lambda e: order_key(e["period"], e["clock"], e["action_number"]))
    for position, event in enumerate(events):
        event["position"] = position
    return events


def build_game(connection, game_id: str, join: str, subtype: str) -> list[tuple]:
    events = load_game_events(connection, game_id, join, subtype)
    position_of = {e["action_number"]: e["position"] for e in events}
    possessions = connection.execute(
        "SELECT possession_id, offense_team_id, start_action_number, start_clock, start_type, is_garbage_time "
        "FROM possessions WHERE game_id = ? ORDER BY possession_number",
        (game_id,),
    ).fetchall()
    starts, poss = [], []
    for p in possessions:
        position = position_of.get(p[2])
        if position is None:
            continue
        starts.append(position)
        poss.append({"id": p[0], "offense": str(p[1]), "start_clock": p[3], "start_type": p[4], "garbage": p[5]})

    assists = {e["previous"]: e["player_id"] for e in events if e["type"] == "assist" and e["previous"] is not None}
    blocks = {e["previous"]: e["player_id"] for e in events if e["type"] == "block" and e["previous"] is not None}

    score: dict[str, int] = defaultdict(int)
    teams = {e["team_id"] for e in events if e["team_id"]}
    orebs: dict[int, list[tuple[int, float, str]]] = defaultdict(list)  # possession index -> (position, clock, team)
    rows = []
    for event in events:
        index = bisect.bisect_right(starts, event["position"]) - 1
        if event["type"] == "rebound" and event["subtype"] in ("offensive", "offensivedeadball") and index >= 0:
            orebs[index].append((event["position"], clock_seconds(event["clock"]), event["team_id"]))
        if event["shot_type"] in ("2pt", "3pt") and event["team_id"]:
            team = event["team_id"]
            opponent = next((t for t in teams if t != team), None)
            margin = score[team] - (score[opponent] if opponent else 0)
            possession = poss[index] if index >= 0 and poss[index]["offense"] == team else None
            shot_clock_left = clock_seconds(event["clock"])
            seconds_in = None
            if possession is not None:
                seconds_in = round(max(0.0, clock_seconds(possession["start_clock"]) - shot_clock_left), 2)
            prior_orebs = [o for o in orebs.get(index, []) if o[0] < event["position"] and o[2] == team] if possession else []
            geometry = shot_geometry(event["x"], event["y"])
            zone = shot_zone(event["shot_type"], geometry)
            made = 1 if event["result"] == "made" else 0
            rows.append((
                event["event_id"], game_id, event["action_number"], possession["id"] if possession else None,
                team, event["player_id"], event["period"], event["clock"], event["shot_type"], event["subtype"],
                made, event["points"] if made else 0,
                None if geometry is None else round(geometry["distance_m"], 2), zone,
                seconds_in,
                int(bool(possession) and possession["start_type"] in LIVE_BALL_STARTS
                    and seconds_in is not None and seconds_in <= TRANSITION_SECONDS),
                int(bool(prior_orebs)),
                int(any(o[1] - shot_clock_left <= PUTBACK_SECONDS for o in prior_orebs)),
                int(event["action_number"] in assists), assists.get(event["action_number"]),
                int(event["action_number"] in blocks), blocks.get(event["action_number"]),
                int(event["period"] >= 4 and shot_clock_left <= CLUTCH_SECONDS and abs(margin) <= CLUTCH_MARGIN),
                int(possession["garbage"]) if possession else 0,
                margin,
                int("fastbreak" in event["qualifiers"]), int("2ndchance" in event["qualifiers"]),
            ))
        if event["team_id"] and event["result"] == "made" and event["shot_type"]:
            score[event["team_id"]] += event["points"]
    return rows


INSERT = """
INSERT INTO shot_tags (event_id, game_id, action_number, possession_id, team_id, player_id, period, clock,
    shot_type, shot_subtype, made, points, distance_m, zone, seconds_into_possession, is_transition,
    is_second_chance, is_putback, is_assisted, assist_player_id, is_blocked, block_player_id, is_clutch,
    is_garbage_time, margin_before, ls_fastbreak, ls_second_chance)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def agreement(rows: list[tuple], ours: int, theirs: int) -> dict:
    both = sum(1 for r in rows if r[ours] and r[theirs])
    only_ours = sum(1 for r in rows if r[ours] and not r[theirs])
    only_theirs = sum(1 for r in rows if r[theirs] and not r[ours])
    return {"both": both, "only_arc": only_ours, "only_livestats": only_theirs,
            "agreement_pct": round(100 * both / max(1, both + only_ours + only_theirs), 1)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    connection = connect(args.database)
    join, subtype = subtype_sql(connection)
    games = [r[0] for r in connection.execute(
        "SELECT DISTINCT game_id FROM possessions ORDER BY game_id")]
    rows = []
    for number, game_id in enumerate(games, start=1):
        rows.extend(build_game(connection, game_id, join, subtype))
        if number % 200 == 0:
            print(f"  {number}/{len(games)} games", file=sys.stderr)

    zones = Counter(r[13] for r in rows)
    without_possession = sum(1 for r in rows if r[3] is None)
    print(f"field-goal attempts: {len(rows)} in {len(games)} games, without possession: {without_possession}")
    print(f"zones: {dict(zones.most_common())}")
    for zone in ("rim", "paint", "midrange", "corner3", "above_break3"):
        attempts = [r for r in rows if r[13] == zone]
        if attempts:
            fg = sum(r[10] for r in attempts) / len(attempts)
            print(f"  {zone:13s} FGA {len(attempts):6d}  FG% {100 * fg:5.1f}  median distance "
                  f"{sorted(r[12] for r in attempts)[len(attempts) // 2]:.2f} m")
    print(f"transition vs LiveStats fastbreak: {agreement(rows, 15, 25)}")
    print(f"second chance vs LiveStats 2ndchance: {agreement(rows, 16, 26)}")
    print(f"assisted: {sum(r[18] for r in rows)}  blocked: {sum(r[20] for r in rows)}  "
          f"clutch: {sum(r[22] for r in rows)}  garbage: {sum(r[23] for r in rows)}")
    if args.dry_run:
        print("dry run: nothing written")
        return 0

    connection.execute("DROP TABLE IF EXISTS shot_tags")  # derived: recreate so schema changes apply
    connection.commit()
    ensure_schema(connection, {"shot_tags"})
    try:
        connection.execute("BEGIN")
        connection.executemany(INSERT, rows)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    print(f"written: {len(rows)} shot_tags rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
