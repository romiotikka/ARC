# ARC Identity System Specification (Identity v2)

Version: 1.2 (2026-11-29: resolution policy §16, scoped overrides §14)
Status: Approved Architecture
Author: ARC Project

---

# 1. Purpose

The purpose of the Identity System is to ensure that every real basketball player is represented by exactly one permanent ARC `player_id`.

Identity resolution must be independent of:

- LiveStats naming format
- league
- season
- team
- provider

The resolver is responsible for identifying players consistently across all supported competitions.

---

# 2. Core Principles

## One player = One ARC player_id

An ARC player_id represents one real human player.

It must never represent:

- multiple people
- temporary LiveStats names
- provider-specific identities

Once created, an ARC player_id is permanent.

---

## Resolver owns identity

The Identity Resolver is the only component allowed to:

- create players
- merge aliases
- assign provider IDs
- update player identity

No parser may create or modify player identities directly.

---

## Parser responsibilities

The parser only imports basketball data.

The parser provides:

- LiveStats display name and full name fields, when available
- ARC team_id, season_id, and league_id
- jersey number
- provider player ID, when the feed supplies one
- LiveStats `pno` as a roster/event occurrence key

The parser then requests:

`player_id = resolver.resolve(context)`

The parser never decides persistent player identity. LiveStats `pno` is not a
persistent player ID and must not be written as a global `player_external_ids`
identity. In the FIBA LiveStats payload, the `pno` used by play-by-play events
corresponds to the key of the player in that team's `pl` roster object. The
importer must index and persist that roster-entry key as the occurrence-level
`pno`; it must not expect a separate `player.pno` property. It is scoped to the
source roster/game and links play-by-play events to the corresponding roster
occurrence.

---

# 3. Identity Flow

LiveStats

↓

IdentityContext

↓

ARC Database

↓

API-Sports Provider

↓

Local Provider (Basket.ee etc.)

↓

Manual Review

↓

player_id

---

# 4. Resolver Algorithm

## Step 1 — Find candidates by name

Names are used primarily as a search key. The resolver uses the incoming name,
initials, full-name fields, and known aliases to find plausible candidates in
ARC and in the configured provider roster.

A name match alone is never sufficient to automatically assign an ARC
`player_id`, even when the full name is an exact match. Names discover the
candidate set; they do not prove identity.

## Step 2 — Check provider player IDs

For each provider roster candidate, check its provider-native player ID against
`player_external_ids` using the provider namespace. A confirmed mapping to an
ARC `player_id` is strong identity evidence.

IDs from different providers must never be compared directly. For example, an
API-Sports player ID and a LiveStats `pno` are different identifiers with
different scopes and meanings.

## Step 3 — Check jersey number

Compare the LiveStats jersey number with the candidate's jersey number in the
same team/season roster context.

- A matching jersey number is a primary discriminator after the name search
  has found plausible candidates.
- If multiple provider candidates share the same full name, a unique matching
  jersey selects the candidate whose roster number agrees with LiveStats.
- A supplied but conflicting jersey number blocks automatic matching when no
  equally strong name candidate has the matching jersey, and sends the case to
  Manual Review.
- If a provider player ID is already mapped to an ARC identity but its jersey
  conflicts with LiveStats, the resolver must send the contradiction to Manual
  Review; it must not silently switch to another candidate.
- If the provider candidate has no jersey number, automatic matching requires
  a previously confirmed provider player ID or matching same-team/season ARC
  game history.
- Jersey numbers are not assumed to be permanent across seasons or teams.

Provider-native team and season IDs are used to fetch the correct roster. They
must not be compared numerically or textually with ARC internal team/season IDs.

## Step 4 — Resolve or review

Automatic matching is permitted when the candidate name is plausible and there
is independent identity evidence:

1. a confirmed provider player ID, with no contradictory name/jersey evidence;
2. a unique matching jersey in the provider roster, among candidates found by
   the name search;
3. a matching jersey in the same team/season ARC game history.

If evidence conflicts, more than one candidate remains, or only name evidence
is available, send the occurrence to Manual Review. Do not create a duplicate
player merely because the resolver cannot safely identify an existing one.

## Step 5 — Create genuinely new players

