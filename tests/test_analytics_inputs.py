"""Archetype-label fingerprints: an output built from other labels must not be mixed into a newer one."""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "analytics"))

from analyze_archetype_fit import synergy_model_pairs  # noqa: E402
from common import archetype_labels_sha256, connect, ensure_schema, labels_used, record_labels_used  # noqa: E402


def make_db(tmp_path):
    path = tmp_path / "arc.db"
    sqlite3.connect(path).close()
    connection = connect(path)
    ensure_schema(connection, {"player_archetypes", "synergy_pairs", "analytics_inputs"})
    connection.execute("PRAGMA foreign_keys = OFF")          # after the schema script; labels need no player rows
    return connection


def set_labels(connection, primary_for_player_1):
    columns = {row[1]: row for row in connection.execute("PRAGMA table_info(player_archetypes)")}
    required = [name for name, row in columns.items() if row[3] and row[4] is None and not row[5]]
    with connection:
        connection.execute("DELETE FROM player_archetypes")
        for player, primary in ((1, primary_for_player_1), (2, "Shooter")):
            values = {"player_id": player, "scope": "profile", "as_of_season_id": 20252026,
                      "primary_archetype": primary, "position_group": "guard"}
            for name in required:                            # fill any other NOT NULL column without a default
                values.setdefault(name, 0 if "INT" in columns[name][2].upper() or "REAL" in columns[name][2].upper() else "x")
            names = ", ".join(values)
            connection.execute(f"INSERT INTO player_archetypes ({names}) VALUES ({', '.join('?' for _ in values)})",
                               list(values.values()))


def write_synergy(connection, labels):
    with connection:
        record_labels_used(connection, "synergy_pairs", labels)
        connection.execute("DELETE FROM synergy_pairs")
        connection.execute(
            "INSERT INTO synergy_pairs (archetype_a, archetype_b, off_effect, def_effect, net_effect, off_se, def_se, "
            "net_se, net_ci_low, net_ci_high, off_possessions, def_possessions) "
            "VALUES ('Shooter', 'Floor general', 1, 1, 2.0, .5, .5, .7, 1, 3, 5000, 5000)")


def test_fingerprint_follows_labels(tmp_path):
    connection = make_db(tmp_path)
    assert archetype_labels_sha256(connection) is None       # no labels yet
    set_labels(connection, "Floor general")
    first = archetype_labels_sha256(connection)
    assert first == archetype_labels_sha256(connection)      # deterministic
    set_labels(connection, "Slasher")
    assert archetype_labels_sha256(connection) != first


def test_record_is_upserted(tmp_path):
    connection = make_db(tmp_path)
    assert labels_used(connection, "synergy_pairs") is None
    with connection:
        record_labels_used(connection, "synergy_pairs", "a")
        record_labels_used(connection, "synergy_pairs", "b")
    assert labels_used(connection, "synergy_pairs") == "b"
    assert connection.execute("SELECT COUNT(*) FROM analytics_inputs").fetchone()[0] == 1


def test_synergy_pairs_used_only_when_built_from_the_same_labels(tmp_path):
    connection = make_db(tmp_path)
    set_labels(connection, "Floor general")
    labels = archetype_labels_sha256(connection)

    assert synergy_model_pairs(connection, labels) == ({}, "missing")       # synergy never recorded

    write_synergy(connection, labels)
    model, status = synergy_model_pairs(connection, labels)
    assert status == "current"
    assert model == {("Floor general", "Shooter"): (2.0, .7)}

    set_labels(connection, "Slasher")                                        # archetypes rebuilt afterwards
    assert synergy_model_pairs(connection, archetype_labels_sha256(connection)) == ({}, "stale")


def test_ensure_schema_creates_inputs_table_when_outputs_exist(tmp_path):
    """Writers ask for analytics_inputs explicitly: ensure_schema returns early when every requested table
    exists, so an older database with synergy_pairs but no analytics_inputs must still get the table."""
    path = tmp_path / "old.db"
    sqlite3.connect(path).close()
    connection = connect(path)
    ensure_schema(connection, {"synergy_pairs"})
    connection.execute("DROP TABLE analytics_inputs")
    ensure_schema(connection, {"synergy_pairs", "analytics_inputs"})
    assert connection.execute("SELECT name FROM sqlite_master WHERE name = 'analytics_inputs'").fetchone()
