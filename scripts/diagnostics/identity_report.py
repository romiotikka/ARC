#!/usr/bin/env python3
"""Read-only identity/import health report for an ARC database.

    py scripts/diagnostics/identity_report.py --database data/arc2.db

Writes data/identity_report.json (small; safe to share): import status per
season, failed games, waiting reviews with their evidence, override
resolution, possible duplicate players, and provider link statistics.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.identity.overrides import Scope, load_overrides, overrides_path, scope_player_ids  # noqa: E402
from scripts.identity.utils import normalize_alias  # noqa: E402


def rows(con: sqlite3.Connection, sql: str, *params) -> list[dict]:
    return [dict(row) for row in con.execute(sql, params).fetchall()]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", default="data/arc2.db")
    parser.add_argument("--output", default=None)
    args = parser.parse_args()
    db_path = Path(args.database).resolve()
    con = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    report: dict[str, object] = {"database": str(db_path)}

    report["per_season"] = rows(con, """
        SELECT s.season_id, COUNT(*) AS eligible,
               SUM(a.game_id IS NOT NULL) AS imported,
               SUM(g.status = 'identity_review_required') AS review,
               SUM(g.status IN ('boxscore_import_failed','promotion_failed')) AS failed
        FROM source_livestats_games s JOIN games g USING (game_id)
        LEFT JOIN active_reconstructions a ON a.game_id = s.game_id
        WHERE COALESCE(g.status,'') NOT IN ('scheduled','not_played','source_unavailable')
        GROUP BY s.season_id ORDER BY s.season_id""")
    report["counts"] = rows(con, """SELECT
        (SELECT COUNT(*) FROM players) AS players, (SELECT COUNT(*) FROM teams) AS teams,
        (SELECT COUNT(*) FROM player_games) AS player_games, (SELECT COUNT(*) FROM events) AS events,
        (SELECT COUNT(*) FROM identity_overrides) AS overrides_in_db""")[0]
    report["failed_games"] = rows(con, """
        SELECT g.game_id, g.status, f.error_type, substr(f.error_message, 1, 220) AS message
        FROM games g LEFT JOIN failed_imports f ON f.game_id = g.game_id AND f.status = 'pending'
        WHERE g.status IN ('boxscore_import_failed','promotion_failed') ORDER BY g.game_id""")

    reviews = []
    reason_counts: Counter[str] = Counter()
    for row in con.execute("""
        SELECT c.game_id, c.candidate_json FROM source_import_analytical_candidates c
        JOIN games g ON g.game_id = c.game_id
        WHERE c.status = 'review_required' AND g.status = 'identity_review_required'
          AND c.candidate_id = (SELECT MAX(candidate_id) FROM source_import_analytical_candidates x WHERE x.game_id = c.game_id)
        ORDER BY c.game_id"""):
        for review in json.loads(row["candidate_json"]).get("reviews", []):
            reason_counts[review.get("reason_code")] += 1
            if review.get("reason_code") == "withheld_cascade":
                continue
            reviews.append({
                "game_id": row["game_id"],
                **{k: review.get(k) for k in ("season_id", "team_code", "raw_name", "first_name", "last_name",
                                              "jersey_number", "reason_code", "reason")},
                "candidate_players": review.get("candidate_players"),
                "candidate_information": review.get("candidate_information"),
            })
    report["review_reason_counts"] = dict(reason_counts)
    report["reviews"] = reviews

    resolved = []
    for override in load_overrides(overrides_path(db_path)):
        item = {k: override.get(k) for k in ("season_id", "team_code", "source_name_key", "decision",
                                              "target_season_id", "target_team_code", "target_name_key")}
        if override.get("decision") == "same_as":
            item["target_player_ids"] = sorted(scope_player_ids(con, Scope(
                int(override["target_league_id"]), int(override["target_season_id"]),
                str(override["target_team_code"]), str(override["target_name_key"]),
                override.get("target_jersey_number"))))
        item["scope_player_ids"] = sorted(scope_player_ids(con, Scope(
            int(override["league_id"]), int(override["season_id"]), str(override["team_code"]),
            str(override["source_name_key"]), override.get("jersey_number"))))
        resolved.append(item)
    report["overrides"] = resolved

    by_name: dict[str, list[int]] = defaultdict(list)
    for row in con.execute("SELECT player_id, canonical_name FROM players"):
        by_name[normalize_alias(row["canonical_name"])].append(int(row["player_id"]))
    duplicates = []
    for key, ids in by_name.items():
        if len(ids) < 2:
            continue
        duplicates.append({
            "name_key": key,
            "players": [{
                "player_id": pid,
                "canonical_name": con.execute("SELECT canonical_name FROM players WHERE player_id=?", (pid,)).fetchone()[0],
                "history": rows(con, """SELECT g.season_id, pg.provider_team_id AS team, GROUP_CONCAT(DISTINCT pg.shirt_number) AS jerseys, COUNT(*) AS games
                    FROM player_games pg JOIN games g USING (game_id) WHERE pg.player_id=? GROUP BY 1,2""", pid),
                "external_ids": rows(con, "SELECT provider, external_player_id FROM player_external_ids WHERE player_id=? AND provider<>'livestats_photo'", pid),
            } for pid in ids],
        })
    report["same_canonical_name_players"] = duplicates
    report["provider_links"] = rows(con, "SELECT provider, COUNT(*) AS n FROM player_external_ids GROUP BY provider")
    report["multi_team_player_seasons"] = rows(con, """
        SELECT p.canonical_name, g.season_id, GROUP_CONCAT(DISTINCT pg.provider_team_id) AS teams, COUNT(*) AS games
        FROM player_games pg JOIN games g USING (game_id) JOIN players p USING (player_id)
        GROUP BY pg.player_id, g.season_id HAVING COUNT(DISTINCT pg.team_id) > 1 ORDER BY g.season_id""")

    output = Path(args.output) if args.output else db_path.parent / "identity_report.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"Wrote {output}")
    for season in report["per_season"]:
        print(f"  {season['season_id']}: eligible={season['eligible']} imported={season['imported']} review={season['review']} failed={season['failed']}")
    print(f"  waiting decisions: {len(reviews)}  possible duplicate names: {len(duplicates)}")


if __name__ == "__main__":
    main()