Create a new unverified ARC player only when the name search finds no plausible
existing ARC identity and no configured provider candidate requires review.
If a plausible existing identity is found but cannot be confirmed by an ID or
jersey signal, require Manual Review instead of creating a duplicate.

---

# 5. Identifier Roles

| Identifier | Scope | Purpose |
|---|---|---|
| ARC `player_id` | ARC-wide | Permanent internal player identity |
| API-Sports player ID | API-Sports | Persistent provider identity, stored in `player_external_ids` |
| Other provider player ID | Provider-specific | Persistent provider identity, stored with its provider namespace |
| LiveStats provider player ID, when supplied | LiveStats provider | Source ID stored with the LiveStats provider namespace |
| LiveStats `pno` | Source roster/game | Links play-by-play events to the roster occurrence; not a global identity |
| Jersey number | Team/roster context | Corroborates identity within the relevant team and season |
| Player name | Search key | Finds plausible candidates; not identity proof by itself |

# 6. Player Updates

Resolver may improve existing player information after identity has been confirmed.

Examples:

K. Kitsing

↓

Kristjan Kitsing

NULL height

↓

204 cm

NULL birth date

↓

1990-12-15

Resolver must never overwrite confirmed data with lower-quality information.

---

# 7. Provider Chain

Provider order is competition-specific. For EstLatBL, Basket.ee is the primary
roster source and API-Sports is the fallback. Other competitions retain their
configured provider order; API-Sports may remain primary where appropriate.

Purpose:

- identity verification
- season rosters
- player metadata
- external player IDs

League-specific providers:

League-specific providers

Example:

Basket.ee

Purpose:

- improve domestic player matching
- improve Estonian league coverage
- provide additional metadata
- validate local rosters

---

# 7A. API-Sports Runtime Mappings and Coverage

Persistent API-Sports mappings and observed coverage are stored in
`scripts/identity/providers/api_sports_mappings.json`. The `leagues` section maps
ARC league IDs to API-Sports league IDs. The `seasons` section maps ARC season
IDs to API-Sports season codes. The `teams` section is scoped by ARC league ID
and maps the LiveStats team code to the API-Sports team ID. LiveStats codes are
used because ARC team IDs are created during game import and are not stable
configuration keys.

The LiveStats parser includes the game league and season, the created ARC team
ID, and the source team code in each resolver occurrence. Before resolving
players, `resolve_livestats_players.py` loads the mapping file and persists the
matching API-Sports external IDs in the existing league, season, and team
mapping tables. The resolver requests a roster only when all three mappings are
available. `ARC_API_SPORTS_MAPPINGS` can override the file for a deployment or
an isolated test; setting it to an empty string disables the file mapping.

Mappings do not imply data coverage. The separate `coverage` section records
observed endpoint results and API-reported coverage. As checked on 2026-11-10
for Latvia-Estonian League 204:

- API season 2022: team lookup returned 16 teams and VEF roster returned 18
	players, including Roberts Berzins (7177), although API metadata reported
	player coverage as false.
- API season 2023: team lookup returned 16 teams and VEF roster returned 17
	players, including Roberts Berzins (7177).
- API season 2024: team lookup returned 15 teams and VEF roster returned 17
	players; Roberts Berzins was not returned.
- API season 2025: league metadata recognizes the season, but both team and
	direct VEF roster requests were rejected by the current free plan.

The current cache stores roster outcomes by provider, external league, season,
and team under the operating-system user cache directory (overridable with
`ARC_IDENTITY_ROSTER_CACHE_DIR`). Successful rosters expire after seven days,
empty rosters and unsupported-coverage responses after one day, and other
provider errors after five minutes. These distinct outcomes are logged and are
not treated as equivalent to missing mappings. Missing league, season, or team
mappings are logged before that provider is skipped. Basket.ee remains a
separate provider; because its team IDs are season-specific, its roster IDs are
loaded from the season-scoped config described below rather than written to the
seasonless team mapping table. EuroBasket is not implemented.

To add a season, verify it through the API-Sports league endpoint, then test
team retrieval and representative team-season roster requests. Add its ARC to
API season code mapping and record actual coverage separately. To add a team,
match its LiveStats code and ARC team to the name returned by the mapped league
team endpoint; do not infer IDs from names alone. Update the scoped `teams`
mapping only after that crosswalk is verified.

