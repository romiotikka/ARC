"""Build player_game_stats and team_game_stats (base stats engine).

player_game_stats: one row per player per game
  * box score (from player_games; identical to play-by-play, see audit)
  * seconds_on: time on the floor from lineup_segments
  * off_poss / def_poss: possessions on the floor (possession_segments, counted for
    the fives on the floor when the possession ended)
  * *_on columns: team and opponent events while the player was on the floor,
    the denominators of USG%, AST%, ORB%, DRB%, STL%, BLK% and on-court ratings
  * garbage_off_poss / garbage_def_poss: of those, possessions in garbage time

team_game_stats: one row per team per game, from play-by-play (team rebounds and
team turnovers included) plus possessions.

Season rates are views (v_player_team_season, v_player_season, v_team_season);
see database/schema.sql.

Usage:
  py scripts/analytics/build_player_stats.py            # rebuild both tables
  py scripts/analytics/build_player_stats.py --dry-run  # build and validate only
Requires possessions (build_possessions.py).
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    DEFAULT_DATABASE_PATH, LineupLocator, connect, ensure_schema, load_lineup_players, logical_period,
    order_key, subtype_sql,
)

PERSONAL_FOULS = {"personal", "offensive", "unsportsmanlike", "technical", "disqualifying", "flagrant", "throwin", "disruptive"}

ON_COLUMNS = [
    "team_pts_on", "opp_pts_on", "team_fgm_on", "team_fga_on", "team_fg3a_on", "team_fta_on", "team_tov_on",
    "team_oreb_on", "team_dreb_on", "opp_fgm_on", "opp_fga_on", "opp_fg2a_on", "opp_fg3a_on", "opp_fta_on",
    "opp_tov_on", "opp_oreb_on", "opp_dreb_on",
]
TEAM_COLUMNS = ["pts", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "oreb", "dreb", "ast", "stl", "blk", "tov", "pf"]


def event_stats(event_type: str, subtype: str | None, result: str | None, points: int) -> Counter:
    """What an event adds to its team's totals."""
    stats: Counter = Counter()
    if event_type in ("2pt", "3pt"):
        stats["fga"] += 1
        stats["fg3a" if event_type == "3pt" else "fg2a"] += 1
        if result == "made":
            stats["fgm"] += 1
            stats["pts"] += points
            if event_type == "3pt":
                stats["fg3m"] += 1
    elif event_type == "freethrow":
        stats["fta"] += 1
        if result == "made":
            stats["ftm"] += 1
            stats["pts"] += points
    elif event_type == "rebound":
        stats["oreb" if subtype in ("offensive", "offensivedeadball") else "dreb"] += 1
    elif event_type == "turnover":
        stats["tov"] += 1
    elif event_type == "assist":
        stats["ast"] += 1
    elif event_type == "steal":
        stats["stl"] += 1
    elif event_type == "block":
        stats["blk"] += 1
    elif event_type == "foul" and subtype in PERSONAL_FOULS:
        stats["pf"] += 1
    return stats


def minutes_to_seconds(value) -> int | None:
    match = re.fullmatch(r"\s*(\d+):(\d{1,2})(?::\d+)?\s*", str(value or ""))
    return int(match.group(1)) * 60 + int(match.group(2)) if match else None


