"""Turn basket.ee identity evidence into scoped ARC identity decisions.

Reads data/basket_player_profiles.json (written by enrich_players_from_basket.py) and
the cached basket.ee game pages, and proposes overrides for data/identity_overrides.json:

  * one basket.ee profile -> two ARC players  (e.g. "Dijkstra" vs "Dijksta")
      => same_as: every scope of the smaller ARC player points to the larger one.
  * one ARC player -> two basket.ee profiles with clearly different people
     (different birth year and height, e.g. Roberts Berzins 2001 vs Roberts Valdis Bērziņš 2009)
      => new_player: the scopes (season, team, jersey) where the minority profile
         played become their own person.

Nothing is written without --apply (and a typed confirmation). Decisions go through
scripts/identity/overrides.py exactly like the review tool, so they survive a rebuild.
Afterwards the script prints the reprocess commands for the affected seasons.

  py scripts/identity/fix_basket_identity_conflicts.py            # show the plan
  py scripts/identity/fix_basket_identity_conflicts.py --apply    # save decisions
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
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
sys.path.insert(0, str(Path(__file__).resolve().parent))
from enrich_players_from_basket import BASKET_EE, CACHE_DIR, Fetcher, name_score, parse_game_page  # noqa: E402

DEFAULT_DATABASE_PATH = ROOT_DIR / "data" / "arc2.db"
DEFAULT_REPORT_PATH = ROOT_DIR / "data" / "basket_player_profiles.json"
NOTE = "basket.ee evidence (fix_basket_identity_conflicts.py)"


def player_scopes(connection: sqlite3.Connection, player_id: int, game_ids: set[str] | None = None) -> list[Scope]:
    """Distinct natural scopes of a player; each must identify that player uniquely."""
    rows = connection.execute(
        """
        SELECT DISTINCT g.league_id, g.season_id, pg.provider_team_id, pg.shirt_number, pg.game_id,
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
    for league_id, season_id, team, jersey, game_id, raw, first, last, canonical in rows:
        if game_ids is not None and game_id not in game_ids:
            continue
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


def games_count(connection: sqlite3.Connection, player_id: int) -> int:
    return connection.execute("SELECT COUNT(*) FROM player_games WHERE player_id = ?", (player_id,)).fetchone()[0]


def plan_duplicates(connection: sqlite3.Connection, conflict: dict) -> tuple[list[dict], list[str], set[int]]:
    players = {int(k): v for k, v in conflict["arc_players"].items()}
    ranked = sorted(players, key=lambda p: (
        name_score(conflict["basket_name"] or "", {"canonical_name": players[p], "player_name": players[p]}),
        games_count(connection, p)), reverse=True)
    target, source = ranked[0], ranked[1]
    target_scope = latest_scope_for_player(connection, target)
    problems, overrides, seasons = [], [], set()
    if target_scope is None:
        return [], [f"{players[target]} ({target}): no unique scope to point to"], seasons
    scopes = player_scopes(connection, source)
    if not scopes:
        problems.append(f"{players[source]} ({source}): no unique scope found")
    for scope in scopes:
        overrides.append(make_override(scope, "same_as", target_scope, note=f"{NOTE}: '{players[source]}' = '{players[target]}'"))
        seasons.add(scope.season_id)
    return overrides, problems, seasons