For match 2155133, LiveStats supplies `Roberts Berzins` as the full name for
`R. Berzins`. The API-Sports VEF Riga 2022 roster returns Roberts Berzins
(7177). The cache and mapping path expose this candidate to the normal resolver
scoring and review flow. The provider evidence does not authorize a match based
only on a surname or initial, and existing conflicting ARC evidence can still
require review.

# 7B. Basket.ee First for EstLatBL

Basket.ee roster mappings and provider order are stored in
`scripts/identity/providers/basket_mappings.json`. ARC season IDs map to Basket
`setSid` values; each season maps LiveStats team codes to the team IDs verified
on that season's participating-teams page. Some team-season mappings are
intentionally absent where the team name or identity could not be verified.

For ARC league 1, the resolver checks Basket.ee first. It reads complete names,
jersey numbers, and positions from roster pages, and complete profile fields
from player pages. The roster-page jersey and position take precedence over
missing profile fields. A season/team-scoped roster mapping is passed in memory
to the resolver because Basket team IDs change by season and the existing ARC
external-team-ID table has no season key. This does not write mappings or
identities during configuration loading.

Within the selected team-season roster, names are compared in either display
order and used to discover plausible candidates. A full-name match alone never
confirms identity. A matching jersey number is the primary roster discriminator;
a previously mapped provider-native player ID can independently confirm the
candidate when name evidence is consistent and no jersey contradiction exists.
If multiple Basket candidates remain plausible without a unique ID/jersey
confirmation, the resolver stops and sends the case to REVIEW rather than asking
API-Sports to choose between them. If Basket returns one unconfirmed candidate,
API-Sports may be checked as a fallback for independent ID or jersey evidence.
A strong Basket candidate is not replaced by weaker API-Sports name evidence.
Conflicting provider candidates remain REVIEW.

LiveStats `pno` is also checked when linking play-by-play events to the roster.
It is a game/team-scoped roster-occurrence identifier, not a persistent player
identity. When present, event `pno`, provider player ID, jersey number, and
resolved roster name must point to the same roster occurrence; contradictory
signals leave the event unresolved for review rather than allowing name-only
fallback. A supplied `pno` is never written as a global external player ID.

To add a Basket season, verify its `setSid` and team IDs from that season's
participating-teams page, then add only confirmed LiveStats-code/team-ID pairs
to `basket_mappings.json`. The adapter caches the roster by provider, league,
season, and team. Unmapped teams are logged and can fall through to API-Sports;
Basket.ee remains separate from API-Sports.

---

# 8. Provider Trust

Provider trust is field-specific.

Example:

Height

Prefer local provider if available.

Birth date

Prefer API-Sports.

Roster

Prefer provider responsible for that competition.

Canonical name

Prefer the highest-quality available source.

---

# 9. Player Model

Each player represents one real person.

Preferred fields:

player_id

first_name

last_name

canonical_name

birth_date

height_cm

nationality

position

created_at

updated_at

Missing values should remain NULL.

Resolver should improve them over time.

---

# 10. Player Aliases

Aliases exist only for identity resolution.

Examples:

Kristjan Kitsing

K. Kitsing

Kristjan Andre Kitsing

Kitsing, Kristjan

Šmits

Smits

Aliases improve matching.

They are not the primary display name.

---

# 11. External Provider IDs

Every confirmed provider identity should be stored.

Example:

player_id

provider

external_player_id

Once linked, future lookups should reuse the external ID instead of repeating name searches.

---

# 12. Team Changes

The resolver must never assume that a player remains with one team during a season.

If the same confirmed player appears on another team's roster:

Do NOT create a new player.

Instead:

Confirm identity.

Associate the existing player with the new team through future game imports.

---

# 13. Position Normalization

Internal ARC positions:

G

F

C

Conversions:

PG → G

SG → G

SF → F

PF → F

C → C

Numeric positions:

1 → G

2 → G

3 → F

4 → F

5 → C

If multiple groups are observed:

G + F

↓

G-F

F + C

↓

F-C

Resolver may expand player position over time.

---

# 14. Manual Review

