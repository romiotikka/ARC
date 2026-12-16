"""Review tool logic: scoped queue and override decisions (no UI)."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "arc_identity_review_tool"))

from review_logic import decide_new_player, decide_same_as, load_queue, open_db  # noqa: E402
from scripts.identity.overrides import load_overrides, overrides_path  # noqa: E402


def build_db(path: Path) -> None:
    db = sqlite3.connect(path)
    db.executescript((ROOT / "database" / "schema.sql").read_text(encoding="utf-8"))
    db.execute("INSERT INTO leagues (league_id, name) VALUES (1, 'L')")
    db.execute("INSERT INTO seasons VALUES (20242025, '24-25', 2024, 2025, CURRENT_TIMESTAMP)")
    db.execute("INSERT INTO teams (team_id, canonical_name) VALUES (1, 'Rapla'), (2, 'Ogre')")
    db.execute("INSERT INTO players (player_id, canonical_name, first_name, last_name) VALUES (7, 'Lock Wan Lam', 'Lock Wan', 'Lam')")
    for game in ("g1", "g2", "g3"):
        db.execute("INSERT INTO games (game_id, league_id, season_id, game_date) VALUES (?, 1, 20242025, ?)", (game, game))
        db.execute(
            "INSERT INTO source_livestats_games (game_id, league_id, season_id, provider_game_id, match_id, json_url) VALUES (?, 1, 20242025, ?, ?, 'x')",
            (game, game, f"m-{game}"),
        )
    db.execute(
        "INSERT INTO player_games (game_id, player_id, team_id, provider_team_id, player_name, team_name, shirt_number) VALUES ('g1', 7, 1, 'RAP', 'L. Lam', 'Rapla', '5')"
    )
    review = {
        "key": "1|llam||6|p1", "game_id": None, "league_id": 1, "season_id": 20242025, "team_id": 2,
        "team_code": "OGR", "raw_name": "L. Lam", "first_name": "Lock Wan", "last_name": "Lam",
        "source_name_key": "lockwanlam", "jersey_number": "6", "provider": "fiba_livestats",
        "reason_code": "name_candidate_unconfirmed", "reason": "...",
        "candidate_players": [{"player_id": 7, "canonical_name": "Lock Wan Lam"}],
    }
    cascade = dict(review, key="other", raw_name="A. Bee", source_name_key="aabee", reason_code="withheld_cascade")
    # Two waiting games for the same player-team-season collapse into one decision.
    for run, game in (("r2", "g2"), ("r3", "g3")):
        db.execute("INSERT INTO source_import_runs (import_run_id, provider, capture_kind, status) VALUES (?, 'fiba_livestats', 'initial_import', 'failed')", (run,))
        db.execute("INSERT INTO source_game_snapshots (game_id, provider, capture_kind, payload_gzip, captured_body_sha256) VALUES (?, 'fiba_livestats', 'initial_import', x'00', ?)", (game, (game * 64)[:64]))
        snapshot = db.execute("SELECT snapshot_id FROM source_game_snapshots WHERE game_id = ?", (game,)).fetchone()[0]
        db.execute("INSERT INTO source_import_run_snapshots VALUES (?, ?)", (run, snapshot))
        db.execute("INSERT INTO source_snapshot_normalizations (snapshot_id, game_id, normalizer_version, normalized_json_gzip, normalized_sha256, status) VALUES (?, ?, 'v', x'00', ?, 'complete')", (snapshot, game, (game * 64)[:64]))
        norm = db.execute("SELECT normalization_id FROM source_snapshot_normalizations WHERE game_id = ?", (game,)).fetchone()[0]
        payload = {"reviews": [dict(review, game_id=game), dict(cascade, game_id=game)]}
        db.execute(
            "INSERT INTO source_import_analytical_candidates (import_run_id, game_id, snapshot_id, normalization_id, status, candidate_json) VALUES (?, ?, ?, ?, 'review_required', ?)",
            (run, game, snapshot, norm, json.dumps(payload)),
        )
    db.commit()
    db.close()


class ReviewLogicTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "arc2.db"
        build_db(self.db_path)
        self.con = open_db(self.db_path)

    def tearDown(self):
        self.con.close()
        self.temp.cleanup()

    def test_queue_groups_by_scope_and_skips_cascades(self):
        queue = load_queue(self.con)
        self.assertEqual(len(queue), 1)
        group = queue[0]
        self.assertEqual((group.scope.team_code, group.scope.name_key, group.scope.jersey_number), ("OGR", "lockwanlam", None))
        self.assertEqual(len(group.games), 2)
        self.assertEqual(list(group.candidates), [7])
        self.assertEqual(group.candidates[7]["history"][0]["team_code"], "RAP")

    def test_same_as_writes_scoped_override_to_file_and_db(self):
        group = load_queue(self.con)[0]
        override = decide_same_as(self.con, self.db_path, group, 7, "transfer")
        self.assertEqual(override["decision"], "same_as")
        self.assertEqual((override["target_team_code"], override["target_name_key"]), ("RAP", "lockwanlam"))
        self.assertEqual(overrides_path(self.db_path), self.db_path.parent / "identity_overrides.json")
        self.assertEqual(len(load_overrides(overrides_path(self.db_path))), 1)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM identity_overrides").fetchone()[0], 1)
        # The tool never touches identity tables directly.
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM player_aliases").fetchone()[0], 0)
        self.assertEqual(self.con.execute("SELECT identity_status FROM players WHERE player_id = 7").fetchone()[0], "unverified")

    def test_new_player_decision_replaces_previous_decision_for_scope(self):
        group = load_queue(self.con)[0]
        decide_same_as(self.con, self.db_path, group, 7)
        decide_new_player(self.con, self.db_path, group)
        rows = load_overrides(overrides_path(self.db_path))
        self.assertEqual([row["decision"] for row in rows], ["new_player"])

    def test_same_as_requires_an_imported_target(self):
        self.con.execute("INSERT INTO players (player_id, canonical_name) VALUES (8, 'Nobody Yet')")
        group = load_queue(self.con)[0]
        with self.assertRaises(ValueError):
            decide_same_as(self.con, self.db_path, group, 8)


if __name__ == "__main__":
    unittest.main()
