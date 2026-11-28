ARC Identity Review v3 – install and use
=======================================

This is a source-code patch for the ARC project version supplied on 2026-11-20.
It does not include or replace data/arc2.db.

WHAT CHANGED
------------
1. Review items with the same provider and full source name are grouped across
   games. One manual decision covers those repeated occurrences.
2. The decision is saved in manual_identity_resolutions in arc2.db.
3. The LiveStats Python identity bridge reads that table before normal resolver
   matching. Later games/seasons with the same full source name reuse the chosen
   ARC player_id.
4. A short name such as "K. Kilk" is NOT used as a global identity key. If the
   full source name is "Kardo Kilk", the decision is attached to that full name;
   an existing "K. Kilk" alias owned by Karmo Kilk is not reassigned.
5. If a reliable full source name is unavailable, the manual decision is scoped
   to that exact game occurrence only. It is not propagated to other games.
6. Manual decisions are labelled decision_source='manual' in the identity
   decision set. The source decision history remains immutable.

INSTALL
-------
1. Close ARC scripts and the old identity review window.
2. Back up the database from the ARC project root:

   Copy-Item .\data\arc2.db ".\data\arc2.before_identity_review_$(Get-Date -Format yyyyMMdd_HHmmss).db"

3. Extract this patch ZIP directly into the existing ARC project root and allow
   files to be overwritten. The ZIP paths begin with database/, scripts/,
   arc_identity_review_tool/, and tests/ – there is no extra ARC/ parent folder.
4. The review app creates manual_identity_resolutions if it is not present.
   The updated database/schema.sql also creates it for fresh databases.

START REVIEW
------------
Run PowerShell from the ARC project root:

   py .\arc_identity_review_tool\identity_review_app.py --database .\data\arc2.db

The queue only contains the intended low-score candidate reviews. Cascade-blocked
rows and other review categories are excluded. Repeated full names across games
are shown once, with the number of affected games/occurrences.

For each identity, choose an existing ARC player or create a new player using the
full name. The app saves the persistent mapping and an audit record in one DB
transaction. Conflicting short aliases are left unchanged.

REIMPORT AFFECTED GAMES
-----------------------
After the review window shows the retry commands, run the displayed commands from
the ARC project root. The command format is:

   node .\scripts\import\import_livestats_games.mjs --match-id "MATCH_ID"

Use the actual match IDs shown by the app. Do not use `py` to run the .mjs file.

VALIDATION PERFORMED
--------------------
- Resolver tests: 208 passed.
- Provider adapter tests: 36 passed.
- Lineup reconstructor tests: 47 passed.
- Manual review queue tests: 2 passed.
- Import identity integration: passed.
- Identity review integration: passed, including a regression where a human
  decision for James Smith is reused in a different game and reaches the staged
  PlayerGame/Event projection with decision_source='manual'.
- Python compilation and Node syntax checks: passed.

The tests used isolated temporary databases. The user's 677 MB production ARC
 database was not modified or used for these tests. Back it up before use.
