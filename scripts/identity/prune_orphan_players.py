"""Clean up ARC players left without games (after merges and re-imports).

A merged or split player keeps his external ids (API-Sports, BNXT, LiveStats photo) and aliases
after his games have been re-imported under another player. The resolver trusts external ids
first, so the next game carrying such an id would attach to the empty record again and undo the
merge. For every player with no player_games row this tool

  * deletes his player_external_ids and player_aliases (the resolver re-learns them on the
    player who now holds the games), and
  * deletes the player row itself when nothing else references it (identity decision history
    keeps a reference to old decisions; such rows stay, harmless without ids).

  py scripts/identity/prune_orphan_players.py            # show the plan
  py scripts/identity/prune_orphan_players.py --apply    # do it

Run after re-importing the games listed by merge_players.py.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3

ROOT_DIR = Path(__file__).resolve().parents[2]


def referencing_columns(connection: sqlite3.Connection) -> list[tuple[str, str]]:
    """(table, column) pairs with a foreign key to players, except ids/aliases/games."""
    skip = {"player_external_ids", "player_aliases", "player_games"}
    found = []
    for (table,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
        if table in skip:
            continue
        for fk in connection.execute(f'PRAGMA foreign_key_list("{table}")'):
            if fk[2] == "players":
                found.append((table, fk[3]))
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", type=Path, default=ROOT_DIR / "data" / "arc2.db")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(str(args.database), timeout=60)
    orphans = connection.execute(
        """SELECT player_id, canonical_name FROM players p
           WHERE NOT EXISTS (SELECT 1 FROM player_games pg WHERE pg.player_id = p.player_id)
           ORDER BY player_id"""
    ).fetchall()
    # one scan per referencing column for all orphans together (some columns have no index)
    connection.execute("CREATE TEMP TABLE orphan_ids (player_id INTEGER PRIMARY KEY)")
    connection.executemany("INSERT INTO orphan_ids VALUES (?)", [(p,) for p, _ in orphans])
    used = {p: [] for p, _ in orphans}
    for table, column in referencing_columns(connection):
        for (player_id,) in connection.execute(
                f'SELECT DISTINCT "{column}" FROM "{table}" WHERE "{column}" IN (SELECT player_id FROM orphan_ids)'):
            used[player_id].append(f"{table}.{column}")
    plan = []
    for player_id, name in orphans:
        ids = connection.execute("SELECT COUNT(*) FROM player_external_ids WHERE player_id = ?", (player_id,)).fetchone()[0]
        aliases = connection.execute("SELECT COUNT(*) FROM player_aliases WHERE player_id = ?", (player_id,)).fetchone()[0]
        used_by = used[player_id]
        plan.append((player_id, name, ids, aliases, used_by))
        keep = f"keep row (referenced by {', '.join(used_by)})" if used_by else "delete row"
        print(f"  {player_id:>6} {name!r}: {ids} external id(s), {aliases} alias(es); {keep}")
    print(f"{len(plan)} player(s) without games")
    if not args.apply:
        print("dry run: nothing changed (use --apply)")
        return 0
    with connection:
        for player_id, _name, _ids, _aliases, used_by in plan:
            connection.execute("DELETE FROM player_external_ids WHERE player_id = ?", (player_id,))
            connection.execute("DELETE FROM player_aliases WHERE player_id = ?", (player_id,))
            if not used_by:
                connection.execute("DELETE FROM players WHERE player_id = ?", (player_id,))
    print("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