Manual Review is used only when evidence is missing or contradictory
(common names without independent evidence, conflicting provider data,
transfers no signal confirms). It is expected to be rare.

A human decision is an **identity override** scoped to one player-team-season:
`(provider, league_id, season_id, team_code, source_name_key[, jersey])`.

- `same_as`: the scope is the same person as the ARC player who holds a target
  scope (described the same way, never by ARC player_id);
- `new_player`: the scope is its own person.

Overrides are stored in `data/identity_overrides.json` (canonical, in git) and
loaded into `identity_overrides`. They survive a full rebuild. An override
never applies to another team or season, and it never bypasses the
one-person-per-game rule. Tools must not edit players, aliases or provider IDs
directly. The importer applies overrides through the resolver bridge.

Manual Review is preferred over incorrect automatic identity assignment.

---

# 15. Future Expansion

The resolver should support additional providers without architecture changes.

Future providers may include:

- Eurobasket
- FIBA
- NCAA
- federation databases

Every provider should produce the same normalized identity objects.

Resolver logic should remain provider-independent.

---

# Guiding Principle

Creating an unnecessary new player is preferable to incorrectly merging two different people.

Incorrect merges permanently damage identity integrity.

False positives are therefore considered more serious than false negatives.

# 16. Resolution policy (decision 2026-11-29)

Evidence, strongest first:

1. Identity override for the occurrence scope (§14).
2. A source/provider player ID already linked to an ARC player (name must
   agree, no same-team/season jersey contradiction).
3. A LiveStats headshot key (`player_external_ids.provider = 'livestats_photo'`,
   the 32-hex asset hash in `photoT`/`photoS`) already linked, when the names
   agree. A photo is positive evidence only: a different or missing photo
   proves nothing. A photo linked to a differently named player is ignored,
   never merged or reviewed.
4. Same ARC team + season + jersey in promoted history.
5. **Unique full-name rule:** the occurrence has a full first + last source
   name (not initials). Exactly one ARC candidate's full name matches it
   strongly (>= 0.90, so a recorded middle name still matches), and no other
   candidate has a plausible full-name score. This links players across
   teams, seasons and jersey changes. Measured on all 1131 EstLatBL games:
   5 manual decisions instead of 84, and no suspicious merge was found. A
   league can opt into the stricter variant
   (`identity_require_cross_season_signal: true` in `config/leagues.json`),
   which additionally requires the same ARC team (any season) or the same
   jersey in an earlier appearance.
6. Provider roster evidence (Basket.ee first for EstLatBL, then API-Sports): a
   unique jersey match or a mapped provider ID. Provider uncertainty (no
   confirming jersey, an ambiguous roster, a stale API-Sports jersey,
   providers disagreeing with each other) never blocks: it does not override
   confirmed local evidence, and with no plausible ARC candidate the
   occurrence becomes a new player with no provider ID linked. A provider
   that contradicts an existing ARC identity (an ID already linked elsewhere,
   a known ID with a conflicting jersey, provider vs. local evidence) sends
   the occurrence to review.

Name rules:

- Clearly different full given names with the same surname (score 0.50, e.g.
  "Kardo Kilk" / "Karmo Kilk") are different people. They neither match nor
  block creating the new person. The exception is when the candidate already
  wore this jersey for this team and season, which suggests a spelling
  variant and goes to review.
- An abbreviated alias ("K. Kilk") scores at most like an initial match
  (0.80). It is a search aid, not evidence.
- Aliases are learned only after a candidate was confirmed by evidence.

Game invariant: one ARC player at most once per game (both rosters). If two
occurrences resolve to the same player, both go to review (`duplicate_in_game`).
This is enforced in the bridge and by a unique index on
`player_games(game_id, player_id)`.

Every review carries a machine-readable `reason_code`. Tools must use it and
never parse messages.

## Generational suffixes

`Jr.`, `Sr.`, `II`, `III`, `IV`, and `V` are identity context, not surname
tokens. Candidate discovery excludes them from surname lookup. Explicitly
conflicting suffixes are not a match; a suffix present on only one side caps
name confidence below the automatic-match threshold and requires independent
identity evidence. The canonical display name retains the suffix, while the
structured `last_name` field excludes it.
