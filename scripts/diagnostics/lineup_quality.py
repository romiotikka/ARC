"""Read-only: how well reconstructed lineups agree with the box score, per league.

For every player-game:
  * minutes on court from lineup_segments vs the box-score minutes
  * plus-minus from possession segments (points scored minus conceded while on
    court) vs the box-score plus-minus
Per team-game: total lineup time vs the game length (40 min + 5 per overtime).

Large disagreements mean lineups (who was on court) are wrong, which dilutes
RAPM and every lineup-based analysis.

  py scripts/diagnostics/lineup_quality.py [--database data/arc2.db]
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
import sqlite3
import statistics

ROOT_DIR = Path(__file__).resolve().parents[2]
LEAGUES = {1: "EstLat", 2: "BNXT", 3: "PLK"}


def seconds(value) -> float | None:
    if value in (None, ""):
        return None
    text = str(value)
    if ":" in text:
        minutes, secs = text.split(":", 1)
        return int(minutes) * 60 + float(secs)
    return float(text) * 60


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", type=Path, default=ROOT_DIR / "data" / "arc2.db")
    args = parser.parse_args()
    db = sqlite3.connect(f"file:{args.database}?mode=ro", uri=True)

    league_of = dict(db.execute("SELECT game_id, league_id FROM games"))
    lineup_players = {row[0]: row[1:] for row in db.execute(
        "SELECT lineup_id, player_1, player_2, player_3, player_4, player_5 FROM lineups")}

    on_court = defaultdict(float)            # (game, player) -> seconds
    team_time = defaultdict(float)           # (game, team) -> seconds
    max_period = defaultdict(int)
    for game, lineup, team, period, duration in db.execute(
            "SELECT game_id, lineup_id, team_id, period, duration_seconds FROM lineup_segments"):
        team_time[(game, team)] += duration or 0
        max_period[game] = max(max_period[game], period or 0)
        for player in lineup_players.get(lineup, ()):
            if player is not None:
                on_court[(game, player)] += duration or 0

    plus_minus = defaultdict(int)            # (game, player) -> points diff while on court
    for game, off_lineup, def_lineup, points, def_points in db.execute(
            """SELECT p.game_id, s.offense_lineup_id, s.defense_lineup_id, s.points, s.defense_points
               FROM possession_segments s JOIN possessions p USING (possession_id)"""):
        diff = (points or 0) - (def_points or 0)
        for player in lineup_players.get(off_lineup, ()):
            if player is not None:
                plus_minus[(game, player)] += diff
        for player in lineup_players.get(def_lineup, ()):
            if player is not None:
                plus_minus[(game, player)] -= diff

    stats = defaultdict(lambda: defaultdict(list))
    for game, player, box_minutes, box_pm in db.execute(
            "SELECT game_id, player_id, minutes, plus_minus FROM player_games WHERE player_id IS NOT NULL"):
        league = league_of.get(game)
        box = seconds(box_minutes)
        if box is None:
            continue
        lineup_s = on_court.get((game, player), 0.0)
        stats[league]["min_diff"].append(abs(lineup_s - box) / 60)
        if box_pm is not None and (box > 0 or lineup_s > 0):
            stats[league]["pm_exact"].append(int(round(plus_minus.get((game, player), 0)) == int(box_pm)))
            stats[league]["pm_diff"].append(abs(plus_minus.get((game, player), 0) - int(box_pm)))

    for (game, team), total in team_time.items():
        length = 2400 + 300 * max(0, max_period[game] - 4)
        stats[league_of.get(game)]["team_time_off"].append(abs(total - length) > 5)

    print(f"{'league':8} {'player-games':>12} {'min |diff|':>10} {'>2 min':>7} {'>5 min':>7} "
          f"{'+/- exact':>9} {'+/- |diff|>5':>12} {'team time off':>13}")
    for league in sorted(k for k in stats if k is not None):
        s = stats[league]
        md, pe, pd, tt = s["min_diff"], s["pm_exact"], s["pm_diff"], s["team_time_off"]
        print(f"{LEAGUES.get(league, league):8} {len(md):12} {statistics.fmean(md):10.2f} "
              f"{sum(d > 2 for d in md) / len(md):7.1%} {sum(d > 5 for d in md) / len(md):7.1%} "
              f"{statistics.fmean(pe):9.1%} {sum(d > 5 for d in pd) / len(pd):12.1%} {statistics.fmean(tt):13.1%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
