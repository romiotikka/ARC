"""Scoped human identity decisions ("overrides").

An override answers one question for one player-team-season scope:

    (provider, league_id, season_id, team_code, source_name_key[, jersey])

* ``same_as`` - this scope is the same person as the ARC player who holds a
  target scope (another team/season, described the same way);
* ``new_player`` - this scope is its own person; never merge it with an
  existing candidate.

Decisions are stored by natural source keys, never by ARC player_id, so they
survive a full rebuild. ``data/identity_overrides.json`` is the canonical copy
(commit it to git); the ``identity_overrides`` table is loaded from it.
Overrides are for rare cases; the resolver should decide everything else.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .utils import source_name_key

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_OVERRIDES_PATH = ROOT_DIR / "data" / "identity_overrides.json"

_COLUMNS = (
    "override_id", "provider", "league_id", "season_id", "team_code",
    "source_name_key", "jersey_number", "decision", "target_league_id",
    "target_season_id", "target_team_code", "target_name_key",
    "target_jersey_number", "note", "created_at",
)


@dataclass(frozen=True)
class Scope:
    league_id: int
    season_id: int
    team_code: str
    name_key: str
    jersey_number: str | None = None


def overrides_path(database_path: Path | str | None = None) -> Path:
    """The overrides file that belongs to a database: next to it, by name.

    data/arc2.db -> data/identity_overrides.json. ARC_IDENTITY_OVERRIDES wins.
    """
    configured = os.getenv("ARC_IDENTITY_OVERRIDES")
    if configured:
        return Path(configured)
    if database_path is not None:
        return Path(database_path).resolve().parent / "identity_overrides.json"
    return DEFAULT_OVERRIDES_PATH


def load_overrides(path: Path | None = None) -> list[dict[str, object]]:
    path = path or overrides_path()
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data.get("overrides", []) if isinstance(data, dict) else []
    if not isinstance(rows, list):
        raise ValueError(f"{path}: 'overrides' must be a list")
    return rows


def save_overrides(rows: list[dict[str, object]], path: Path | None = None) -> None:
    """Write the overrides file atomically, sorted for readable git diffs."""
    path = path or overrides_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(rows, key=lambda row: (str(row.get("created_at")), str(row.get("override_id"))))
    payload = {
        "version": 1,
        "description": (
            "Scoped ARC identity decisions. Edit only through "
            "arc_identity_review_tool; see scripts/identity/overrides.py."
        ),
        "overrides": ordered,
    }
    handle, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".identity_overrides.", suffix=".json")
    with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as file:
        json.dump(payload, file, ensure_ascii=False, indent=2)
        file.write("\n")
    os.replace(temp_name, path)


def sync_overrides_to_db(connection: sqlite3.Connection, rows: list[dict[str, object]]) -> int:
    """Replace the identity_overrides table with the file contents."""
    connection.execute("DELETE FROM identity_overrides")
    for row in rows:
        values = [row.get(column) for column in _COLUMNS]
        connection.execute(
            f"INSERT INTO identity_overrides ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' for _ in _COLUMNS)})",
            values,
        )
    return len(rows)


def make_override(
    scope: Scope,
    decision: str,
    target: Scope | None = None,
    *,
    provider: str = "fiba_livestats",
    note: str | None = None,
) -> dict[str, object]:
    if decision not in {"same_as", "new_player"}:
        raise ValueError(f"Unknown override decision {decision!r}")
    if (decision == "same_as") != (target is not None):
        raise ValueError("same_as requires a target scope; new_player must not have one")
    return {
        "override_id": uuid.uuid4().hex[:12],
        "provider": provider,
        "league_id": scope.league_id,
        "season_id": scope.season_id,
        "team_code": scope.team_code,
        "source_name_key": scope.name_key,
        "jersey_number": scope.jersey_number,
        "decision": decision,
        "target_league_id": target.league_id if target else None,
        "target_season_id": target.season_id if target else None,
        "target_team_code": target.team_code if target else None,
        "target_name_key": target.name_key if target else None,
        "target_jersey_number": target.jersey_number if target else None,
        "note": note,
        "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }


def upsert_override(rows: list[dict[str, object]], override: dict[str, object]) -> list[dict[str, object]]:
    """Replace any existing decision for the same scope (latest decision wins)."""
    def scope_of(row: dict[str, object]) -> tuple[object, ...]:
        return (
            row.get("provider"), row.get("league_id"), row.get("season_id"),
            str(row.get("team_code") or "").casefold(), row.get("source_name_key"),
            row.get("jersey_number") or "",
        )
    key = scope_of(override)
    return [row for row in rows if scope_of(row) != key] + [override]


def scope_player_ids(connection: sqlite3.Connection, scope: Scope) -> set[int]:
    """ARC players that already hold a natural scope in promoted games."""
    rows = connection.execute(
        """
        SELECT DISTINCT pg.player_id, pg.player_name, o.first_name, o.last_name,
               p.canonical_name, p.first_name AS p_first, p.last_name AS p_last
        FROM player_games pg
        JOIN games g ON g.game_id = pg.game_id
        LEFT JOIN source_player_occurrences o ON o.player_occurrence_id = pg.source_player_occurrence_id
        LEFT JOIN players p ON p.player_id = pg.player_id
        WHERE pg.player_id IS NOT NULL
          AND g.league_id = ? AND g.season_id = ?
          AND lower(trim(pg.provider_team_id)) = lower(trim(?))
          AND (? IS NULL OR TRIM(CAST(pg.shirt_number AS TEXT)) = TRIM(?))
        """,
        (scope.league_id, scope.season_id, scope.team_code, scope.jersey_number, scope.jersey_number),
    ).fetchall()
    matches: set[int] = set()
    for row in rows:
        keys = {
            source_name_key(row[1], row[2], row[3]),
            source_name_key(row[4], row[5], row[6]),
            source_name_key(row[1]),
        }
        if scope.name_key in keys:
            matches.add(int(row[0]))
    return matches


def latest_scope_for_player(connection: sqlite3.Connection, player_id: int) -> Scope | None:
    """A natural scope that identifies *player_id* uniquely (most recent first)."""
    rows = connection.execute(
        """
        SELECT g.league_id, g.season_id, pg.provider_team_id, pg.shirt_number,
               pg.player_name, o.first_name, o.last_name, p.canonical_name
        FROM player_games pg
        JOIN games g ON g.game_id = pg.game_id
        JOIN players p ON p.player_id = pg.player_id
        LEFT JOIN source_player_occurrences o ON o.player_occurrence_id = pg.source_player_occurrence_id
        WHERE pg.player_id = ? AND pg.provider_team_id IS NOT NULL
        ORDER BY g.season_id DESC, COALESCE(g.game_date, '') DESC, pg.player_game_id DESC
        """,
        (player_id,),
    ).fetchall()
    for league_id, season_id, team_code, jersey, raw_name, first, last, canonical in rows:
        # Prefer full names (source first/last, then ARC canonical) over the
        # abbreviated display name.
        for name_key in dict.fromkeys((
            source_name_key(raw_name, first, last) if first and last else None,
            source_name_key(canonical),
            source_name_key(raw_name),
        )):
            if not name_key:
                continue
            for jersey_value in (None, jersey):
                scope = Scope(int(league_id), int(season_id), str(team_code), name_key,
                              str(jersey_value) if jersey_value not in (None, "") else None)
                if scope_player_ids(connection, scope) == {int(player_id)}:
                    return scope
    return None


def describe(row: dict[str, object]) -> str:
    """One-line human description of an override."""
    scope = f"{row.get('team_code')} {row.get('season_id')} '{row.get('source_name_key')}'"
    if row.get("jersey_number"):
        scope += f" #{row['jersey_number']}"
    if row.get("decision") == "same_as":
        return (f"{scope} = same person as {row.get('target_team_code')} "
                f"{row.get('target_season_id')} '{row.get('target_name_key')}'")
    return f"{scope} = new player"


__all__ = [
    "DEFAULT_OVERRIDES_PATH", "Scope", "describe", "latest_scope_for_player",
    "load_overrides", "make_override", "overrides_path", "save_overrides",
    "scope_player_ids", "sync_overrides_to_db", "upsert_override", "asdict",
]
