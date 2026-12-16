# Rebuild, import and identity review

Operational guide for the ARC database (`data/arc2.db`). Requirements:
Node.js 22.5+ (`node:sqlite`), Python 3.11+ (`py` on Windows), `pip install -r requirements.txt`.

## 1. Full rebuild

```powershell
node scripts/import/rebuild_arc.mjs
```

(VS Code task: **ARC: Rebuild database from sources**.)

What it does:

1. Creates a new database file from `database/schema.sql` (the only schema definition).
2. Copies the **sources** from the active database: `leagues`, `seasons`, `games`
   (schedule columns; team links cleared), `source_livestats_games`,
   `source_game_snapshots` (the captured LiveStats JSON).
3. Loads `data/identity_overrides.json` (human decisions).
4. Imports every played game in chronological order from the stored snapshot
   (fetches from LiveStats only when a game has no snapshot). Teams, players,
   identities, box scores, events and lineups are derived again from scratch.
5. Runs the quality gate (below). Only if it passes is the old file kept as
   `data/arc2.before-rebuild-<time>.db` and replaced by the new one.

Options: `--yes` (no prompt), `--collect` (refresh schedules from the league
sites first), `--strict` (block promotion if any game failed), `--no-promote`
(build and check only),
`--resume data/arc2.candidate-<time>.db` (continue an interrupted rebuild).

### Quality gate

The candidate is **not** promoted if any of these is non-zero/false:

| Check | Meaning |
|---|---|
| `integrity_check`, foreign keys | SQLite file and references are sound |
| `incomplete_team_games` | every imported game has exactly 2 team rows |
| `player_games_vs_decision` | box-score player = active identity decision |
| `events_player_not_in_box_score` | every event player is in that game's box score |
| `player_twice_in_game` | one person at most once per game |
| `lineup_with_duplicate_player` | no lineup contains a player twice |
| eligible = imported + review + failed | no game silently skipped |
| `failed_games` | listed; block only with `--strict` or above 2% of games |

Games waiting for an identity decision do **not** block promotion; they are
listed with their reason codes and imported later (section 3).

## 2. Daily import

```powershell
node scripts/import/collect_estlatbl_seasons.mjs   # discover new games
node scripts/import/import_livestats_games.mjs --all
```

`--all` imports every played game that is not yet promoted, including games
that failed or waited for review before. Other modes: `--match-id <id>`,
`--retry-reviews`, `--reprocess-all` (re-derive every game from its snapshot,
e.g. after a resolver change), `--recapture-source` (fetch a new LiveStats
version). The importer exits 1 if any game failed.

## 3. Identity review (rare)

The resolver decides automatically when it has evidence. It asks a human only
when evidence is missing or contradictory. Typical cases: nicknames versus
full names ("Ej Day" vs "Eric Day"), near-identical spellings ("Ronalds Sulcs"
vs "Rolands Šulcs"), and initials-only names that ARC cannot place. On the
1131 EstLatBL games this means about 5 decisions.

```powershell
py arc_identity_review_tool/identity_review_app.py --database data/arc2.db
node scripts/import/import_livestats_games.mjs --retry-reviews
```

* One decision covers one **player-team-season** (league, season, LiveStats
  team code, source name). It never applies to another team or season.
* "Sama inimene" = `same_as` a candidate (stored as that candidate's own
  team/season/name, not as an ARC ID). "Uus mängija" = `new_player`.
* Decisions are written to `data/identity_overrides.json`. **Commit this file.**
  It is what makes decisions survive a rebuild.
* The tool never edits players, aliases or provider IDs. The importer applies
  decisions through the normal pipeline.

Reason codes (in the tool, the rebuild report, and `candidate_json.reviews`):

| Code | Meaning |
|---|---|
| `name_candidate_unconfirmed` | a plausible ARC candidate exists, but the name is not a unique full-name match (initials, nickname, near spelling) and no jersey/provider evidence decides |
| `duplicate_source_name` | two roster entries share a display name and the feed gives no full names |
| `duplicate_in_game` | two occurrences in one game resolved to the same person |
| `external_id_conflict` | a provider ID is already linked to another ARC player |
| `provider_known_id_conflict`, `provider_local_conflict`, `provider_local_unlinked` | provider evidence contradicts an existing ARC identity |
| `override_target_*` | a saved decision points to a scope that is missing or ambiguous |
| `withheld_cascade` | not a question: a new player in a game that has another review |

## 4. Identity evidence (summary)

Full policy: `docs/identity_spec.md`. In order:

1. Saved human decision for this player-team-season (`identity_overrides`).
2. Provider/source player ID already linked to an ARC player.
3. LiveStats headshot key (`livestats_photo`) already linked, if the names agree.
4. Same team + season + jersey in ARC history.
5. **Unique full name:** the full source name matches exactly one ARC player
   and nobody else is similar. This also covers transfers and jersey changes.
   A stricter per-league variant is available in `config/leagues.json`.
6. Basket.ee (EstLatBL primary) / API-Sports roster with ID or jersey evidence.
7. Otherwise: no plausible candidate → new player; plausible candidate → review.

Clearly different full names ("Kardo Kilk" vs "Karmo Kilk") are different
people and never block creation. Abbreviated aliases ("K. Kilk") are search
aids, not evidence.