def plan_split(connection: sqlite3.Connection, conflict: dict, fetcher: Fetcher) -> tuple[list[dict], list[str], set[int]]:
    player_id = int(conflict["arc_player_id"])
    basket = conflict["basket"]
    main_pid = max(basket, key=lambda pid: basket[pid]["games"])
    other_pids = [pid for pid in basket if pid != main_pid]

    # which of this player's games show the other basket.ee profile
    rows = connection.execute(
        """
        SELECT pg.game_id, COALESCE(s.provider_game_id, SUBSTR(pg.game_id, INSTR(pg.game_id, '_') + 1)) AS gid,
               g.season_id, pg.provider_team_id, pg.shirt_number
        FROM player_games pg JOIN games g ON g.game_id = pg.game_id
        LEFT JOIN source_livestats_games s ON s.game_id = pg.game_id
        WHERE pg.player_id = ?
        """,
        (player_id,),
    ).fetchall()
    other_games, main_games, unknown = set(), set(), []
    by_scope: dict[tuple, dict[str, set]] = defaultdict(lambda: {"other": set(), "main": set(), "jerseys_other": set(), "jerseys_main": set()})
    for game_id, gid, season_id, team, jersey in rows:
        text = fetcher.get(f"{BASKET_EE}?gid={gid}", CACHE_DIR / "games" / f"{gid}.html")
        pids = {row.pid for row in parse_game_page(text)} if text else None
        side = None
        if pids is not None:
            if pids & set(other_pids):
                side = "other"
            elif main_pid in pids:
                side = "main"
        if side is None:
            unknown.append(game_id)
            continue
        (other_games if side == "other" else main_games).add(game_id)
        bucket = by_scope[(season_id, str(team).casefold())]
        bucket[side].add(game_id)
        bucket[f"jerseys_{side}"].add(str(jersey))

    problems, overrides, seasons = [], [], set()
    if unknown:
        problems.append(f"{len(unknown)} game(s) of ARC {player_id}: basket.ee page missing or player not on it: {unknown[:10]}")
    for scope in player_scopes(connection, player_id, other_games):
        bucket = by_scope[(scope.season_id, scope.team_code.casefold())]
        if bucket["main"]:
            shared = bucket["jerseys_other"] & bucket["jerseys_main"]
            if shared or len(bucket["jerseys_other"]) != 1:
                problems.append(f"{scope.season_id} {scope.team_code}: both people on the team and jerseys do not separate them")
                continue
            scope = Scope(scope.league_id, scope.season_id, scope.team_code, scope.name_key, next(iter(bucket["jerseys_other"])))
        overrides.append(make_override(scope, "new_player", note=(
            f"{NOTE}: basket.ee {', '.join(other_pids)} ({', '.join(basket[p]['name'] for p in other_pids)}, "
            f"b. {', '.join(str(basket[p]['birth_date']) for p in other_pids)}) is not basket.ee {main_pid} "
            f"({basket[main_pid]['name']}, b. {basket[main_pid]['birth_date']})")))
        seasons.add(scope.season_id)
    if not overrides and not problems:
        problems.append(f"ARC {player_id}: no game found for basket.ee {other_pids}")
    return overrides, problems, seasons


def is_clear_split(conflict: dict) -> bool:
    """Different people: birth years at least 2 apart AND heights at least 5 cm apart."""
    values = list(conflict["basket"].values())
    years = [int(v["birth_date"][:4]) for v in values if v.get("birth_date")]
    heights = [v["height_cm"] for v in values if v.get("height_cm")]
    return (len(years) >= 2 and max(years) - min(years) >= 2
            and len(heights) >= 2 and max(heights) - min(heights) >= 5)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--report", default=str(DEFAULT_REPORT_PATH))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args()

    database_path = Path(args.database).resolve()
    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    connection = sqlite3.connect(database_path)
    fetcher = Fetcher(delay=1.0, offline=False)
    try:
        overrides, problems, seasons, skipped = [], [], set(), []
        for conflict in report.get("conflicts", []):
            if conflict.get("type") == "one_basket_id_many_arc_players":
                planned = plan_duplicates(connection, conflict)
            elif conflict.get("type") == "one_arc_player_many_basket_ids" and is_clear_split(conflict):
                planned = plan_split(connection, conflict, fetcher)
            else:
                skipped.append(f"{conflict.get('arc_name')}: same person, basket.ee profiles disagree on birth date "
                               f"({', '.join(str(v.get('birth_date')) for v in conflict['basket'].values())}) - no identity change")
                continue
            overrides.extend(planned[0])
            problems.extend(planned[1])
            seasons |= planned[2]

        print("PLANNED DECISIONS")
        for row in overrides:
            print(f"  {row['decision']:10s} {describe(row)}")
            print(f"             note: {row['note']}")
        if skipped:
            print("NO CHANGE")
            for line in skipped:
                print(f"  {line}")
        if problems:
            print("NEEDS A HUMAN")
            for line in problems:
                print(f"  {line}")
        if not overrides:
            print("nothing to save")
            return 0
        if not args.apply:
            print("\ndry run: nothing saved (use --apply)")
            return 0
        if not args.yes and input(f"Save {len(overrides)} decision(s) to {overrides_path(database_path)}? Type 'yes': ").strip().lower() != "yes":
            print("aborted, nothing saved")
            return 0
        path = overrides_path(database_path)
        rows = load_overrides(path)
        for row in overrides:
            rows = upsert_override(rows, row)
        save_overrides(rows, path)
        with connection:
            sync_overrides_to_db(connection, rows)
        print(f"saved {len(overrides)} decision(s) to {path}")
        print("\nApply them to the imported games:")
        for season in sorted(seasons):
            print(f"  node scripts/import/import_livestats_games.mjs --reprocess-all --season {season}")
        print("then refresh player attributes:")
        print("  py scripts/identity/enrich_players_from_basket.py --apply")
        return 0
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
