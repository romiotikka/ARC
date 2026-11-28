ARC IDENTITY REVIEW TOOL — VERSION 2

Purpose
- Sequentially review low-score local identity matches only.
- Excludes cascade-blocked occurrences and provider-roster ambiguity/conflict cases.
- Saves each manual decision in the selected ARC SQLite database.

Run from the ARC repository root

  py arc_identity_review_tool/identity_review_app.py --database data/arc2.db

Alias conflict handling (important)
- A short alias such as “K. Kilk” may refer to more than one real player.
- The tool NEVER overwrites or reassigns an alias already owned by another ARC player.
- You can still confirm the current occurrence as an existing player or create a new player (e.g. Kardo Kilk).
- If the short alias conflicts, it is deliberately NOT added to the new player's global player_aliases. The decision and conflict status are recorded in arc_manual_identity_reviews.

Important limitation
The current LiveStats review payload shown in the supplied diagnostics has external_player_id=null. Therefore this UI cannot create a reliable provider-ID mapping for the occurrence. The current resolver/importer must be updated separately to read occurrence-level manual decisions from arc_manual_identity_reviews (or an equivalent scoped-decision table) before these decisions automatically resolve future imports. Do not assume that saving a decision here alone makes the next import resolve automatically.

Safety
- Back up data/arc2.db before use.
- Test against a copy of the database first.
- Does not delete failed_imports evidence.
- Does not change players.identity_status to verified.