def build_game(connection, game, join: str, subtype: str, lineup_players: dict) -> tuple[list[dict], list[dict], list[str]]:
    game_id, league_id, season_id, home, away = game
    home, away = str(home), str(away)
    opponent = {home: away, away: home}
    rows = connection.execute(
        f"""
        SELECT e.action_number, e.period, e.period_type, e.clock, e.team_id, e.event_type, {subtype},
               e.event_result, COALESCE(e.points, 0)
        FROM events e {join}
        WHERE e.game_id = ? AND e.action_number IS NOT NULL
        """,
        (game_id,),
    ).fetchall()
    events = sorted(
        ({"action": int(r[0]), "period": logical_period(r[1], r[2]), "clock": r[3] or "",
          "team": None if r[4] is None else str(r[4]), "type": (r[5] or "").lower(), "subtype": r[6],
          "result": r[7], "points": int(r[8])} for r in rows),
        key=lambda e: order_key(e["period"], e["clock"], e["action"]),
    )
    position_of = {e["action"]: i for i, e in enumerate(events)}
    locator = LineupLocator(connection, game_id, position_of)
    problems = []

    team_totals = {home: Counter(), away: Counter()}
    on = defaultdict(Counter)  # player_id -> on-court counters
    for position, event in enumerate(events):
        team = event["team"]
        if team not in opponent:
            continue
        stats = event_stats(event["type"], event["subtype"], event["result"], event["points"])
        if not stats:
            continue
        team_totals[team].update(stats)
        own = locator.lineup(team, event["period"], position)
        other = locator.lineup(opponent[team], event["period"], position)
        for prefix, lineup_id in (("team", own), ("opp", other)):
            if lineup_id is None:
                continue
            for player in lineup_players.get(lineup_id, ()):
                counter = on[player]
                for key, value in stats.items():
                    column = f"{prefix}_{key}_on"
                    if column in ON_COLUMNS:
                        counter[column] += value

    # possessions and points on the floor
    for offense_lineup, defense_lineup, ends, garbage in connection.execute(
        """
        SELECT s.offense_lineup_id, s.defense_lineup_id, s.ends_possession, p.is_garbage_time
        FROM possession_segments s JOIN possessions p ON p.possession_id = s.possession_id
        WHERE p.game_id = ?
        """,
        (game_id,),
    ):
        if not ends:
            continue
        for player in lineup_players.get(offense_lineup, ()):
            on[player]["off_poss"] += 1
            on[player]["garbage_off_poss"] += garbage
        for player in lineup_players.get(defense_lineup, ()):
            on[player]["def_poss"] += 1
            on[player]["garbage_def_poss"] += garbage

    for lineup_id, seconds in connection.execute(
        "SELECT lineup_id, SUM(COALESCE(duration_seconds, 0)) FROM lineup_segments WHERE game_id = ? GROUP BY lineup_id",
        (game_id,),
    ):
        for player in lineup_players.get(lineup_id, ()):
            on[player]["seconds_on"] += seconds

    possessions = Counter()
    garbage = Counter()
    for offense, is_garbage in connection.execute(
        "SELECT offense_team_id, is_garbage_time FROM possessions WHERE game_id = ?", (game_id,)):
        possessions[str(offense)] += 1
        garbage[str(offense)] += is_garbage

    player_rows = []
    for row in connection.execute(
        """
        SELECT player_id, team_id, starter, minutes, points, fgm, fga, tpm, tpa, ftm, fta, off_reb, def_reb,
               assists, steals, blocks, turnovers, personal_fouls, fouls_drawn, blocks_received
        FROM player_games WHERE game_id = ? AND player_id IS NOT NULL
        """,
        (game_id,),
    ):
        player = int(row[0])
        team = str(row[1])
        counters = on.get(player, Counter())
        record = {
            "game_id": game_id, "player_id": player, "team_id": int(row[1]),
            "opponent_team_id": int(opponent[team]) if team in opponent else None,
            "league_id": league_id, "season_id": season_id, "starter": row[2],
            "seconds_box": minutes_to_seconds(row[3]), "seconds_on": counters.get("seconds_on", 0),
            "pts": row[4] or 0, "fgm": row[5] or 0, "fga": row[6] or 0, "fg3m": row[7] or 0, "fg3a": row[8] or 0,
            "ftm": row[9] or 0, "fta": row[10] or 0, "oreb": row[11] or 0, "dreb": row[12] or 0, "ast": row[13] or 0,
            "stl": row[14] or 0, "blk": row[15] or 0, "tov": row[16] or 0, "pf": row[17] or 0, "pfd": row[18] or 0,
            "blka": row[19] or 0,
            "off_poss": counters.get("off_poss", 0), "def_poss": counters.get("def_poss", 0),
            "garbage_off_poss": counters.get("garbage_off_poss", 0), "garbage_def_poss": counters.get("garbage_def_poss", 0),
            **{column: counters.get(column, 0) for column in ON_COLUMNS},
        }
        if record["seconds_box"] is not None and record["seconds_box"] > 0 and abs(record["seconds_box"] - record["seconds_on"]) > 90:
            problems.append(f"{game_id} player {player}: box {record['seconds_box']} s vs lineups {record['seconds_on']} s")
        player_rows.append(record)

    team_rows = []
    for team in (home, away):
        totals = team_totals[team]
        team_rows.append({
            "game_id": game_id, "team_id": int(team), "opponent_team_id": int(opponent[team]),
            "league_id": league_id, "season_id": season_id, "is_home": int(team == home),
            "poss": possessions[team], "garbage_poss": garbage[team],
            **{column: totals.get(column, 0) for column in TEAM_COLUMNS},
        })
    return player_rows, team_rows, problems


