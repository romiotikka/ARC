ARC REPROCESS-ALL PATCH V5

Purpose
Adds --reprocess-all to the existing LiveStats importer.

Behavior
- Selects every registered source_livestats_games row whose game is not marked scheduled or not_played.
- Includes games that already have team_games rows and games whose prior import failed.
- Processes games sequentially through the normal import pipeline.
- Reuses the active/prior captured source snapshot where available; games without a snapshot are fetched from their registered LiveStats URL.
- Runs the normal identity resolver bridge, so saved manual_identity_resolutions are applied during reprocessing.
- Rebuilds the normal candidate projection and promotion/lineup pipeline.
- Does not delete the database or reset identity decisions.

Install
Run from the ARC project root. Back up the database and importer first.

PowerShell:
Copy-Item .\scripts\import\import_livestats_games.mjs .\scripts\import\import_livestats_games.before_v5.mjs
Expand-Archive -LiteralPath ".\ARC_reprocess_all_v5_patch.zip" -DestinationPath "." -Force

Run
node scripts/import/import_livestats_games.mjs --reprocess-all

Notes
- This covers games already registered in source_livestats_games. It does not discover/register new games.
- Do not run alongside another ARC import process.
- Review the final succeeded/failed counts and any identity review items. Failed games remain available for later retry.
