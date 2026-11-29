# Adding a competition

ARC's identity layer and importer are competition-agnostic for FIBA LiveStats
sources. A new competition needs registry data, a schedule collector, and
(optionally) provider roster mappings. No identity code changes.

## 1. Register it — `config/leagues.json`

```json
{
  "league_id": 2,
  "league_key": "lkl",
  "name": "Lithuanian Basketball League",
  "country": "Lithuania",
  "region": "Northern Europe",
  "game_source": "fiba_livestats",
  "collector": "scripts/import/collect_lkl_seasons.mjs",
  "identity_providers": ["api_sports"],
  "seasons": [20242025, 20252026]
}
```

* `league_id` is ARC's own integer (never reuse or change it). `league_key` is
  the source key and the prefix of ARC game IDs: `<league_key>_<provider_game_id>`.
* Season IDs are `YYYYYYYY` (start year + end year), shared by all leagues.

## 2. Collector — `scripts/leagues/<key>/` + `scripts/import/collect_<key>_seasons.mjs`

The collector is the only competition-specific code. It must write:

* `seasons` rows it needs;
* `games` (`game_id`, `league_id`, `season_id`, `game_date`, `status`:
  `scheduled` / `not_played` / `scheduled_or_import_pending`);
* `source_livestats_games` (`game_id`, `league_id`, `season_id`,
  `provider_game_id`, `match_id`, `json_url`).

It must read `ARC_DATABASE_PATH` (default `data/arc2.db`) so the rebuild can run
it against a candidate (`rebuild_arc.mjs --collect`). Use
`scripts/leagues/estlatbl/` as the template. If a league's LiveStats feed differs
slightly (different fields, missing photos, team IDs instead of codes), adapt
the normalisation in `import_livestats_games.mjs` behind a check on the
payload, not on the league. The importer already uses `teamId ?? code`.

## 3. Provider rosters (optional, recommended)

* API-Sports: add the league, season and team mappings to
  `scripts/identity/providers/api_sports_mappings.json` (`teams` is scoped
  by ARC league ID and keyed by the LiveStats team code).
* A local federation site: implement `IdentityProvider` in
  `scripts/identity/providers/`, add its mappings file, and set
  `provider_order_by_arc_league` for the new league.

Without provider coverage the resolver still works. It uses ARC history and the
cross-season rule, and it sends more players to review.

## 4. Register the clubs — `config/teams.json`

LiveStats team names change with sponsors, and codes are reused (EstLatBL:
`KEI` belonged to two different Keila clubs). Add one entry per club:

```json
{"key": "keila-kk", "name": "Keila KK", "code": "KEI",
 "names": [{"name": "Keila KK", "seasons": [20242025, 20252026]}]}
```

`names` holds every LiveStats spelling (case, accents and spacing are
ignored). Limit a name to seasons when another club used it in other years.
`code` is ARC's stable scope code (unique per league). Unregistered teams
still import (season code, then exact name) and print a warning.

## 5. Things that are already competition-scoped

* LiveStats team codes are stored as `"<league_id>:<season_id>:<code>"` in
  `team_external_ids` (crosswalk only, never the identity). Registered clubs
  are stored as `provider='arc_team_registry'`, `"<league_id>:<key>"`.
* Identity overrides include `league_id`.
* The cross-season identity rule only uses history from the same league for
  the "same team" signal. Jersey and provider evidence work across leagues.