def insert(connection, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    columns = list(rows[0])
    connection.executemany(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [tuple(row[c] for c in columns) for row in rows],
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    connection = connect(args.database)
    join, subtype = subtype_sql(connection)
    lineup_players = load_lineup_players(connection)
    games = connection.execute(
        """
        SELECT g.game_id, g.league_id, g.season_id, g.home_team_id, g.away_team_id
        FROM games g WHERE EXISTS (SELECT 1 FROM possessions p WHERE p.game_id = g.game_id)
        ORDER BY g.game_id
        """
    ).fetchall()

    player_rows, team_rows, problems = [], [], []
    for number, game in enumerate(games, start=1):
        p, t, issues = build_game(connection, game, join, subtype, lineup_players)
        player_rows.extend(p)
        team_rows.extend(t)
        problems.extend(issues)
        if number % 200 == 0:
            print(f"  {number}/{len(games)} games", file=sys.stderr)

    # validation: team play-by-play totals vs box score sums; possessions vs on-court sums
    box = defaultdict(Counter)
    for r in player_rows:
        for c in ("pts", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "ast", "stl", "blk"):
            box[(r["game_id"], r["team_id"])][c] += r[c]
    mismatches = Counter()
    for t in team_rows:
        for c in ("pts", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "ast", "stl", "blk"):
            if box[(t["game_id"], t["team_id"])][c] != t[c]:
                mismatches[c] += 1
    on_poss = defaultdict(int)
    for r in player_rows:
        on_poss[(r["game_id"], r["team_id"])] += r["off_poss"]
    poss_off = sum(1 for t in team_rows if on_poss[(t["game_id"], t["team_id"])] != 5 * t["poss"])
    print(f"games: {len(games)}  player rows: {len(player_rows)}  team rows: {len(team_rows)}")
    print(f"team pbp vs player box sums, mismatching team-games by stat: {dict(mismatches) or 'none'}")
    print(f"team-games where sum of players' off_poss != 5 x possessions: {poss_off}")
    print(f"players with box minutes vs lineup minutes off by > 90 s: {len(problems)}")
    for line in problems[:10]:
        print(f"  {line}")
    if args.dry_run:
        print("dry run: nothing written")
        return 0

    for table in ("player_game_stats", "team_game_stats"):
        connection.execute(f"DROP TABLE IF EXISTS {table}")
    connection.commit()
    ensure_schema(connection, {"player_game_stats", "team_game_stats"})
    try:
        connection.execute("BEGIN")
        insert(connection, "player_game_stats", player_rows)
        insert(connection, "team_game_stats", team_rows)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    print(f"written: {len(player_rows)} player_game_stats, {len(team_rows)} team_game_stats")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
