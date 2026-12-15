"""Merge ARC players that are one person (e.g. the same player in two leagues).

Every natural scope (league, season, team, name) of each source player gets a
``same_as`` decision pointing at the target player's own scope. Decisions go
through scripts/identity/overrides.py like the review tool's, so they survive a
rebuild. Afterwards re-import the listed games so they are promoted under the
target player.

  py scripts/identity/merge_players.py 2329:679 2232:270            # show the plan
  py scripts/identity/merge_players.py 2329:679 2232:270 --apply    # save decisions

Then re-import the listed games and run prune_orphan_players.py --apply: the emptied
records keep their external ids otherwise, and the next game carrying such an id would
land on them again.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT_DIR))

from scripts.identity.overrides import (  # noqa: E402
    Scope, describe, latest_scope_for_player, load_overrides, make_override, overrides_path,
    save_overrides, scope_player_ids, sync_overrides_to_db, upsert_override,
)
from scripts.identity.utils import source_name_key  # noqa: E402


def player_scopes(connection: sqlite3.Connection, player_id: int) -> list[Scope]:
    """Distinct (league, season, team) scopes of a player, each naming only that player."""
    rows = connection.execute(
        """
        SELECT DISTINCT g.league_id, g.season_id, pg.provider_team_id,
               pg.player_name, o.first_name, o.last_name, p.canonical_name
        FROM player_games pg
        JOIN games g ON g.game_id = pg.game_id
        JOIN players p ON p.player_id = pg.player_id
        LEFT JOIN source_player_occurrences o ON o.player_occurrence_id = pg.source_player_occurrence_id
        WHERE pg.player_id = ? AND pg.provider_team_id IS NOT NULL
        """,
        (player_id,),
    ).fetchall()
    found: dict[tuple, Scope] = {}
    for league_id, season_id, team, raw, first, last, canonical in rows:
        key = (league_id, season_id, str(team).casefold())
        if key in found:
            continue
        for name_key in dict.fromkeys(k for k in (
                source_name_key(raw, first, last) if first and last else None,
                source_name_key(raw), source_name_key(canonical)) if k):
            scope = Scope(int(league_id), int(season_id), str(team), name_key)
            if scope_player_ids(connection, scope) == {player_id}:
                found[key] = scope
                break
    return list(found.values())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pairs", nargs="+", help="SOURCE:TARGET ARC player ids; SOURCE is merged into TARGET")
    parser.add_argument("--database", type=Path, default=ROOT_DIR / "data" / "arc2.db")
    parser.add_argument("--note", default="cross-league merge (merge_players.py)")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(str(args.database), timeout=30)
    planned, match_ids, problems = [], set(), []
    for pair in args.pairs:
        source, target = (int(x) for x in pair.split(":"))
        names = dict(connection.execute(
            "SELECT player_id, canonical_name FROM players WHERE player_id IN (?, ?)", (source, target)))
        target_scope = latest_scope_for_player(connection, target)
        scopes = player_scopes(connection, source)
        if target_scope is None or not scopes:
            problems.append(f"{pair}: no unique scope for {'target' if target_scope is None else 'source'}")
            continue
        for scope in scopes:
            planned.append(make_override(scope, "same_as", target_scope,
                                         note=f"{args.note}: '{names.get(source)}' = '{names.get(target)}'"))
        match_ids.update(r[0] for r in connection.execute(
            """SELECT DISTINCT s.match_id FROM player_games pg
               JOIN source_livestats_games s ON s.game_id = pg.game_id WHERE pg.player_id = ?""", (source,)))

    for row in planned:
        print(f"  same_as  {describe(row)}")
    for line in problems:
        print(f"  PROBLEM  {line}")
    print(f"{len(match_ids)} game(s) to re-import")
    if not args.apply:
        print("dry run: nothing saved (use --apply)")
        return 0
    path = overrides_path(args.database)
    rows = load_overrides(path)
    for row in planned:
        rows = upsert_override(rows, row)
    save_overrides(rows, path)
    sync_overrides_to_db(connection, rows)
    connection.commit()
    print(f"saved {len(planned)} decision(s) to {path}")
    print("match ids: " + " ".join(sorted(map(str, match_ids))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
