"""Review queue and decisions for the ARC identity review tool (no UI code).

The queue is built from the newest staged candidate of every game whose
import is waiting for an identity decision. Items are grouped by natural
scope (league, season, team code, source name), so one decision covers one
player-team-season. Decisions become scoped overrides (see
scripts/identity/overrides.py) written to the overrides file and the
database; nothing here edits players, aliases or external IDs directly. The
importer applies the decision on the next run (--retry-reviews).
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.identity.overrides import (  # noqa: E402
    Scope,
    latest_scope_for_player,
    load_overrides,
    make_override,
    overrides_path,
    save_overrides,
    scope_player_ids,
    sync_overrides_to_db,
    upsert_override,
)
from scripts.identity.utils import source_full_name  # noqa: E402

# Reviews that are a consequence of another review in the same game, not a
# question of their own.
_NON_DECISIONS = {"withheld_cascade"}

REASON_TEXT = {
    "name_candidate_unconfirmed": "Sama nimega ARC mängija on olemas, aga tiim/hooaeg/särk/provider ei kinnita.",
    "duplicate_source_name": "Samas rosteris on kaks sama nimega mängijat ja täisnimi neid ei erista.",
    "duplicate_in_game": "Kaks esinemist samas mängus said sama ARC mängija.",
    "external_id_conflict": "Provideri ID on juba seotud teise ARC mängijaga.",
    "provider_conflict": "Basket.ee ja API-Sports annavad vastuolulise tulemuse.",
    "provider_ambiguous": "Provideri rosteris on mitu sobivat kandidaati.",
    "provider_unconfirmed": "Provideri kandidaat leiti nime järgi, aga särk/ID ei kinnita.",
    "provider_jersey_conflict": "Provideri rosteri särginumber ei klapi LiveStatsiga.",
    "provider_known_id_conflict": "Juba seotud provideri ID ja LiveStatsi särginumber on vastuolus.",
    "provider_local_conflict": "Provider ja ARC ajalugu osutavad eri mängijatele.",
    "provider_local_unlinked": "Provider kinnitab mängija, aga ARC-is on sarnane identiteet.",
    "local_ambiguous": "Mitu ARC mängijat sobivad sama tugevalt.",
    "override_target_missing": "Varasem otsus viitab ulatusele, mida ARC-is (veel) pole.",
    "override_target_ambiguous": "Varasem otsus viitab ulatusele, mis vastab mitmele mängijale.",
}


@dataclass
class ReviewGroup:
    scope: Scope
    provider: str
    display_name: str
    raw_name: str
    reason_code: str
    reason: str
    jerseys: set[str] = field(default_factory=set)
    team_ids: set[int] = field(default_factory=set)
    games: list[dict[str, object]] = field(default_factory=list)
    candidates: "OrderedDict[int, dict[str, object]]" = field(default_factory=OrderedDict)
    provider_candidates: list[dict[str, object]] = field(default_factory=list)

    @property
    def needs_jersey_scope(self) -> bool:
        return self.reason_code == "duplicate_source_name"


def open_db(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise FileNotFoundError(f"Andmebaasi ei leitud: {path}")
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def pending_reviews(connection: sqlite3.Connection) -> list[tuple[dict[str, object], dict[str, object]]]:
    """(game row, review) for every game whose newest candidate needs review."""
    rows = connection.execute(
        """
        SELECT c.game_id, c.candidate_json, s.match_id, g.season_id, g.game_date
        FROM source_import_analytical_candidates c
        JOIN source_livestats_games s ON s.game_id = c.game_id
        JOIN games g ON g.game_id = c.game_id
        WHERE c.status = 'review_required'
          AND c.candidate_id = (SELECT MAX(candidate_id) FROM source_import_analytical_candidates x WHERE x.game_id = c.game_id)
        ORDER BY g.season_id, COALESCE(g.game_date, ''), c.game_id
        """
    ).fetchall()
    result = []
    for row in rows:
        try:
            reviews = json.loads(row["candidate_json"]).get("reviews", [])
        except json.JSONDecodeError:
            continue
        for review in reviews:
            result.append((dict(row), review))
    return result


def load_queue(connection: sqlite3.Connection) -> list[ReviewGroup]:
    groups: "OrderedDict[tuple[object, ...], ReviewGroup]" = OrderedDict()
    for game, review in pending_reviews(connection):
        code = str(review.get("reason_code") or "review")
        if code in _NON_DECISIONS:
            continue
        team_code = review.get("team_code")
        name_key = review.get("source_name_key")
        if not team_code or not name_key:
            continue
        jersey = str(review.get("jersey_number") or "") or None
        scope = Scope(
            int(review["league_id"]), int(review["season_id"]), str(team_code), str(name_key),
            jersey if code == "duplicate_source_name" else None,
        )
        key = (review.get("provider"), scope)
        group = groups.get(key)
        if group is None:
            full = source_full_name(review.get("first_name"), review.get("last_name"), review.get("canonical_name_hint"))
            group = groups[key] = ReviewGroup(
                scope=scope,
                provider=str(review.get("provider") or "fiba_livestats"),
                display_name=full or str(review.get("raw_name") or ""),
                raw_name=str(review.get("raw_name") or ""),
                reason_code=code,
                reason=str(review.get("reason") or ""),
            )
        if jersey:
            group.jerseys.add(jersey)
        if review.get("team_id") is not None:
            group.team_ids.add(int(review["team_id"]))
        group.games.append({"game_id": game["game_id"], "match_id": game["match_id"], "game_date": game["game_date"]})
        for candidate in review.get("candidate_players") or []:
            if candidate.get("player_id") is None:
                continue
            player_id = int(candidate["player_id"])
            if player_id not in group.candidates:
                group.candidates[player_id] = dict(candidate)
        for info in review.get("candidate_information") or []:
            if info not in group.provider_candidates:
                group.provider_candidates.append(info)
    for group in groups.values():
        for player_id, candidate in group.candidates.items():
            candidate.setdefault("canonical_name", player_name(connection, player_id))
            candidate["history"] = player_history(connection, player_id)
    return list(groups.values())


def player_name(connection: sqlite3.Connection, player_id: int) -> str:
    row = connection.execute("SELECT canonical_name FROM players WHERE player_id = ?", (player_id,)).fetchone()
    return str(row[0]) if row else f"(ARC {player_id})"


def player_history(connection: sqlite3.Connection, player_id: int) -> list[dict[str, object]]:
    """Seasons, teams and jerseys an ARC player has in promoted games."""
    rows = connection.execute(
        """
        SELECT g.season_id, t.canonical_name AS team, pg.provider_team_id AS team_code,
               GROUP_CONCAT(DISTINCT pg.shirt_number) AS jerseys, COUNT(*) AS games,
               MIN(g.game_date) AS first_game, MAX(g.game_date) AS last_game
        FROM player_games pg
        JOIN games g ON g.game_id = pg.game_id
        LEFT JOIN teams t ON t.team_id = pg.team_id
        WHERE pg.player_id = ?
        GROUP BY g.season_id, pg.team_id
        ORDER BY g.season_id, first_game
        """,
        (player_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def team_names(connection: sqlite3.Connection, team_ids: set[int]) -> list[str]:
    names = []
    for team_id in sorted(team_ids):
        row = connection.execute("SELECT canonical_name FROM teams WHERE team_id = ?", (team_id,)).fetchone()
        names.append(str(row[0]) if row else f"team {team_id}")
    return names


def decide_same_as(connection: sqlite3.Connection, database_path: Path, group: ReviewGroup,
                   player_id: int, note: str | None = None) -> dict[str, object]:
    """Record: this scope is the same person as ARC player *player_id*."""
    target = latest_scope_for_player(connection, player_id)
    if target is None:
        raise ValueError(
            f"ARC mängijal {player_id} pole veel ühtegi imporditud mängu, millele otsust siduda. "
            "Impordi enne tema varasem mäng või vali 'Uus mängija'."
        )
    if target.season_id == group.scope.season_id and target.team_code.casefold() == group.scope.team_code.casefold() \
            and target.name_key == group.scope.name_key and not group.needs_jersey_scope:
        raise ValueError("Valitud mängija on sama ulatusega; otsust pole vaja.")
    if scope_player_ids(connection, target) != {player_id}:
        raise ValueError(f"Sihtulatus ei tuvasta mängijat {player_id} üheselt.")
    return _save(connection, database_path, make_override(group.scope, "same_as", target, provider=group.provider, note=note))


def decide_new_player(connection: sqlite3.Connection, database_path: Path, group: ReviewGroup,
                      note: str | None = None) -> dict[str, object]:
    """Record: this scope is a different person from every existing candidate."""
    return _save(connection, database_path, make_override(group.scope, "new_player", provider=group.provider, note=note))


def _save(connection: sqlite3.Connection, database_path: Path, override: dict[str, object]) -> dict[str, object]:
    path = overrides_path(database_path)
    rows = upsert_override(load_overrides(path), override)
    save_overrides(rows, path)
    with connection:
        sync_overrides_to_db(connection, rows)
    return override


def retry_command(database_path: Path) -> str:
    return f'node scripts/import/import_livestats_games.mjs --retry-reviews'
