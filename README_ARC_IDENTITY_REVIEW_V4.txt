ARC Identity Review v4 – exact existing-player candidate fix
============================================================

This is an incremental patch for the ARC project and the v3 identity-review
patch already installed. It does not include or modify data/arc2.db.

FIX
---
The review queue now searches players.canonical_name for an exact full-name
match, even when that player was not returned by the resolver as a candidate.
Such matches are added to the candidate list and explicitly labelled
"täpne canonical_name". They are NOT auto-selected or auto-linked: the user
must still confirm the identity in the review UI.

This covers the Ojars Silins case: the existing ARC profile (player_id=354,
canonical_name='Ojars Silins') will be shown as a selectable candidate instead
of only showing Karlis Silins or blocking creation without a usable option.
The existing v3 manual-resolution persistence and LiveStats bridge remain
unchanged; once confirmed, the v3 code stores and reuses the manual decision.

INSTALL
-------
1. Close the identity review window.
2. From the ARC project root, back up the review tool:
   Copy-Item .\arc_identity_review_tool\identity_review_app.py .\arc_identity_review_tool\identity_review_app.before_v4.py
3. Extract this ZIP directly into the ARC project root and overwrite files.
4. Start the review tool:
   py .\arc_identity_review_tool\identity_review_app.py --database .\data\arc2.db

No database migration is required. No production database was modified during
this patch's tests.

VALIDATION
----------
- Manual review queue tests: 4 passed, including exact canonical-name lookup
  when the resolver candidate list is empty and when it contains another player.
- Resolver and provider adapter tests: 107 passed, 11 subtests passed.
- Import identity integration: passed.
- Identity review integration: passed.
- The patch does not automatically merge exact-name matches; confirmation is
  still required in the UI.
