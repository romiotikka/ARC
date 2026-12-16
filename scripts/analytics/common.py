"""Shared helpers for the analytics layer.

Event order is the one used by scripts/core/lineup_reconstructor.py and
scripts/analytics/build_possessions.py: logical period (OT1 = 5, ...),
clock descending (with hundredths), then action number.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import math
from pathlib import Path
import re
import sqlite3
import sys

# player names (ā, ļ, š, ...) must not crash a Windows console or a redirected log
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DATABASE_PATH = ROOT_DIR / "data" / "arc2.db"
SCHEMA_PATH = ROOT_DIR / "database" / "schema.sql"

REGULAR_PERIOD_SECONDS = 600
OVERTIME_SECONDS = 300

# FIBA court (metres). LiveStats shot coordinates are 0..100 along the length (x)
# and 0..100 across the width (y); each team's shots switch sides at halftime.
COURT_LENGTH_M = 28.0
COURT_WIDTH_M = 15.0
BASKET_FROM_BASELINE_M = 1.575
PAINT_HALF_WIDTH_M = 2.45
PAINT_LENGTH_M = 5.8
RIM_RADIUS_M = 1.5
CORNER_THREE_FROM_BASELINE_M = 3.0
CORNER_THREE_MIN_SIDE_OFFSET_M = 5.5


def connect(database_path: Path | str, read_only: bool = False) -> sqlite3.Connection:
    path = Path(database_path).resolve()
    if not path.is_file():
        sys.exit(f"database not found: {path}")
    uri = path.as_uri() + ("?mode=ro" if read_only else "")
    connection = sqlite3.connect(uri, uri=True)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def archetype_labels_sha256(connection: sqlite3.Connection) -> str | None:
    """Fingerprint of the archetype labels the synergy family reads (player_archetypes, scope 'profile').
    None if the table does not exist or is empty."""
    try:
        rows = connection.execute(
            "SELECT player_id, as_of_season_id, primary_archetype, secondary_archetype, position_group "
            "FROM player_archetypes WHERE scope = 'profile' ORDER BY player_id, as_of_season_id").fetchall()
    except sqlite3.OperationalError:
        return None
    if not rows:
        return None
    digest = hashlib.sha256()
    for row in rows:
        digest.update(("\x1f".join("" if v is None else str(v) for v in row) + "\x1e").encode("utf-8"))
    return digest.hexdigest()


def record_labels_used(connection: sqlite3.Connection, output_table: str, labels_sha256: str | None) -> None:
    """Remember which archetype labels output_table was built from. Call inside the transaction that writes
    output_table, so the record and the rows change together."""
    connection.execute(
        "INSERT INTO analytics_inputs (output_table, archetype_labels_sha256, written_at) VALUES (?, ?, ?) "
        "ON CONFLICT(output_table) DO UPDATE SET archetype_labels_sha256 = excluded.archetype_labels_sha256, "
        "written_at = excluded.written_at",
        (output_table, labels_sha256, datetime.now().isoformat(timespec="seconds")))


def labels_used(connection: sqlite3.Connection, output_table: str) -> str | None:
    """Fingerprint recorded by record_labels_used, or None if never recorded."""
    try:
        row = connection.execute("SELECT archetype_labels_sha256 FROM analytics_inputs WHERE output_table = ?",
                                 (output_table,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def ensure_schema(connection: sqlite3.Connection, tables: set[str]) -> None:
    existing = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    if tables <= existing:
        return
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    missing = [t for t in tables - existing if f"EXISTS {t} " not in schema and f"EXISTS {t}\n" not in schema]
    if missing:
        sys.exit(f"{SCHEMA_PATH} does not define {missing}")
    connection.executescript(schema)  # every statement is IF NOT EXISTS


def logical_period(period: int | None, period_type: str | None) -> int:
    period = int(period or 0)
    if (period_type or "REGULAR").upper() in {"OVERTIME", "OT"} and period in {1, 2, 3, 4}:
        return 4 + period
    return period


def clock_key(clock: str | None) -> tuple[int, int, int]:
    parts = [int(p) for p in re.findall(r"\d+", clock or "")[:3]]
    parts += [0] * (3 - len(parts))
    return parts[0], parts[1], parts[2]


def clock_seconds(clock: str | None) -> float:
    minutes, seconds, hundredths = clock_key(clock)
    return minutes * 60 + seconds + hundredths / 100.0


def order_key(period: int, clock: str | None, action_number: int) -> tuple:
    return (period, tuple(-v for v in clock_key(clock)), action_number)


def subtype_sql(connection: sqlite3.Connection) -> tuple[str, str]:
    """JOIN and expression that recover the LiveStats subType of an event `e`."""
    event_columns = {row[1] for row in connection.execute("PRAGMA table_info(events)")}
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    parts, join = [], ""
    if "source_event_occurrence_id" in event_columns and "source_event_occurrences" in tables:
        join = "LEFT JOIN source_event_occurrences seo ON seo.event_occurrence_id = e.source_event_occurrence_id"
        parts.append("NULLIF(LOWER(seo.subtype), '')")
    parts.append("NULLIF(LOWER(json_extract(e.metadata_json, '$.subType')), '')")
    parts.append("NULLIF(LOWER(e.shot_move), '')")
    return join, "COALESCE(" + ", ".join(parts) + ")"


def shot_geometry(x: float | None, y: float | None) -> dict | None:
    """Distance to the nearest basket and offsets, in metres."""
    if x is None or y is None:
        return None
    from_baseline = (x if x <= 50 else 100.0 - x) * COURT_LENGTH_M / 100.0
    side_offset = (y - 50.0) * COURT_WIDTH_M / 100.0
    along = from_baseline - BASKET_FROM_BASELINE_M
    return {
        "distance_m": math.hypot(along, side_offset),
        "from_baseline_m": from_baseline,
        "side_offset_m": side_offset,
    }


def shot_zone(shot_type: str, geometry: dict | None) -> str | None:
    """rim, paint, midrange, corner3, above_break3 (2pt/3pt follow the official label)."""
    if geometry is None:
        return None
    if shot_type == "3pt":
        if (geometry["from_baseline_m"] <= CORNER_THREE_FROM_BASELINE_M
                and abs(geometry["side_offset_m"]) >= CORNER_THREE_MIN_SIDE_OFFSET_M):
            return "corner3"
        return "above_break3"
    if geometry["distance_m"] <= RIM_RADIUS_M:
        return "rim"
    if abs(geometry["side_offset_m"]) <= PAINT_HALF_WIDTH_M and geometry["from_baseline_m"] <= PAINT_LENGTH_M:
        return "paint"
    return "midrange"


def load_lineup_players(connection: sqlite3.Connection) -> dict[int, tuple[int, ...]]:
    return {row[0]: tuple(int(p) for p in row[1:]) for row in connection.execute(
        "SELECT lineup_id, player_1, player_2, player_3, player_4, player_5 FROM lineups")}


class LineupLocator:
    """Lineup on the floor for (team, logical period, event position) of one game."""

    def __init__(self, connection: sqlite3.Connection, game_id: str, position_of: dict[int, int]) -> None:
        import bisect  # local: keeps module import light
        self._bisect = bisect
        grouped: dict[tuple[str, int], list[tuple[int, int]]] = {}
        for team_id, period, start_action, lineup_id in connection.execute(
            "SELECT team_id, period, start_action_number, lineup_id FROM lineup_segments WHERE game_id = ?",
            (game_id,),
        ):
            start = position_of.get(start_action)
            if start is None:
                continue
            grouped.setdefault((str(team_id), int(period)), []).append((start, int(lineup_id)))
        self.index = {}
        for key, items in grouped.items():
            items.sort()
            self.index[key] = ([s for s, _ in items], [l for _, l in items])

    def lineup(self, team_id: str, period: int, position: int) -> int | None:
        entry = self.index.get((str(team_id), period))
        if not entry:
            return None
        starts, lineups = entry
        return lineups[max(self._bisect.bisect_right(starts, position) - 1, 0)]
