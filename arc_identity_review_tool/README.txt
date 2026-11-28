ARC IDENTITY REVIEW TOOL

Purpose
  Rare, scoped human identity decisions. The resolver decides everything it
  has evidence for; this tool shows only the questions it could not answer.

Run (ARC root, Windows)
  py arc_identity_review_tool\identity_review_app.py --database data\arc2.db
  node scripts\import\import_livestats_games.mjs --retry-reviews

How a decision works
  - One decision = one player-team-season (league, season, LiveStats team code,
    source name). It never applies to another team or season.
  - "Sama inimene kui valitud kandidaat" -> same_as (stored as the candidate's
    own team/season/name, not as an ARC ID, so it survives rebuilds).
  - "Uus mängija" -> new_player.
  - Saved to data\identity_overrides.json (commit it to git) and the database.
  - Nothing is pre-selected. The tool never edits players, aliases or
    provider IDs; the importer applies decisions on the next run.

Logic lives in review_logic.py (tested by tests\test_manual_identity_review_tool.py).
See docs\REBUILD_AND_REVIEW.md for reason codes.
