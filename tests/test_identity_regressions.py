"""Regression tests for the 2026-11-28 identity audit and the 2026-11-29 policy.

Policy: names discover candidates; identity needs evidence. Clearly different
full names are different people. Across seasons, an exact full-name match is
accepted only with one corroborating signal (same ARC team in another
season, or the same jersey before). Abbreviated aliases are not evidence.
"""

from __future__ import annotations

import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.identity.exceptions import ManualReviewRequired  # noqa: E402
from scripts.identity.models import IdentityContext, ResolverStatus  # noqa: E402
from scripts.identity.resolver import IdentityResolver, _score_name  # noqa: E402
from scripts.identity.utils import source_full_name, source_name_key  # noqa: E402

LEAGUE = 1
S1, S2 = 20232024, 20242025


def make_db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript((ROOT / "database" / "schema.sql").read_text(encoding="utf-8"))
    db.execute("INSERT INTO leagues (league_id, name) VALUES (1, 'L')")
    for season in (S1, S2):
        db.execute("INSERT INTO seasons VALUES (?, ?, 2023, 2024, CURRENT_TIMESTAMP)", (season, str(season)))
    for team_id in (10, 20):
        db.execute("INSERT INTO teams (team_id, canonical_name) VALUES (?, ?)", (team_id, f"Team {team_id}"))
    db.commit()
    return db


def player(db, player_id, first, last, aliases=()):
    db.execute(
        "INSERT INTO players (player_id, canonical_name, first_name, last_name) VALUES (?, ?, ?, ?)",
        (player_id, f"{first} {last}", first, last),
    )
    for alias in aliases:
        db.execute("INSERT INTO player_aliases (player_id, alias_name) VALUES (?, ?)", (player_id, alias))
    db.commit()


def played(db, player_id, *, team, season, jersey, game):
    db.execute("INSERT OR IGNORE INTO games (game_id, league_id, season_id) VALUES (?, ?, ?)", (game, LEAGUE, season))
    db.execute(
        "INSERT INTO player_games (game_id, player_id, team_id, player_name, team_name, shirt_number) VALUES (?, ?, ?, ?, ?, ?)",
        (game, player_id, team, "x", "x", jersey),
    )
    db.commit()


def ctx(raw, first=None, last=None, *, team=10, season=S2, jersey="7", photo=None):
    return IdentityContext(
        raw_name=raw, team_id=team, season_id=season, league_id=LEAGUE, jersey_number=jersey,
        provider="fiba_livestats", first_name=first, last_name=last, photo_key=photo,
    )


class AliasAndScoring(unittest.TestCase):
    def test_rejected_candidate_does_not_learn_alias(self):
        db = make_db()
        player(db, 1, "Karmo", "Kilk")
        played(db, 1, team=10, season=S2, jersey="7", game="g1")
        with self.assertRaises(ManualReviewRequired):
            IdentityResolver(db).resolve(ctx("K. Kilk", jersey="12"))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM player_aliases").fetchone()[0], 0)

    def test_confirmed_candidate_learns_alias(self):
        db = make_db()
        player(db, 1, "Karmo", "Kilk")
        played(db, 1, team=10, season=S2, jersey="7", game="g1")
        result = IdentityResolver(db).resolve(ctx("K. Kilk", jersey="7"))
        self.assertEqual(result.player_id, 1)
        self.assertEqual(
            [row[0] for row in db.execute("SELECT alias_name FROM player_aliases WHERE player_id = 1")],
            ["K. Kilk"],
        )

    def test_abbreviated_alias_is_not_strong_evidence(self):
        record = {"canonical_name": "Karmo Kilk", "first_name": "Karmo", "last_name": "Kilk", "aliases": ["K. Kilk"]}
        self.assertLessEqual(_score_name("K. Kilk", record), 0.80)
        full_alias = {"canonical_name": "Karmo Kilk", "first_name": "Karmo", "last_name": "Kilk", "aliases": ["Kilk Karmo"]}
        self.assertEqual(_score_name("Kilk Karmo", full_alias), 0.95)


class DifferentPeople(unittest.TestCase):
    def test_different_full_first_name_creates_new_player(self):
        db = make_db()
        player(db, 1, "Karmo", "Kilk")
        played(db, 1, team=10, season=S2, jersey="7", game="g1")
        result = IdentityResolver(db).resolve(ctx("K. Kilk", "Kardo", "Kilk", jersey="12"))
        self.assertEqual(result.status, ResolverStatus.CREATED)
        self.assertNotEqual(result.player_id, 1)

    def test_spelling_variant_with_same_jersey_history_is_reviewed(self):
        db = make_db()
        player(db, 1, "Kristian", "Kask")
        played(db, 1, team=10, season=S2, jersey="7", game="g1")
        with self.assertRaises(ManualReviewRequired):
            IdentityResolver(db).resolve(ctx("K. Kask", "Kristjan", "Kask", jersey="7"))


