# ARC Database

SQLite, file `data/arc2.db`. Schema: `database/schema.sql`. This is the **only**
schema definition (schema version 2, table `arc_schema_version`). There are no
in-place migrations: a database older than version 2 is refused by the
importer. Rebuild it from its sources with `node scripts/import/rebuild_arc.mjs`
(see `docs/REBUILD_AND_REVIEW.md`).

## Layers

| Layer | Tables | Written by |
|---|---|---|
| Sources (kept by rebuild) | `leagues`, `seasons`, `games` (schedule), `source_livestats_games`, `source_game_snapshots` | collectors, importer capture |
| Source interpretation (immutable) | `source_snapshot_normalizations`, `source_team_occurrences`, `source_player_occurrences`, `source_event_occurrences` | importer |
| Identity | `players`, `player_aliases`, `player_external_ids`, `teams`, `team_aliases`, `team_external_ids`, `season_external_ids`, `league_external_ids` | resolver (via bridge + promotion), team upsert |
| Human decisions | `identity_overrides` (loaded from `data/identity_overrides.json`) | review tool |
| Decisions (immutable) | `identity_decision_sets`, `identity_decisions`, `active_identity_decision_sets` | importer / promotion |
| Analytics | `team_games`, `player_games`, `events`, `event_relationships`, `lineups`, `lineup_segments` | promotion only |
| Derived analytics (rebuilt by `scripts/analytics/run_all.py`, see `docs/ANALYTICS.md`) | `possessions`, `possession_segments`, `shot_tags`, `player_game_stats`, `team_game_stats`, `player_rapm`, `stat_stabilization`, views `v_*` | analytics scripts only |
| Runs & audit | `source_import_runs`, `source_import_analytical_candidates`, `reconstruction_runs`, `reconstruction_run_segments`, `active_reconstructions`, `failed_imports` | importer / promotion |

Nothing reaches the analytics tables except through promotion
(`lineup_reconstructor.py --promote-import-run-id`). Promotion is one
transaction that checks the identity state hash, applies the staged identity
changes, writes box scores, events and lineups, and verifies foreign keys.
After promotion the staged projection in `candidate_json` is compacted to a
small audit header.

## Conventions

* `game_id` = `<league_key>_<provider_game_id>`; `league_id` / `season_id` /
  `team_id` / `player_id` are ARC integers, never provider IDs.
* Teams: `config/teams.json` clubs are stored in `team_external_ids` as
  `provider='arc_team_registry'`, `'<league_id>:<club key>'`. LiveStats codes are
  a crosswalk hint only, as `provider='fiba_livestats'`,
  `'<league_id>:<season_id>:<code>'`. `player_games.provider_team_id` is the
  club's stable scope code (the registry code, else the LiveStats code).
* `events.period` is the LiveStats period number. `events.period_type` is
  `REGULAR` or `OVERTIME`. LiveStats restarts the counter at 1 in overtime, so
  use both columns (OT1 = period 1 + OVERTIME).
* `player_games.player_id` is NULL only for an explicitly unresolved or
  playerless occurrence. A person appears at most once per game
  (unique index).
