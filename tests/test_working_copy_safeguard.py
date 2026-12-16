"""The identity bridge resolves against an in-memory working copy, not the real database.

Regression (2026-12-15): the working copy left out player_games.minutes, and the resolver's
concurrent-team safeguard ignores rows without minutes, so it never fired during imports and
two players busy with other teams the same season were merged into one ARC player.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.identity.exceptions import ManualReviewRequired  # noqa: E402
from scripts.identity.models import IdentityContext  # noqa: E402
from scripts.identity.resolve_livestats_players import SCHEMA_PATH, open_working_copy  # noqa: E402
from scripts.identity.resolver import IdentityResolver  # noqa: E402


def _source_database(path: Path) -> None:
    db = sqlite3.connect(path)
    db.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    db.execute("PRAGMA foreign_keys = OFF")
    for (trigger,) in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
        db.execute(f'DROP TRIGGER "{trigger}"')
    columns = {row[1] for row in db.execute("PRAGMA table_info(players)")}
    assert {"player_id", "canonical_name"} <= columns
    db.execute("INSERT INTO teams (team_id, canonical_name) VALUES (1, 'Honka'), (2, 'Dinamo')")
    db.execute("INSERT INTO players (player_id, first_name, last_name, canonical_name) "
               "VALUES (7, 'Anthony', 'Roberts', 'Anthony Roberts')")
    db.execute("INSERT INTO player_external_ids (player_id, provider, external_player_id) "
               "VALUES (7, 'fiba_livestats', 'x7')")
    games = (("d1", 4, "2024-09-21", 2), ("d2", 4, "2025-05-19", 2), ("h1", 6, "2024-10-05", None))
    for game_id, league, date, team in games:
        db.execute("INSERT INTO games (game_id, league_id, season_id, game_date, status) VALUES (?, ?, 20242025, ?, 'x')",
                   (game_id, league, date))
        if team:
            db.execute("INSERT INTO player_games (game_id, player_id, team_id, player_name, team_name, minutes) "
                       "VALUES (?, 7, ?, 'A. Roberts', 'Dinamo', '30:00')", (game_id, team))
    db.commit()
    db.close()


def test_working_copy_keeps_minutes_and_safeguard_fires(tmp_path: Path) -> None:
    source = tmp_path / "arc.db"
    _source_database(source)
    copy = open_working_copy(source.resolve())
    copy.row_factory = sqlite3.Row
    assert copy.execute("SELECT COUNT(minutes) FROM player_games").fetchone()[0] == 2

    resolver = IdentityResolver(db=copy)
    context = IdentityContext(raw_name="A. Roberts", first_name="Anthony", last_name="Roberts", team_id=1,
                              season_id=20242025, league_id=6, game_id="h1",
                              provider="fiba_livestats", external_player_id="x7")
    with pytest.raises(ManualReviewRequired) as error:
        resolver.resolve(context)
    assert error.value.reason_code == "concurrent_team_conflict"