class CrossSeason(unittest.TestCase):
    def setUp(self):
        self.db = make_db()
        player(self.db, 1, "Mart", "Tamm")
        played(self.db, 1, team=10, season=S1, jersey="5", game="s1g1")

    def test_same_team_other_season_matches(self):
        result = IdentityResolver(self.db).resolve(ctx("M. Tamm", "Mart", "Tamm", team=10, jersey="9"))
        self.assertEqual(result.player_id, 1)

    def test_same_jersey_other_team_matches(self):
        result = IdentityResolver(self.db).resolve(ctx("M. Tamm", "Mart", "Tamm", team=20, jersey="5"))
        self.assertEqual(result.player_id, 1)

    def test_jersey_change_within_same_team_and_season_matches(self):
        # Real case: Ralf Küttis, TalTech 2021-22, #35 in 19 games, then #32.
        played(self.db, 1, team=10, season=S2, jersey="35", game="s2g1")
        result = IdentityResolver(self.db).resolve(ctx("M. Tamm", "Mart", "Tamm", team=10, jersey="32"))
        self.assertEqual(result.player_id, 1)

    def test_recorded_middle_name_matches_with_signal(self):
        # Real case: "Arturs Vucins" vs ARC "Arturs Henrijs Vucins", same team and jersey.
        player(self.db, 3, "Arturs Henrijs", "Vucins")
        played(self.db, 3, team=20, season=S1, jersey="0", game="s1g3")
        result = IdentityResolver(self.db).resolve(ctx("A. Vucins", "Arturs", "Vucins", team=20, jersey="0"))
        self.assertEqual(result.player_id, 3)

    def test_unique_full_name_matches_new_team_and_jersey(self):
        # Policy 2026-11-29 (measured: 5 decisions instead of 84 on 1131 games).
        result = IdentityResolver(self.db).resolve(ctx("M. Tamm", "Mart", "Tamm", team=20, jersey="9"))
        self.assertEqual(result.player_id, 1)

    def test_strict_league_policy_requires_signal(self):
        with self.assertRaises(ManualReviewRequired) as raised:
            IdentityResolver(self.db, signal_required_leagues=(LEAGUE,)).resolve(
                ctx("M. Tamm", "Mart", "Tamm", team=20, jersey="9"))
        self.assertEqual(raised.exception.reason_code, "name_candidate_unconfirmed")

    def test_initials_only_never_use_cross_season_rule(self):
        with self.assertRaises(ManualReviewRequired):
            IdentityResolver(self.db).resolve(ctx("M. Tamm", team=10, jersey="9"))

    def test_two_exact_full_name_candidates_require_review(self):
        player(self.db, 2, "Mart", "Tamm")
        played(self.db, 2, team=20, season=S1, jersey="11", game="s1g2")
        with self.assertRaises(ManualReviewRequired):
            IdentityResolver(self.db).resolve(ctx("M. Tamm", "Mart", "Tamm", team=10, jersey="9"))


class PhotoKey(unittest.TestCase):
    def test_photo_key_links_and_confirms(self):
        db = make_db()
        resolver = IdentityResolver(db)
        created = resolver.resolve(ctx("A. Ots", "Andres", "Ots", team=10, season=S1, jersey="4", photo="a" * 32))
        played(db, created.player_id, team=10, season=S1, jersey="4", game="p1")
        moved = resolver.resolve(ctx("A. Ots", "Andres", "Ots", team=20, season=S2, jersey="8", photo="a" * 32))
        self.assertEqual(moved.player_id, created.player_id)

    def test_photo_key_with_different_name_is_ignored_not_merged(self):
        db = make_db()
        resolver = IdentityResolver(db)
        first = resolver.resolve(ctx("A. Ots", "Andres", "Ots", photo="b" * 32))
        other = resolver.resolve(ctx("P. Mets", "Peeter", "Mets", photo="b" * 32))
        self.assertNotEqual(first.player_id, other.player_id)
        owners = db.execute(
            "SELECT player_id FROM player_external_ids WHERE provider = 'livestats_photo' AND external_player_id = ?",
            ("b" * 32,),
        ).fetchall()
        self.assertEqual([row[0] for row in owners], [first.player_id])


class SourceNameKey(unittest.TestCase):
    def test_full_name_rules(self):
        self.assertEqual(source_full_name("Kardo", "Kilk"), "Kardo Kilk")
        self.assertIsNone(source_full_name("K.", "Kilk"))
        self.assertIsNone(source_full_name(None, None, "K. Kilk"))
        self.assertEqual(source_name_key("K. Kilk", "Kardo", "Kilk"), "kardokilk")
        self.assertEqual(source_name_key("Ojārs Siliņš"), "ojarssilins")


if __name__ == "__main__":
    unittest.main()
