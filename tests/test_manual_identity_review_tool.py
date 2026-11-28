import json
import sqlite3
import tempfile
import unittest
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from arc_identity_review_tool.identity_review_app import ensure_tables, load_queue


class ManualIdentityReviewQueueTests(unittest.TestCase):
    def setUp(self):
        handle, name = tempfile.mkstemp(suffix=".db")
        import os
        os.close(handle)
        self.path = Path(name)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript((ROOT / "database" / "schema.sql").read_text(encoding="utf-8"))
        self.db.execute("INSERT INTO leagues(league_id,name) VALUES(1,'Test League')")
        self.db.execute("INSERT INTO seasons(season_id,label,start_year,end_year) VALUES(20252026,'2025-26',2025,2026)")
        self.db.execute("INSERT INTO teams(team_id,canonical_name) VALUES(1,'Test Team')")
        self.db.execute("INSERT INTO players(player_id,canonical_name,first_name,last_name) VALUES(1,'Karmo Kilk','Karmo','Kilk')")
        ensure_tables(self.db)

    def tearDown(self):
        self.db.close()
        self.path.unlink(missing_ok=True)

    def _add_review(self, game_id, match_id, jersey):
        self.db.execute("INSERT INTO games(game_id,league_id,season_id,status) VALUES(?,1,20252026,'pending')", (game_id,))
        review = {
            "key": f"1|kkilk||{jersey}|{game_id}", "game_id": game_id,
            "league_id": 1, "season_id": 20252026, "team_id": 1,
            "raw_name": "K. Kilk", "canonical_name_hint": "Kardo Kilk",
            "first_name": "Kardo", "last_name": "Kilk",
            "provider": "fiba_livestats", "jersey_number": str(jersey),
            "reason": "Ambiguous identity: best score 0.50 is below the auto-match threshold and above the creation floor. Manual review required.",
            "candidate_players": [{"player_id": 1, "canonical_name": "Karmo Kilk", "confidence": 0.5}],
        }
        self.db.execute("""INSERT INTO failed_imports
            (game_id,league_id,season_id,provider,match_id,error_type,error_message,context_json)
            VALUES(?,1,20252026,'fiba_livestats',?,'identity_review','review',?)""",
            (game_id, match_id, json.dumps({"identity_reviews": [review]})))

    def test_same_full_name_is_one_review_across_games(self):
        self._add_review("game-1", "match-1", 7)
        self._add_review("game-2", "match-2", 9)
        queue = load_queue(self.db)
        self.assertEqual(len(queue), 1)
        self.assertTrue(queue[0]["reusable"])
        self.assertEqual(queue[0]["canonical_name"], "Kardo Kilk")
        self.assertEqual(len(queue[0]["occurrences"]), 2)

    def test_initial_only_name_is_scoped_to_single_occurrence(self):
        self.db.execute("INSERT INTO games(game_id,league_id,season_id,status) VALUES('game-initial',1,20252026,'pending')")
        review = {
            "key": "1|jsmith||7|a", "game_id": "game-initial", "team_id": 1,
            "raw_name": "J. Smith", "canonical_name_hint": "J. Smith",
            "provider": "fiba_livestats", "reason": "best score 0.50 is below the auto-match threshold and above the creation floor",
            "candidate_players": [{"player_id": 1, "canonical_name": "Karmo Kilk", "confidence": 0.5}],
        }
        self.db.execute("""INSERT INTO failed_imports
            (game_id,league_id,season_id,provider,match_id,error_type,error_message,context_json)
            VALUES('game-initial',1,20252026,'fiba_livestats','match-initial','identity_review','review',?)""",
            (json.dumps({"identity_reviews": [review]}),))
        queue = load_queue(self.db)
        self.assertEqual(len(queue), 1)
        self.assertFalse(queue[0]["reusable"])

    def test_existing_exact_canonical_player_is_added_as_candidate(self):
        self.db.execute("INSERT INTO players(player_id,canonical_name,first_name,last_name,identity_status) VALUES(354,'Ojars Silins',NULL,NULL,'unverified')")
        self._add_review("game-ojars", "match-ojars", 4)
        # Replace the generic Kardo review payload with the actual Ojars occurrence.
        self.db.execute("""UPDATE failed_imports SET context_json=? WHERE game_id='game-ojars'""", (json.dumps({"identity_reviews": [{
            "key": "2|osilins||4|13", "game_id": "game-ojars", "team_id": 1,
            "raw_name": "O. Silins", "canonical_name_hint": "Ojars Silins",
            "first_name": "Ojars", "last_name": "Silins",
            "provider": "fiba_livestats", "jersey_number": "4",
            "reason": "Ambiguous identity: best score 0.50 is below the auto-match threshold and above the creation floor. Manual review required.",
            "candidate_players": [{"player_id": 1, "canonical_name": "Karlis Silins", "confidence": 0.5}],
        }]}),))
        queue = load_queue(self.db)
        self.assertEqual(len(queue), 1)
        by_id = {int(c["player_id"]): c for c in queue[0]["candidates"]}
        self.assertIn(354, by_id)
        self.assertEqual(by_id[354]["canonical_name"], "Ojars Silins")
        self.assertEqual(by_id[354]["match_basis"], "exact_canonical_name")

    def test_exact_existing_player_is_candidate_even_without_resolver_candidates(self):
        self.db.execute("INSERT INTO players(player_id,canonical_name,first_name,last_name) VALUES(354,'Ojars Silins','Ojars','Silins')")
        self._add_review("game-ojars-empty", "match-ojars-empty", 4)
        self.db.execute("""UPDATE failed_imports SET context_json=? WHERE game_id='game-ojars-empty'""", (json.dumps({"identity_reviews": [{
            "key": "2|osilins||4|13", "game_id": "game-ojars-empty", "team_id": 1,
            "raw_name": "O. Silins", "canonical_name_hint": "Ojars Silins",
            "first_name": "Ojars", "last_name": "Silins", "provider": "fiba_livestats",
            "reason": "best score 0.50 is below the auto-match threshold and above the creation floor",
            "candidate_players": [],
        }]}),))
        queue = load_queue(self.db)
        self.assertEqual(len(queue), 1)
        self.assertEqual([c["player_id"] for c in queue[0]["candidates"]], [354])


if __name__ == "__main__":
    unittest.main()
