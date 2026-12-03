"""Command-line identity decision (same rules as the review app).

  py arc_identity_review_tool/decide.py --database data/arc2.db --list
  py arc_identity_review_tool/decide.py --database data/arc2.db --name "Shungu" --same-as 453
  py arc_identity_review_tool/decide.py --database data/arc2.db --name "Shungu" --new-player

Also for an already imported duplicate that never reached review (e.g. a
misspelled name): give the scope explicitly
  py arc_identity_review_tool/decide.py --season 20262027 --team KCB --name-key jordanamariontillmonn --same-as <id>

--name matches the review's source name (case-insensitive substring). The
decision is written to data/identity_overrides.json and the database; already
imported games of that scope follow it after:
  node scripts/import/import_livestats_games.mjs --reprocess-all --season <season_id>
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review_logic import (  # noqa: E402
    ReviewGroup, _save, decide_new_player, decide_same_as, load_queue, open_db, player_name,
)
from scripts.identity.overrides import Scope, latest_scope_for_player, make_override, scope_player_ids  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default="data/arc2.db")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--name")
    parser.add_argument("--same-as", type=int)
    parser.add_argument("--new-player", action="store_true")
    parser.add_argument("--note")
    parser.add_argument("--season", type=int)
    parser.add_argument("--team")
    parser.add_argument("--name-key")
    parser.add_argument("--league", type=int, default=1)
    parser.add_argument("--find", help="list ARC players whose name contains this text")
    args = parser.parse_args()

    database_path = Path(args.database).resolve()
    connection = open_db(database_path)
    if args.find:
        needle = f"%{args.find}%"
        for row in connection.execute(
            """SELECT p.player_id, p.canonical_name, group_concat(DISTINCT g.season_id || ':' || pg.provider_team_id) AS scopes, count(pg.game_id) AS games
               FROM players p LEFT JOIN player_games pg USING (player_id) LEFT JOIN games g USING (game_id)
               WHERE p.canonical_name LIKE ? GROUP BY p.player_id ORDER BY p.player_id""",
            (needle,),
        ):
            print(f"ARC {row[0]}  {row[1]}  games={row[3]}  {row[2] or '-'}")
        return 0
    if args.season or args.team or args.name_key:
        return decide_scope(connection, database_path, args)
    queue = load_queue(connection)
    if args.list or not args.name:
        for group in queue:
            scope = group.scope
            candidates = ", ".join(f"{pid} {player_name(connection, pid)}" for pid in group.candidates)
            print(f"{scope.season_id} {scope.team_code} {scope.name_key} ({group.reason_code}) games={len(group.games)} candidates: {candidates or '-'}")
        if not queue:
            print("No identity decisions waiting.")
        return 0

    needle = args.name.casefold().replace(" ", "")
    matches = [group for group in queue if needle in group.scope.name_key.casefold()]
    if len(matches) != 1:
        print(f"--name {args.name!r} matches {len(matches)} waiting decision(s); be more specific.")
        return 1
    if bool(args.same_as) == bool(args.new_player):
        print("Give exactly one of --same-as <ARC player id> or --new-player.")
        return 1
    group = matches[0]
    if args.same_as:
        override = decide_same_as(connection, database_path, group, args.same_as, note=args.note)
        print(f"Saved: {group.scope.season_id} {group.scope.team_code} {group.scope.name_key} = ARC {args.same_as} {player_name(connection, args.same_as)}")
    else:
        override = decide_new_player(connection, database_path, group, note=args.note)
        print(f"Saved: {group.scope.season_id} {group.scope.team_code} {group.scope.name_key} = new player")
    print(f"override_id={override['override_id']}")
    return 0


def decide_scope(connection, database_path: Path, args) -> int:
    if not (args.season and args.team and args.name_key) or not args.same_as:
        print("Scope mode needs --season, --team, --name-key and --same-as <ARC player id>.")
        return 1
    scope = Scope(args.league, args.season, args.team, args.name_key)
    found = scope_player_ids(connection, scope)
    if not found:
        print(f"No imported player matches {args.season} {args.team} {args.name_key}.")
        return 1
    target = latest_scope_for_player(connection, args.same_as)
    if target is None:
        print(f"ARC player {args.same_as} has no imported games to anchor the decision.")
        return 1
    if scope_player_ids(connection, target) != {args.same_as}:
        print(f"The target scope does not identify ARC {args.same_as} uniquely.")
        return 1
    override = _save(connection, database_path, make_override(scope, "same_as", target, note=args.note))
    print(f"Saved: {args.season} {args.team} {args.name_key} (now ARC {sorted(found)}) = ARC {args.same_as} {player_name(connection, args.same_as)}")
    print(f"override_id={override['override_id']}")
    print(f"Apply to imported games: node scripts/import/import_livestats_games.mjs --reprocess-all --season {args.season}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
