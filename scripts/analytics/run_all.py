"""Rebuild the whole analytics layer in order.

  1. build_possessions.py   possessions, possession_segments
  2. build_shot_tags.py     shot_tags
  3. build_player_stats.py  player_game_stats, team_game_stats (+ season views)
  4. build_assists.py       assist_links, player_game_playmaking, assist_pairs (+ data/assist_report.json)
  5. build_rapm.py          player_rapm
  6. validate_analytics.py  stat_stabilization (+ data/analytics_validation.json)
  7. build_archetypes.py    player_archetypes (+ view v_player_archetype_current)

Every step replaces its own tables only; source data is never touched. Stops at the
first failing step.

Usage:
  py scripts/analytics/run_all.py
  py scripts/analytics/run_all.py --bootstrap 50     # faster RAPM intervals
"""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
STEPS = ["build_possessions.py", "build_shot_tags.py", "build_player_stats.py", "build_assists.py", "build_rapm.py",
         "validate_analytics.py", "build_archetypes.py"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=None)
    parser.add_argument("--bootstrap", type=int, default=200)
    args = parser.parse_args()
    for step in STEPS:
        command = [sys.executable, str(HERE / step)]
        if args.database:
            command += ["--database", args.database]
        if step == "build_rapm.py":
            command += ["--bootstrap", str(args.bootstrap)]
        print(f"=== {step}", flush=True)
        started = time.monotonic()
        result = subprocess.run(command)
        print(f"=== {step}: exit {result.returncode} in {time.monotonic() - started:.0f} s", flush=True)
        if result.returncode != 0:
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
