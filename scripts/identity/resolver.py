from __future__ import annotations

import logging
import sqlite3
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone

from .exceptions import ManualReviewRequired, ProviderCoverageError, ProviderError
from .models import IdentityContext, PlayerCandidate, ResolverResult, ResolverStatus
from .providers.base import IdentityProvider
from .providers.roster_cache import RosterCache
from .utils import normalize_alias

_LOGGER = logging.getLogger(__name__)

# ── Resolution thresholds ─────────────────────────────────────────────────────
#
# Scores are 0.0–1.0; see _score_name() for the complete scale.
#
# _STRONG_MATCH  Auto-match AND learn the incoming name as an alias.
# _MATCH         Auto-match; no alias learning unless external ID confirms identity.
# _MIN_SEP       Minimum gap between the top-2 candidates to suppress ambiguity.
# _REVIEW_FLOOR  Candidates in [_REVIEW_FLOOR, _MATCH) require manual review.

_STRONG_MATCH = 0.90
_MATCH        = 0.75
_MIN_SEP      = 0.15
_REVIEW_FLOOR = 0.50

# Provider namespace for LiveStats headshot asset keys (player_external_ids).
_PHOTO_PROVIDER = "livestats_photo"

# Provider review outcomes that only mean "could not confirm"; confirmed local
# evidence may still resolve the occurrence. Contradictions are never soft.
_SOFT_PROVIDER_REASONS = frozenset({
    "provider_unconfirmed",
    "provider_ambiguous",
    "provider_jersey_conflict",
    "provider_conflict",
})

# Generational suffixes are identity context, never surname tokens.
_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})


_PROVIDER_LABELS = {"basket": "Basket.ee", "api_sports": "API-Sports", "bnxt": "BNXT"}


class IdentityResolver:
    """Coordinator for the ARC Identity v2 resolution flow.

    All identity decisions, database writes, alias management, and external-ID
    persistence live here.  Providers are pure data adapters; they never make
    identity decisions.

    Usage::

        import sqlite3
        from scripts.identity.resolver import IdentityResolver

        db = sqlite3.connect("arc.db")
        resolver = IdentityResolver(db)
        result = resolver.resolve(context)

    The constructor sets ``db.row_factory = sqlite3.Row``.
    """

    def __init__(
        self,
        db: sqlite3.Connection,
        providers: Sequence[IdentityProvider] = (),
        roster_cache: RosterCache | None = None,
        provider_priority_by_league: Mapping[int, Sequence[str]] | None = None,
        signal_required_leagues: Sequence[int] = (),
    ) -> None:
        """*signal_required_leagues*: leagues whose cross-team/season full-name
        matches additionally need a corroborating signal (stricter policy,
        config/leagues.json "identity_require_cross_season_signal": true)."""
        db.row_factory = sqlite3.Row
        db.create_function("normalize_alias", 1, _normalize_alias_sql, deterministic=True)
        self._db = db
        self._providers = tuple(providers)
        self._roster_cache = roster_cache
        self._provider_priority_by_league = {
            int(league_id): tuple(provider_names)
            for league_id, provider_names in (provider_priority_by_league or {}).items()
        }
        self._provider_roster_mapping_overrides: dict[
            tuple[str, int, int, int], tuple[str, str, str]
        ] = {}
        self._logged_missing_mappings: set[tuple[str, int, int, int, tuple[str, ...]]] = set()
        self._signal_required_leagues = frozenset(int(league) for league in signal_required_leagues)

    @property
    def providers(self) -> tuple[IdentityProvider, ...]:
        """Configured providers in the resolver's lookup order."""
        return self._providers

    def configure_provider_roster_mapping(
        self,
        provider: str,
        league_id: int,
        season_id: int,
        team_id: int,
        external_league_id: str,
        external_season_id: str,
        external_team_id: str,
    ) -> None:
        """Register a context-scoped roster mapping that cannot fit the global ID tables."""
        self._provider_roster_mapping_overrides[
            (provider, league_id, season_id, team_id)
        ] = (external_league_id, external_season_id, external_team_id)

    # ── Public interface ──────────────────────────────────────────────────────

    def resolve(self, context: IdentityContext) -> ResolverResult:
        """Resolve an occurrence; never to a player who is busy with another team.

        Two people can share a name ("Anthony Smith"); one person cannot play
        for two teams in the same period. A match to an ARC player who has
        games for another team both before and after this game in the same
        season is a different person: review instead of merging. A normal
        transfer (old team only before, new team only after) is unaffected.
        """
        result = self._resolve_unchecked(context)
        if result.status == ResolverStatus.MATCH and result.player_id is not None:
            clash = self._concurrent_other_team(result.player_id, context)
            if clash:
                raise ManualReviewRequired(
                    f"{context.raw_name!r} matched ARC player {result.player_id}, who plays for "
                    f"another team in the same period ({clash}); one person cannot play for two "
                    "teams at once.",
                    reason_code="concurrent_team_conflict",
                )
        return result

    def _concurrent_other_team(self, player_id: int | str, context: IdentityContext) -> str | None:
        if not context.game_id:
            return None
        try:
            return self._query_concurrent_other_team(player_id, context)
        except sqlite3.OperationalError:  # minimal databases without game tables
            return None

    def _query_concurrent_other_team(self, player_id: int | str, context: IdentityContext) -> str | None:
        row = self._db.execute(
            "SELECT game_date FROM games WHERE game_id = ?", (context.game_id,)
        ).fetchone()
        if row is None or not row["game_date"]:
            return None
        clash = self._db.execute(
            """
            SELECT COALESCE(t.canonical_name, pg.team_name) AS team
            FROM player_games pg
            JOIN games g ON g.game_id = pg.game_id
            LEFT JOIN teams t ON t.team_id = pg.team_id
            WHERE pg.player_id = :player AND g.season_id = :season
              AND pg.team_id IS NOT NULL AND pg.team_id != :team AND pg.game_id != :game
              AND COALESCE(pg.minutes, '') NOT IN ('', '0:00', '00:00')  -- listed, did not play
            GROUP BY pg.team_id
            HAVING MIN(g.game_date) < :date AND MAX(g.game_date) > :date
            LIMIT 1
            """,
            {"player": player_id, "season": context.season_id, "team": context.team_id,
             "game": context.game_id, "date": row["game_date"]},
        ).fetchone()
        return str(clash["team"]) if clash else None

    def _resolve_unchecked(self, context: IdentityContext) -> ResolverResult:
        """Resolve one parser-supplied player occurrence to a persistent ARC player_id.

        Evidence order (identity_spec.md §4; names only discover candidates):

        1. A confirmed source external ID (LiveStats playerId when supplied).
        2. A LiveStats headshot key already linked to an ARC player, when the
           names agree. A photo never causes a review: different people never
           share a key in practice, but placeholders must not block imports.
        3. Local ARC candidates confirmed by same team/season jersey history.
        4. Local cross-season rule: the full source name matches exactly one
           ARC player and one corroborating signal exists (same ARC team in
           another season, or the same jersey in an earlier appearance).
        5. Provider rosters (Basket.ee, API-Sports) with ID/jersey evidence.
        6. Otherwise review when plausible candidates exist, or create.
        """
        if context.external_player_id:
            existing_id = self._find_by_external_id(
                context.provider, context.external_player_id
            )
            if existing_id:
                score = self._score_existing_player(existing_id, context.raw_name, context)
                if score < _MATCH or self._has_local_jersey_conflict(existing_id, context):
                    raise ManualReviewRequired(
                        f"Source external ID {context.provider!r}/"
                        f"{context.external_player_id!r} maps to {existing_id!r}, "
                        f"but its name or same-team/season jersey evidence conflicts "
                        f"with {context.raw_name!r}.",
                        reason_code="external_id_conflict",
                    )
                self._maybe_add_alias(existing_id, context.raw_name, context.provider)
                self._store_context_external_id(existing_id, context)
                return ResolverResult(
                    status=ResolverStatus.MATCH,
                    player_id=existing_id,
                    confidence=1.0,
                    provider=context.provider,
                )

        photo_match = self._photo_confirmed_identity(context)
        if photo_match is not None:
            self._maybe_add_alias(photo_match, context.raw_name, context.provider)
            self._store_context_external_id(photo_match, context)
            return ResolverResult(
                status=ResolverStatus.MATCH,
                player_id=photo_match,
                confidence=0.97,
                provider=_PHOTO_PROVIDER,
            )

        candidates = [
            candidate
            for candidate in self._search_candidates(context.raw_name, context)
            if not self._is_different_person_by_full_name(candidate, context)
        ]
        local_result: ResolverResult | None = None
        local_review_error: ManualReviewRequired | None = None

        if context.ambiguous_source_name_group and not context.external_player_id:
            # Two roster entries share the display name and the feed does not
            # separate them by full name or ID: only provider evidence can.
            local_review_error = ManualReviewRequired(
                f"Duplicate LiveStats name {context.raw_name!r} requires independent roster or player-ID evidence.",
                details={"candidate_players": _local_candidate_details(candidates)},
                reason_code="duplicate_source_name",
            )
        elif candidates:
            local_result = self._evaluate_candidates(candidates, context)
            if local_result is not None and not self._has_local_jersey_match(
                local_result.player_id, context
            ):
                local_result = None
            if local_result is None:
                local_result = self._unique_full_name_match(candidates, context)
            if local_result is None and candidates[0]["_score"] >= _REVIEW_FLOOR:
                local_review_error = ManualReviewRequired(
                    f"Name search found ARC candidate(s) for {context.raw_name!r} "
                    f"(best score {candidates[0]['_score']:.2f}), but no team/season jersey, "
                    "cross-season or provider evidence confirms one. Manual review required.",
                    details={"candidate_players": _local_candidate_details(candidates)},
                    reason_code="name_candidate_unconfirmed",
                )

        provider_review_error: ManualReviewRequired | None = None
        if self._providers:
            try:
                result = self._resolve_via_provider(context)
            except ManualReviewRequired as exc:
                provider_review_error = exc
            else:
                if result is not None:
                    if local_result is not None and result.player_id != local_result.player_id:
                        raise ManualReviewRequired(
                            f"Provider evidence identifies {context.raw_name!r} as ARC player "
                            f"{result.player_id!r}, but local ARC evidence identifies "
                            f"{local_result.player_id!r}.",
                            details={"candidate_players": _local_candidate_details(candidates)},
                            reason_code="provider_local_conflict",
                        )
                    self._store_context_external_id(result.player_id, context)
                    return result

        if provider_review_error is not None:
            code = provider_review_error.reason_code
            mapped = provider_review_error.details.get("mapped_arc_player_id")
            stale_provider_jersey = (
                code == "provider_known_id_conflict"
                and local_result is not None
                and mapped is not None
                and str(mapped) == str(local_result.player_id)
                and not provider_review_error.details.get("other_jersey_match")
            )
            # A known provider ID that already maps to the ARC player local
            # evidence found is the same person; only the provider's jersey is
            # stale (e.g. API-Sports kept last season's number).
            if not stale_provider_jersey and code not in _SOFT_PROVIDER_REASONS:
                # A contradiction that involves an existing ARC identity.
                raise provider_review_error
            if local_result is None and local_review_error is None and candidates:
                raise provider_review_error
            # Otherwise the provider merely could not pin down *its own* roster
            # entry (missing/stale jersey, ambiguous roster, providers that
            # disagree with each other). That says nothing against confirmed
            # local evidence, and when ARC has no plausible candidate at all
            # the occurrence is a new person either way: create it without
            # linking any provider ID. Local review errors still apply below.

        if local_result is not None:
            self._maybe_add_alias(local_result.player_id, context.raw_name, context.provider)
            self._store_context_external_id(local_result.player_id, context)
            return local_result
        if local_review_error is not None:
            raise local_review_error
        if candidates:
            raise ManualReviewRequired(
                f"Name search found an existing ARC identity for {context.raw_name!r}, "
                "but no independent player-ID or jersey evidence confirms it.",
                details={"candidate_players": _local_candidate_details(candidates)},
                reason_code="name_candidate_unconfirmed",
            )

        # No plausible identity was found in ARC or any configured provider.
        player_id = self._create_player(context)
        self._store_context_external_id(player_id, context)
        return ResolverResult(
            status=ResolverStatus.CREATED,
            player_id=player_id,
            confidence=0.0,
        )

    def create_player_for_context(self, context: IdentityContext) -> int:
        """Create a new ARC player for a human-confirmed 'new player' decision."""
        player_id = self._create_player(context)
        self._store_context_external_id(player_id, context)
        return player_id

    # ── Extra evidence paths ──────────────────────────────────────────────────

    def _photo_confirmed_identity(self, context: IdentityContext) -> int | str | None:
        if not context.photo_key:
            return None
        mapped = self._find_by_external_id(_PHOTO_PROVIDER, context.photo_key)
        if mapped is None:
            return None
        if self._score_existing_player(mapped, context.raw_name, context) < _MATCH:
            _LOGGER.info(
                "Ignoring photo key %s for %r: linked ARC player %s has a different name",
                context.photo_key, context.raw_name, mapped,
            )
            return None
        if self._has_local_jersey_conflict(mapped, context):
            return None
        return mapped

    def _is_different_person_by_full_name(
        self, candidate: dict, context: IdentityContext
    ) -> bool:
        """Full first names that explicitly conflict are not a plausible match.

        "Kardo Kilk" vs ARC "Karmo Kilk" scores 0.50 (same surname, different
        full given name). Such a candidate must neither be merged nor block
        creating the new person. Exception: the candidate already wore this
        jersey for this team and season, which points to a spelling variant.
        """
        full_names = _full_source_names(context)
        if not full_names:
            return False
        if max(_score_name(name, candidate) for name in full_names) > _REVIEW_FLOOR:
            return False
        return not self._has_local_jersey_match(candidate["player_id"], context)

    def _unique_full_name_match(
        self, candidates: list[dict], context: IdentityContext
    ) -> ResolverResult | None:
        """Unique full-name match across teams and seasons (decision 2026-11-29).

        Requires a full first+last source name (never initials), exactly one
        ARC candidate whose full name matches it strongly (>= 0.90, so a
        recorded middle name still matches), and no other candidate with a
        plausible full-name score. Measured on all 1131 EstLatBL games: 5
        manual decisions instead of 84, no suspicious merge found. Leagues
        listed in *signal_required_leagues* additionally need one signal: the
        same ARC team (any season) or the same jersey in an earlier
        appearance. The one-person-per-game guard applies in the bridge.
        """
        full_names = _full_source_names(context)
        if not full_names:
            return None
        exact: list[dict] = []
        plausible_other = False
        for candidate in candidates:
            scores = [_score_name(name, candidate) for name in full_names]
            # >= 0.90 also accepts a recorded middle name
            # ("Arturs Vucins" vs ARC "Arturs Henrijs Vucins").
            if min(scores) >= _STRONG_MATCH:
                exact.append(candidate)
            elif max(scores) >= _MATCH:
                plausible_other = True
        if len(exact) != 1 or plausible_other:
            return None
        player_id = exact[0]["player_id"]
        # A different jersey in this team/season is not a contradiction here:
        # with a unique full name on the same team it is a jersey change
        # (seen in real EstLatBL data). The one-person-per-game guard still
        # applies in the bridge.
        if (
            context.league_id in self._signal_required_leagues
            and not self._has_cross_season_signal(player_id, context)
        ):
            return None
        return ResolverResult(
            status=ResolverStatus.MATCH,
            player_id=player_id,
            confidence=0.92,
        )

    def _has_cross_season_signal(self, player_id: int | str, context: IdentityContext) -> bool:
        try:
            row = self._db.execute(
                """
                SELECT
                    MAX(CASE WHEN pg.team_id = :team_id AND g.league_id = :league_id
                              THEN 1 ELSE 0 END) AS same_team,
                    MAX(CASE WHEN :jersey IS NOT NULL
                              AND TRIM(CAST(pg.shirt_number AS TEXT)) = TRIM(:jersey)
                              THEN 1 ELSE 0 END) AS same_jersey
                FROM player_games pg
                JOIN games g ON g.game_id = pg.game_id
                WHERE pg.player_id = :player_id
                """,
                {
                    "player_id": player_id,
                    "team_id": context.team_id,
                    "league_id": context.league_id,
                    "season_id": context.season_id,
                    "jersey": str(context.jersey_number) if context.jersey_number else None,
                },
            ).fetchone()
        except sqlite3.OperationalError:
            return False
        return bool(row and (row["same_team"] or row["same_jersey"]))

    def resolve_by_external_id(
        self, provider: str, external_player_id: str
    ) -> int | None:
        """Return the ARC player_id for a confirmed provider external ID, or None.

        Once an external ID is stored, this is the strongest and cheapest resolution
        path: O(1) lookup, no name matching, no scoring.
        """
        return self._find_by_external_id(provider, external_player_id)

    def store_external_id(
        self, player_id: int, provider: str, external_player_id: str
    ) -> None:
        """Persist a provider → ARC player_id mapping in player_external_ids.

        Idempotent for the same mapping.  A mapping already owned by another
        ARC player is an identity conflict and must be reviewed, never ignored.
        Future resolve_by_external_id() calls will return player_id directly,
        bypassing name-based matching entirely (spec §11).
        """
        existing_id = self._find_by_external_id(provider, external_player_id)
        if existing_id:
            if existing_id != player_id:
                raise ManualReviewRequired(
                    f"External ID {provider!r}/{external_player_id!r} is already "
                    f"mapped to ARC player {existing_id!r}, not {player_id!r}.",
                    reason_code="external_id_conflict",
                )
            return
        with self._db:
            self._db.execute(
                """
                INSERT INTO player_external_ids
                    (player_id, provider, external_player_id)
                VALUES (?, ?, ?)
                """,
                (player_id, provider, external_player_id),
            )

    def update_player_metadata(
        self, player_id: int, candidate: PlayerCandidate
    ) -> None:
        """Fill NULL metadata fields from a confirmed provider candidate.

        Only touches columns that are currently NULL — never overwrites confirmed
        data with lower-quality information (spec §6).
        Called after identity has been confirmed via external ID or strong match.
        """
        with self._db:
            self._db.execute(
                """
                UPDATE players SET
                    birth_date  = COALESCE(birth_date,  :birth_date),
                    nationality = COALESCE(nationality, :nationality),
                    height_cm   = COALESCE(height_cm,   :height_cm),
                    position    = COALESCE(position,    :position),
                    updated_at  = :now
                WHERE player_id = :player_id
                """,
                {
                    "player_id":   player_id,
                    "birth_date":  candidate.birth_date,
                    "nationality": candidate.nationality,
                    "height_cm":   candidate.height_cm,
                    "position":    candidate.position,
                    "now":         _utcnow(),
                },
            )

    def _store_entity_external_id(
        self,
        table: str,
        entity_column: str,
        external_column: str,
        entity_id: int,
        provider: str,
        external_id: str,
        entity_label: str,
    ) -> None:
        """Store an entity mapping while detecting both uniqueness conflicts."""
        allowed_mappings = {
            ("team_external_ids", "team_id", "external_team_id"),
            ("season_external_ids", "season_id", "external_season_id"),
            ("league_external_ids", "league_id", "external_league_id"),
        }
        if (table, entity_column, external_column) not in allowed_mappings:
            raise ValueError("Unsupported external ID mapping table.")

        provider = str(provider).strip()
        external_id = str(external_id).strip()
        if not provider or not external_id:
            raise ValueError("Provider and external ID must not be empty.")

        with self._db:
            existing_external = self._db.execute(
                f"SELECT {entity_column} FROM {table} "
                f"WHERE provider = ? AND {external_column} = ?",
                (provider, external_id),
            ).fetchone()
            if existing_external is not None:
                if int(existing_external[0]) != int(entity_id):
                    raise ManualReviewRequired(
                        f"External {entity_label} ID {provider!r}/{external_id!r} "
                        f"is already mapped to another ARC {entity_label}.",
                        reason_code="external_id_conflict",
                    )
                return

            existing_entity = self._db.execute(
                f"SELECT {external_column} FROM {table} "
                f"WHERE {entity_column} = ? AND provider = ?",
                (entity_id, provider),
            ).fetchone()
            if existing_entity is not None:
                if str(existing_entity[0]) != external_id:
                    raise ManualReviewRequired(
                        f"ARC {entity_label} {entity_id} already has a different "
                        f"{provider!r} external ID.",
                        reason_code="external_id_conflict",
                    )
                return

            self._db.execute(
                f"INSERT INTO {table} "
                f"({entity_column}, provider, {external_column}) "
                "VALUES (?, ?, ?)",
                (entity_id, provider, external_id),
            )

    def store_team_external_id(
        self, arc_team_id: int, provider: str, external_team_id: str
    ) -> None:
        """Store a provider-native team ID, rejecting conflicting mappings."""
        self._store_entity_external_id(
            "team_external_ids", "team_id", "external_team_id",
            arc_team_id, provider, external_team_id, "team",
        )

    def store_season_external_id(
        self, arc_season_id: int, provider: str, external_season_id: str
    ) -> None:
        """Store a provider-native season ID, rejecting conflicting mappings."""
        self._store_entity_external_id(
            "season_external_ids", "season_id", "external_season_id",
            arc_season_id, provider, external_season_id, "season",
        )

    def store_league_external_id(
        self, arc_league_id: int, provider: str, external_league_id: str
    ) -> None:
        """Store a provider-native league ID, rejecting conflicting mappings."""
        self._store_entity_external_id(
            "league_external_ids", "league_id", "external_league_id",
            arc_league_id, provider, external_league_id, "league",
        )

    # ── Candidate search ──────────────────────────────────────────────────────

    def _search_candidates(
        self, raw_name: str, context: IdentityContext | None = None
    ) -> list[dict]:
        """Return existing players that plausibly match *raw_name*, scored descending.

        Candidate discovery uses the possible edge-name tokens from every name
        profile (normal and reversed), plus exact canonical/alias lookup.  SQL
        only returns a bounded plausible set; Python then performs the detailed
        flexible name and context scoring.  Discovery never decides identity.
        """
        terms = set(_candidate_lookup_terms(raw_name))
        if context is not None:
            for name in _full_source_names(context):
                terms.update(_candidate_lookup_terms(name))
        if not terms and not raw_name.strip():
            return []

        clauses = [
            "p.canonical_name = ? COLLATE NOCASE",
            "pa.alias_name = ? COLLATE NOCASE",
        ]
        params: list[str] = [raw_name, raw_name]
        normalized_raw_name = normalize_alias(raw_name)
        if normalized_raw_name:
            clauses.extend(
                [
                    "normalize_alias(p.canonical_name) = ?",
                    "normalize_alias(pa.alias_name) = ?",
                ]
            )
            params.extend([normalized_raw_name, normalized_raw_name])

        for term in terms:
            normalized_term = normalize_alias(term)
            clauses.extend(
                [
                    "p.last_name = ? COLLATE NOCASE",
                    "p.canonical_name LIKE ? COLLATE NOCASE",
                    "pa.alias_name LIKE ? COLLATE NOCASE",
                ]
            )
            params.extend([term, f"%{term}%", f"%{term}%"])
            if len(normalized_term) >= 2:
                clauses.extend(
                    [
                        "normalize_alias(p.last_name) = ?",
                        "normalize_alias(p.canonical_name) LIKE ?",
                        "normalize_alias(pa.alias_name) LIKE ?",
                    ]
                )
                params.extend(
                    [
                        normalized_term,
                        f"%{normalized_term}%",
                        f"%{normalized_term}%",
                    ]
                )

        rows = self._db.execute(
            f"""
            SELECT DISTINCT
                p.player_id,
                p.canonical_name,
                p.first_name,
                p.last_name,
                p.birth_date,
                p.height_cm,
                p.position,
                p.identity_status
            FROM players p
            LEFT JOIN player_aliases pa ON pa.player_id = p.player_id
            WHERE {' OR '.join(clauses)}
            """,
            params,
        ).fetchall()

        if not rows:
            return []

        candidates = []
        for row in rows:
            p = dict(row)
            p["aliases"] = self._get_aliases(p["player_id"])
            p["_structured_name_malformed"] = _has_malformed_structured_name(p)
            if p["_structured_name_malformed"]:
                p["first_name"] = None
                p["last_name"] = None
            name_score = _score_context_name(raw_name, p, context)
            if name_score <= 0.0:
                continue
            p["_name_score"] = name_score
            p["_score"] = self._score_local_candidate_with_context(
                p, context, name_score
            )
            candidates.append(p)

        candidates.sort(key=lambda x: x["_score"], reverse=True)
        return candidates

    def _score_local_candidate_with_context(
        self,
        player: dict,
        context: IdentityContext | None,
        name_score: float,
    ) -> float:
        """Rank name-discovered local candidates using prior PlayerGame history.

        Context may separate initial collisions, but never rescues conflicting
        names. The public resolver separately requires a matching jersey before
        using a local name candidate as an automatic identity match.
        Missing history is neutral, so ordinary transfers remain valid.
        """
        if context is None or name_score < 0.80:
            return name_score

        score = name_score
        if context.position and player.get("position"):
            score += 0.03 if context.position == player["position"] else -0.03

        try:
            row = self._db.execute(
                """
                SELECT
                    SUM(CASE WHEN pg.team_id = :team_id
                              AND g.season_id = :season_id
                              AND g.league_id = :league_id THEN 1 ELSE 0 END) AS scoped_games,
                    SUM(CASE WHEN pg.team_id = :team_id
                              AND g.season_id = :season_id
                              AND g.league_id = :league_id
                              AND pg.shirt_number = :jersey_number THEN 1 ELSE 0 END) AS jersey_matches,
                    SUM(CASE WHEN pg.team_id = :team_id
                              AND g.season_id = :season_id
                              AND g.league_id = :league_id
                              AND pg.shirt_number IS NOT NULL THEN 1 ELSE 0 END) AS known_jerseys,
                    SUM(CASE WHEN pg.team_id = :team_id
                              AND g.season_id = :season_id
                              AND g.league_id = :league_id
                              AND pg.position = :position THEN 1 ELSE 0 END) AS position_matches
                FROM player_games pg
                JOIN games g ON g.game_id = pg.game_id
                WHERE pg.player_id = :player_id
                """,
                {
                    "player_id": player["player_id"],
                    "team_id": context.team_id,
                    "season_id": context.season_id,
                    "league_id": context.league_id,
                    "jersey_number": context.jersey_number,
                    "position": context.position,
                },
            ).fetchone()
        except sqlite3.OperationalError:
            # Resolver unit embeddings may intentionally omit fact tables.
            return max(0.0, min(1.0, score))

        if row and row["scoped_games"]:
            score += 0.18
            if context.jersey_number and row["jersey_matches"]:
                score += 0.08
            elif context.jersey_number and row["known_jerseys"]:
                score -= 0.08
            if context.position and row["position_matches"]:
                score += 0.03

        return max(0.0, min(1.0, score))

    def _has_local_jersey_match(
        self, player_id: int | str | None, context: IdentityContext
    ) -> bool:
        """Whether ARC history confirms this jersey for this team/season.

        Player names are used for candidate discovery only. A local identity is
        reused automatically only when its stored game history independently
        agrees with the incoming shirt number.
        """
        if player_id is None or not context.jersey_number:
            return False
        try:
            row = self._db.execute(
                """
                SELECT 1
                FROM player_games pg
                JOIN games g ON g.game_id = pg.game_id
                WHERE pg.player_id = :player_id
                  AND pg.team_id = :team_id
                  AND g.season_id = :season_id
                  AND g.league_id = :league_id
                  AND TRIM(CAST(pg.shirt_number AS TEXT)) = TRIM(:jersey_number)
                LIMIT 1
                """,
                {
                    "player_id": player_id,
                    "team_id": context.team_id,
                    "season_id": context.season_id,
                    "league_id": context.league_id,
                    "jersey_number": str(context.jersey_number),
                },
            ).fetchone()
        except sqlite3.OperationalError:
            return False
        return row is not None

    def _has_local_jersey_conflict(
        self, player_id: int | str, context: IdentityContext
    ) -> bool:
        """True when same-team/season history has jerseys but none matches."""
        if not context.jersey_number:
            return False
        try:
            rows = self._db.execute(
                """
                SELECT DISTINCT TRIM(CAST(pg.shirt_number AS TEXT)) AS jersey
                FROM player_games pg
                JOIN games g ON g.game_id = pg.game_id
                WHERE pg.player_id = :player_id
                  AND pg.team_id = :team_id
                  AND g.season_id = :season_id
                  AND g.league_id = :league_id
                  AND pg.shirt_number IS NOT NULL
                """,
                {
                    "player_id": player_id,
                    "team_id": context.team_id,
                    "season_id": context.season_id,
                    "league_id": context.league_id,
                },
            ).fetchall()
        except sqlite3.OperationalError:
            return False
        jerseys = {str(row["jersey"]) for row in rows if row["jersey"]}
        return bool(jerseys) and str(context.jersey_number).strip() not in jerseys

    def _score_existing_player(
        self, player_id: str, raw_name: str, context: IdentityContext | None = None
    ) -> float:
        """Score a source name against one already-known ARC identity."""
        row = self._db.execute(
            """
            SELECT player_id, canonical_name, first_name, last_name,
                   birth_date, height_cm, position, identity_status
            FROM players WHERE player_id = ?
            """,
            (player_id,),
        ).fetchone()
        if row is None:
            return 0.0
        player = dict(row)
        player["aliases"] = self._get_aliases(player_id)
        return _score_context_name(raw_name, player, context)

    def _get_aliases(self, player_id: str) -> list[str]:
        rows = self._db.execute(
            "SELECT alias_name FROM player_aliases WHERE player_id = ?",
            (player_id,),
        ).fetchall()
        return [r["alias_name"] for r in rows]

    def _find_by_external_id(
        self, provider: str, external_player_id: str
    ) -> int | None:
        row = self._db.execute(
            """
            SELECT player_id FROM player_external_ids
            WHERE provider = ? AND external_player_id = ?
            """,
            (provider, external_player_id),
        ).fetchone()
        return _coerce_arc_player_id(row["player_id"]) if row else None

    def _lookup_team_external_id(
        self, provider: str, arc_team_id: int
    ) -> str | None:
        """Return the provider's external team ID for an ARC team, or None."""
        row = self._db.execute(
            """
            SELECT external_team_id FROM team_external_ids
            WHERE provider = ? AND team_id = ?
            """,
            (provider, arc_team_id),
        ).fetchone()
        return row["external_team_id"] if row else None

    def _lookup_season_external_id(
        self, provider: str, arc_season_id: int
    ) -> str | None:
        """Return the provider's external season ID for an ARC season, or None."""
        row = self._db.execute(
            """
            SELECT external_season_id FROM season_external_ids
            WHERE provider = ? AND season_id = ?
            """,
            (provider, arc_season_id),
        ).fetchone()
        return row["external_season_id"] if row else None

    def _lookup_league_external_id(
        self, provider: str, arc_league_id: int
    ) -> str | None:
        """Return the provider's external league ID for an ARC league, or None."""
        row = self._db.execute(
            """
            SELECT external_league_id FROM league_external_ids
            WHERE provider = ? AND league_id = ?
            """,
            (provider, arc_league_id),
        ).fetchone()
        return row["external_league_id"] if row else None

    # ── Candidate evaluation ──────────────────────────────────────────────────

    def _evaluate_candidates(
        self, candidates: list[dict], context: IdentityContext
    ) -> ResolverResult | None:
        """Return the strongest provisional local candidate from name search.

        The public resolver must still confirm jersey/ID evidence before using
        this result as a persistent identity match. Returns None when no local
        candidate qualifies; the caller decides between review and creation.

        Rules:
        - Score < _MATCH: never auto-match.
        - Multiple candidates with separation < _MIN_SEP: do not force a match.
        - Score >= _STRONG_MATCH: match AND learn the incoming name as an alias.
        """
        best = candidates[0]
        best_score = best["_score"]
        second_score = candidates[1]["_score"] if len(candidates) > 1 else 0.0
        separation = best_score - second_score
        has_strong_full_source_match = bool(
            context
            and any(
                _score_name(full_name, best) >= _STRONG_MATCH
                for full_name in _full_source_names(context)
            )
        )

        if best_score < _MATCH:
            return None

        if best_score < _STRONG_MATCH and not has_strong_full_source_match:
            return None

        if len(candidates) > 1 and separation < _MIN_SEP:
            return None

        # Alias learning happens in resolve() only after independent evidence
        # confirmed this candidate; a provisional name match must not write.
        return ResolverResult(
            status=ResolverStatus.MATCH,
            player_id=best["player_id"],
            confidence=best_score,
        )

    # ── Provider-assisted resolution ───────────────────────────────────────────

    def _resolve_via_provider(
        self, context: IdentityContext
    ) -> ResolverResult | None:
        """Fetch a provider roster and resolve the player occurrence within it.

        Returns a ResolverResult on a confident match.
        Raises ManualReviewRequired when the roster yields ambiguous candidates.
        Returns None when no provider has a mapping for this team/season, so the
        caller falls through to name-only resolution.
        """
        provider_order = self._provider_priority_by_league.get(context.league_id)
        if provider_order:
            return self._resolve_via_prioritized_providers(context, provider_order)
        return self._resolve_provider_candidates(
            context, self._score_provider_rosters(context, self._iter_provider_rosters(context))
        )

    def _resolve_via_prioritized_providers(
        self, context: IdentityContext, provider_order: Sequence[str]
    ) -> ResolverResult | None:
        providers = {provider.provider_name: provider for provider in self._providers}
        deferred: list[tuple[PlayerCandidate, float, int | str | None]] = []
        basket_candidates: list[tuple[PlayerCandidate, float, int | str | None]] = []
        # The league's first provider (when it has fallbacks) is its primary
        # local roster source: Basket.ee for EstLatBL, the league API for BNXT.
        # Later providers only fill gaps and must not contradict it.
        primary = provider_order[0] if len(provider_order) > 1 else None
        primary_label = _PROVIDER_LABELS.get(primary or "", primary or "")

        for provider_name in provider_order:
            provider = providers.get(provider_name)
            if provider is None:
                continue
            rosters = self._iter_provider_rosters(context, providers=(provider,))
            scored = self._score_provider_rosters(context, rosters)
            if not scored:
                continue

            if provider_name == primary:
                self._review_conflicting_provider_jersey(context, scored)
                basket_candidates = scored
                if self._has_confident_provider_candidate(context, scored):
                    return self._resolve_provider_candidates(context, scored)

                # Do not let a second provider's name search silently choose
                # between multiple plausible Basket roster entries. If Basket
                # has returned a genuine tie, preserve it for manual review.
                if len(scored) > 1:
                    best_score = scored[0][1]
                    second_score = scored[1][1]
                    if (
                        best_score >= _MATCH
                        and second_score >= _MATCH
                        and best_score - second_score < _MIN_SEP
                    ):
                        raise ManualReviewRequired(
                            f"Ambiguous provider roster: multiple {primary_label} candidates "
                            "remain plausible and no ID/jersey evidence selects one.",
                            details={
                                "candidate_information": self._provider_candidate_details(scored)
                            },
                            reason_code="provider_ambiguous",
                        )
                continue

            if basket_candidates and self._providers_disagree(basket_candidates, scored):
                raise ManualReviewRequired(
                    f"{primary_label} and {_PROVIDER_LABELS.get(provider_name, provider_name)} rosters provide conflicting player evidence.",
                    details={
                        "candidate_information": self._provider_candidate_details(
                            basket_candidates + scored
                        )
                    },
                    reason_code="provider_conflict",
                )
            if basket_candidates:
                # API-Sports is a fallback: use it only after Basket has no
                # confident candidate and its evidence does not contradict Basket.
                return self._resolve_provider_candidates(context, scored)
            if self._has_confident_provider_candidate(context, scored):
                return self._resolve_provider_candidates(context, scored)
            deferred.extend(scored)

        if basket_candidates:
            return self._resolve_provider_candidates(context, basket_candidates)
        if deferred:
            return self._resolve_provider_candidates(context, deferred)
        return None

    def _score_provider_rosters(
        self,
        context: IdentityContext,
        rosters: Sequence[tuple[str, tuple[PlayerCandidate, ...]]],
    ) -> list[tuple[PlayerCandidate, float, int | str | None]]:
        grouped: dict[tuple[object, ...], tuple[PlayerCandidate, float, int | str | None]] = {}
        for _, roster in rosters:
            for candidate in roster:
                # The roster has already been fetched using provider-native
                # team/season IDs. Do not compare those IDs with ARC's internal
                # integer IDs inside the candidate scorer.
                score = _score_candidate_with_context(context, candidate)
                if score < _REVIEW_FLOOR:
                    continue
                arc_id = self._find_by_external_id(candidate.provider, candidate.external_player_id)
                if arc_id is not None:
                    score = min(1.0, score + 0.20)
                key = ("arc", arc_id) if arc_id is not None else (
                    "external", candidate.provider, candidate.external_player_id
                )
                if key not in grouped or score > grouped[key][1]:
                    grouped[key] = (candidate, score, arc_id)
        return sorted(grouped.values(), key=lambda item: item[1], reverse=True)

    def _resolve_provider_candidates(
        self,
        context: IdentityContext,
        scored: Sequence[tuple[PlayerCandidate, float, int | str | None]],
    ) -> ResolverResult | None:
        if not scored:
            return None
        self._review_conflicting_provider_jersey(context, scored)

        confirmed_ids: dict[int | str, tuple[PlayerCandidate, float]] = {}
        for candidate, score, arc_id in scored:
            if arc_id is None:
                continue
            name_score = self._score_existing_player(arc_id, context.raw_name, context)
            if (
                name_score >= _MATCH
                and self._provider_candidate_is_confident(
                    context, candidate, score, known_id=True, mapped_arc_id=arc_id
                )
            ):
                confirmed_ids[arc_id] = (candidate, score)
        if len(confirmed_ids) > 1:
            raise ManualReviewRequired(
                f"Multiple confirmed provider IDs have strong name evidence for {context.raw_name!r}.",
                reason_code="provider_conflict",
            )
        if confirmed_ids:
            arc_id, (candidate, _) = next(iter(confirmed_ids.items()))
            self._maybe_add_alias(arc_id, context.raw_name, context.provider)
            self.update_player_metadata(arc_id, candidate)
            return ResolverResult(
                status=ResolverStatus.MATCH,
                player_id=arc_id,
                confidence=1.0,
                provider=candidate.provider,
            )

        confident = [
            item for item in scored
            if self._provider_candidate_is_confident(
                context, item[0], item[1],
                known_id=item[2] is not None, mapped_arc_id=item[2],
            )
        ]
        if len(confident) > 1:
            raise ManualReviewRequired(
                f"Multiple provider roster candidates have strong evidence for {context.raw_name!r}.",
                details={"candidate_information": self._provider_candidate_details(confident)},
                reason_code="provider_ambiguous",
            )

        if confident:
            best_candidate, best_score, arc_id = confident[0]
            if arc_id:
                if self._score_existing_player(arc_id, context.raw_name, context) < _MATCH:
                    raise ManualReviewRequired(
                        f"Provider ID {best_candidate.provider!r}/"
                        f"{best_candidate.external_player_id!r} maps to {arc_id!r}, "
                        f"but its ARC name evidence conflicts with {context.raw_name!r}.",
                        reason_code="external_id_conflict",
                    )
                self._maybe_add_alias(arc_id, context.raw_name, context.provider)
                self.update_player_metadata(arc_id, best_candidate)
                return ResolverResult(
                    status=ResolverStatus.MATCH,
                    player_id=arc_id,
                    confidence=1.0,
                    provider=best_candidate.provider,
                )
            return self._confirm_from_roster(best_candidate, best_score, context)

        best_score = scored[0][1]
        second_score = scored[1][1] if len(scored) > 1 else 0.0
        separation = best_score - second_score
        if len(scored) > 1:
            reason = (
                f"Ambiguous provider roster for {context.raw_name!r}: multiple candidates "
                f"remain plausible (score {best_score:.2f}, separation {separation:.2f}); "
                "independent ID/jersey evidence does not select one. Manual review required."
            )
        else:
            reason = (
                f"Ambiguous provider roster for {context.raw_name!r}: a candidate was found "
                "by name, but no independent ID or jersey evidence confirms it. "
                "Manual review required."
            )
        raise ManualReviewRequired(
            reason,
            details={"candidate_information": self._provider_candidate_details(scored)},
            reason_code="provider_ambiguous" if len(scored) > 1 else "provider_unconfirmed",
        )

    def _has_confident_provider_candidate(
        self,
        context: IdentityContext,
        scored: Sequence[tuple[PlayerCandidate, float, int | str | None]],
    ) -> bool:
        confident = [
            item for item in scored
            if self._provider_candidate_is_confident(
                context, item[0], item[1],
                known_id=item[2] is not None, mapped_arc_id=item[2],
            )
        ]
        return bool(confident)

    def _provider_candidate_is_confident(
        self,
        context: IdentityContext,
        candidate: PlayerCandidate,
        score: float,
        *,
        known_id: bool = False,
        mapped_arc_id: int | str | None = None,
    ) -> bool:
        """Require independent ID or jersey evidence after name discovery.

        Provider jersey data can be stale or inconsistent across seasons. When
        the provider jersey conflicts, a unique same-team/league/season ARC
        player whose historical LiveStats jersey matches the incoming jersey
        is stronger evidence than that provider roster field.
        """
        full_names = _full_source_names(context)
        full_name_scores = [
            _score_candidate_name(name, candidate) for name in full_names
        ]
        # All supplied full-name representations must agree; one matching
        # hint must not mask a contradictory first_name/last_name pair.
        name_score = (
            min(full_name_scores)
            if full_name_scores
            else _score_candidate_name(context.raw_name, candidate)
        )
        # API-Sports sometimes reverses the surname and given-name initial in
        # its display/structured fields (e.g. "Aniste J."). Accept that layout
        # only when the full LiveStats name, surname and initial agree. The
        # normal independent ID/jersey/history checks below still apply.
        reversed_name_layout = _is_api_sports_reversed_surname_initial_match(
            context, candidate
        )
        if reversed_name_layout:
            name_score = max(name_score, 0.80)

        if score < _MATCH or name_score < 0.72:
            # Abbreviated LiveStats names can score below the provider threshold.
            # Permit the lower score only when a unique ARC identity strongly
            # matches the provider's full name and its same-scope game history
            # independently confirms the incoming jersey.
            local_id = self._local_jersey_confirmed_provider_identity(
                context, candidate
            )
            if (
                score < _REVIEW_FLOOR
                or local_id is None
                or (mapped_arc_id is not None and mapped_arc_id != local_id)
            ):
                return False

        if context.jersey_number:
            if candidate.jersey_number:
                if str(context.jersey_number).strip() == str(candidate.jersey_number).strip():
                    return True
                local_id = self._local_jersey_confirmed_provider_identity(
                    context, candidate
                )
                if local_id is None:
                    return False
                return mapped_arc_id is None or mapped_arc_id == local_id
            # A mapped provider ID or matching ARC game history can bridge a
            # missing provider jersey. A name-only candidate cannot.
            if known_id:
                return True
            return any(
                self._has_local_jersey_match(item["player_id"], context)
                for item in self._search_candidates(context.raw_name, context)
            )

        # Without a jersey, only a previously mapped provider ID is enough.
        return known_id

    def _providers_disagree(
        self,
        basket: Sequence[tuple[PlayerCandidate, float, int | str | None]],
        api: Sequence[tuple[PlayerCandidate, float, int | str | None]],
    ) -> bool:
        basket_candidates = [item[0] for item in basket if item[1] >= _MATCH]
        api_candidates = [item[0] for item in api if item[1] >= _MATCH]
        if not basket_candidates or not api_candidates:
            return False
        return not any(
            _score_candidate_name(basket_candidate.canonical_name or "", api_candidate)
            >= _MATCH
            for basket_candidate in basket_candidates
            for api_candidate in api_candidates
        )

    def _local_jersey_confirmed_provider_identity(
        self, context: IdentityContext, candidate: PlayerCandidate
    ) -> int | str | None:
        """Return one ARC identity confirmed by name + same-scope jersey history."""
        if not context.jersey_number:
            return None

        # The abbreviated LiveStats name is used to find plausible ARC
        # identities, but the provider's full name is the comparison anchor.
        # This avoids rejecting "R. Vanags" when the local identity is
        # "Ricards Daniels Vanags" and the provider returns "Ricards Vanags".
        search_name = candidate.canonical_name or context.raw_name
        matches: set[int | str] = set()
        for local in self._search_candidates(search_name, context):
            player_id = local["player_id"]
            if not self._has_local_jersey_match(player_id, context):
                continue
            local_provider_score = _score_candidate_name(
                local.get("canonical_name") or "", candidate
            )
            if local_provider_score < _STRONG_MATCH:
                continue
            if local.get("_name_score", 0.0) < _MATCH:
                continue
            matches.add(player_id)

        return next(iter(matches)) if len(matches) == 1 else None

    def _review_conflicting_provider_jersey(
        self,
        context: IdentityContext,
        scored: Sequence[tuple[PlayerCandidate, float, int | str | None]],
    ) -> None:
        if not context.jersey_number:
            return
        named = [
            (candidate, _score_candidate_name(name, candidate), arc_id)
            for candidate, _, arc_id in scored
            for name in (_full_source_names(context) or (context.raw_name,))
        ]
        matching_jersey_candidates = [
            (candidate, name_score, arc_id)
            for candidate, name_score, arc_id in named
            if candidate.jersey_number
            and str(candidate.jersey_number).strip() == context.jersey_number.strip()
            and name_score >= _STRONG_MATCH
        ]

        for named_candidate, name_score, mapped_arc_id in named:
            if not named_candidate.jersey_number:
                continue
            if str(named_candidate.jersey_number).strip() == context.jersey_number.strip():
                continue

            local_id = self._local_jersey_confirmed_provider_identity(
                context, named_candidate
            )
            if local_id is not None:
                if mapped_arc_id is None or mapped_arc_id == local_id:
                    continue
                raise ManualReviewRequired(
                    f"Provider ID {named_candidate.external_player_id!r} maps to ARC "
                    f"player {mapped_arc_id!r}, but same-team/season LiveStats history "
                    f"confirms a different ARC player {local_id!r} for {context.raw_name!r}.",
                    details={
                        "candidate_information": self._provider_candidate_details(
                            [(named_candidate, name_score, mapped_arc_id)]
                        )
                    },
                    reason_code="provider_local_conflict",
                )

            # Initial-only name evidence is not strong enough to turn a roster
            # jersey mismatch into a hard conflict. Let the unique jersey match
            # among provider candidates resolve such cases below.
            if name_score < _STRONG_MATCH:
                continue

            # A provider ID already mapped to an ARC identity is a hard identity
            # signal. If that known identity conflicts with the incoming jersey,
            # do not silently switch to another same-name roster candidate.
            # Send the contradiction to review.
            if mapped_arc_id is not None and name_score >= _STRONG_MATCH:
                raise ManualReviewRequired(
                    f"Known {named_candidate.provider} player ID "
                    f"{named_candidate.external_player_id!r} maps to ARC player "
                    f"{mapped_arc_id!r}, but its jersey number "
                    f"{named_candidate.jersey_number!r} conflicts with LiveStats "
                    f"jersey {context.jersey_number!r} for {context.raw_name!r}.",
                    details={
                        "candidate_information": self._provider_candidate_details(
                            [(named_candidate, name_score, mapped_arc_id)]
                        ),
                        "mapped_arc_player_id": mapped_arc_id,
                        "other_jersey_match": any(
                            candidate.external_player_id != named_candidate.external_player_id
                            for candidate, _, _ in matching_jersey_candidates
                        ),
                    },
                    reason_code="provider_known_id_conflict",
                )

            # A name search can legitimately return multiple people with the
            # same full name. In that case the exact roster jersey is the
            # discriminator; a different candidate's jersey must not force
            # review when another equally strong name candidate matches it.
            if any(
                candidate.external_player_id != named_candidate.external_player_id
                for candidate, _, _ in matching_jersey_candidates
            ):
                continue

            jersey_candidates = [
                (candidate, candidate_name_score, candidate_arc_id)
                for candidate, candidate_name_score, candidate_arc_id in named
                if candidate.external_player_id != named_candidate.external_player_id
                and candidate.jersey_number
                and str(candidate.jersey_number).strip() == context.jersey_number.strip()
                and candidate_name_score >= _REVIEW_FLOOR
            ]
            raise ManualReviewRequired(
                f"{named_candidate.provider} identifies {named_candidate.canonical_name!r}, "
                f"but its jersey number {named_candidate.jersey_number!r} conflicts "
                f"with LiveStats jersey {context.jersey_number!r} for {context.raw_name!r}.",
                details={
                    "candidate_information": self._provider_candidate_details(
                        [
                            (named_candidate, name_score, mapped_arc_id),
                            *jersey_candidates,
                        ]
                    )
                },
                reason_code="provider_jersey_conflict",
            )

    def _provider_candidate_details(
        self,
        scored: Sequence[tuple[PlayerCandidate, float, int | str | None]],
    ) -> list[dict[str, object]]:
        return [
            {
                "provider": candidate.provider,
                "external_player_id": candidate.external_player_id,
                "canonical_name": candidate.canonical_name,
                "first_name": candidate.first_name,
                "last_name": candidate.last_name,
                "team_id": candidate.team_id,
                "season_id": candidate.season_id,
                "jersey_number": candidate.jersey_number,
                "position": candidate.position,
                "confidence": score,
            }
            for candidate, score, _ in scored
        ]

    def _iter_provider_rosters(
        self,
        context: IdentityContext,
        providers: Sequence[IdentityProvider] | None = None,
    ) -> tuple[tuple[str, tuple[PlayerCandidate, ...]], ...]:
        """Return all provider rosters available for this ARC team/season context.

        Iterates configured providers in order and yields every successful roster.
        Missing mappings and provider failures are diagnosed and cached separately
        so they cannot be mistaken for an empty roster.
        """
        rosters: list[tuple[str, tuple[PlayerCandidate, ...]]] = []
        for provider in providers if providers is not None else self._providers:
            override = self._provider_roster_mapping_overrides.get(
                (provider.provider_name, context.league_id, context.season_id, context.team_id)
            )
            if override:
                ext_league, ext_season, ext_team = override
            else:
                ext_team = self._lookup_team_external_id(
                    provider.provider_name, context.team_id
                )
                ext_season = self._lookup_season_external_id(
                    provider.provider_name, context.season_id
                )
                ext_league = self._lookup_league_external_id(
                    provider.provider_name, context.league_id
                )
            # A provider is considered applicable only when all entity mappings
            # for this occurrence are explicitly configured.  The roster API
            # accepts team/season only; league mapping is the coverage gate and
            # remains available for provider calls that require a league ID.
            missing = tuple(
                name
                for name, value in (
                    ("league", ext_league),
                    ("season", ext_season),
                    ("team", ext_team),
                )
                if not value
            )
            if missing:
                warning_key = (
                    provider.provider_name,
                    context.league_id,
                    context.season_id,
                    context.team_id,
                    missing,
                )
                if warning_key not in self._logged_missing_mappings:
                    _LOGGER.warning(
                        "Provider roster skipped: provider=%s missing=%s arc_league=%s arc_season=%s arc_team=%s",
                        provider.provider_name,
                        ",".join(missing),
                        context.league_id,
                        context.season_id,
                        context.team_id,
                    )
                    self._logged_missing_mappings.add(warning_key)
                continue

            cache_key = (
                provider.provider_name,
                ext_league,
                ext_season,
                ext_team,
            )
            cached = (
                self._roster_cache.get(*cache_key)
                if self._roster_cache is not None
                else None
            )
            if cached is not None:
                _LOGGER.debug(
                    "Provider roster cache hit: provider=%s league=%s season=%s team=%s status=%s",
                    *cache_key,
                    cached.status,
                )
                if cached.status in ("success", "empty"):
                    rosters.append((provider.provider_name, cached.roster))
                else:
                    _LOGGER.warning(
                        "Cached provider roster unavailable: provider=%s league=%s season=%s team=%s status=%s error=%s",
                        *cache_key,
                        cached.status,
                        cached.error,
                    )
                continue

            try:
                roster = provider.get_season_roster(ext_team, ext_season)
            except ProviderCoverageError as exc:
                if self._roster_cache is not None:
                    self._roster_cache.put(*cache_key, "unsupported", error=str(exc))
                _LOGGER.warning(
                    "Provider roster coverage unavailable: provider=%s league=%s season=%s team=%s error=%s",
                    *cache_key,
                    exc,
                )
                continue
            except ProviderError as exc:
                if self._roster_cache is not None:
                    self._roster_cache.put(*cache_key, "error", error=str(exc))
                _LOGGER.warning(
                    "Provider roster request failed: provider=%s league=%s season=%s team=%s error=%s",
                    *cache_key,
                    exc,
                )
                continue

            status = "success" if roster else "empty"
            if self._roster_cache is not None:
                self._roster_cache.put(*cache_key, status, roster=roster)
            _LOGGER.info(
                "Provider roster retrieved: provider=%s league=%s season=%s team=%s status=%s players=%s",
                *cache_key,
                status,
                len(roster),
            )
            rosters.append((provider.provider_name, roster))
        return tuple(rosters)

    def _confirm_from_roster(
        self,
        candidate: PlayerCandidate,
        best_score: float,
        context: IdentityContext,
    ) -> ResolverResult:
        """Link a name-matched roster candidate to an ARC player, creating one if needed.

        Search ARC for an existing player matching the candidate's canonical name.
        If found confidently, store the external ID on that player (MATCH).
        If ARC has a similar-but-not-confident player, raise ManualReviewRequired
        to prevent creating a duplicate.
        If ARC has no similar player, create a new player from provider data (CREATED).
        """
        search_name = candidate.canonical_name or context.raw_name
        arc_candidates = self._search_candidates(search_name, context)

        player_id: int | None = None
        provider_jersey_confirmed = bool(
            context.jersey_number
            and candidate.jersey_number
            and str(context.jersey_number).strip() == str(candidate.jersey_number).strip()
        )
        strong_local = [
            item for item in arc_candidates
            if item["_score"] >= _MATCH
            and (
                provider_jersey_confirmed
                or self._has_local_jersey_match(item["player_id"], context)
            )
        ]
        if len(strong_local) > 1:
            raise ManualReviewRequired(
                f"Provider confirms {candidate.canonical_name!r}, but multiple ARC identities have strong name evidence and cannot be separated safely.",
                details={"candidate_players": _local_candidate_details(strong_local)},
                reason_code="local_ambiguous",
            )
        if strong_local:
            player_id = strong_local[0]["player_id"]
        else:
            provider_full_name = candidate.canonical_name or ""
            supported_local = [
                item
                for item in arc_candidates
                if item["_score"] >= _REVIEW_FLOOR
                # "Tervell Beck" vs ARC "Wesley Van Beck": an explicitly
                # different given name is another person, not a near-duplicate.
                and not (
                    provider_full_name
                    and _score_name(provider_full_name, item) <= _REVIEW_FLOOR
                    and not self._has_local_jersey_match(item["player_id"], context)
                )
                and not self._is_different_person_by_full_name(item, context)
            ]
            if supported_local:
                top = supported_local[0]
                raise ManualReviewRequired(
                    f"Provider confirms {candidate.canonical_name!r} (ext_id "
                    f"{candidate.external_player_id!r}) but ARC has a context-supported "
                    f"identity {top['canonical_name']!r} (score {top['_score']:.2f}). "
                    "Manual review required to prevent duplicate creation.",
                    details={"candidate_players": _local_candidate_details(supported_local)},
                    reason_code="provider_local_unlinked",
                )

        if player_id:
            status = ResolverStatus.MATCH
        else:
            # No similar ARC player — this is a genuinely new player.
            player_id = self._create_player_from_candidate(candidate, context)
            status = ResolverStatus.CREATED

        # External ID confirmed: persist the link then learn the incoming name variant.
        self.store_external_id(player_id, candidate.provider, candidate.external_player_id)
        self._maybe_add_alias(player_id, context.raw_name, context.provider)
        self.update_player_metadata(player_id, candidate)

        return ResolverResult(
            status=status,
            player_id=player_id,
            confidence=best_score,
            provider=candidate.provider,
        )

    def _has_reliable_local_conflict(
        self, player: dict, context: IdentityContext
    ) -> bool:
        if player.get("identity_status") in ("verified", "conflicted"):
            return True
        try:
            row = self._db.execute(
                """
                SELECT 1
                FROM player_games pg
                JOIN games g ON g.game_id = pg.game_id
                WHERE pg.player_id = :player_id
                  AND pg.team_id = :team_id
                  AND g.season_id = :season_id
                  AND g.league_id = :league_id
                  AND (:jersey_number IS NULL OR pg.shirt_number = :jersey_number)
                LIMIT 1
                """,
                {
                    "player_id": player["player_id"],
                    "team_id": context.team_id,
                    "season_id": context.season_id,
                    "league_id": context.league_id,
                    "jersey_number": context.jersey_number,
                },
            ).fetchone()
        except sqlite3.OperationalError:
            return False
        return row is not None

    def _create_player_from_candidate(
        self, candidate: PlayerCandidate, context: IdentityContext
    ) -> int:
        """Create a new ARC player using the provider's richer identity data.

        Prefers complete provider profile names and never stores an initial as a
        complete given name or surname when fuller context is available.
        """
        player_id = self._next_player_id()
        candidate_name = candidate.canonical_name
        candidate_first, candidate_last = _split_display_name(candidate_name or "")
        candidate_is_full = bool(
            _looks_like_full_name(candidate_name or "")
            and candidate_first
            and candidate_last
            and not _is_initial_like(candidate_first)
            and not _is_initial_like(candidate_last)
        )
        source_is_full = bool(
            context.first_name
            and context.last_name
            and not _is_initial_like(context.first_name)
            and not _is_initial_like(context.last_name)
        )

        if candidate_is_full:
            source_name = (
                f"{context.first_name.strip()} {context.last_name.strip()}"
                if source_is_full
                else None
            )
            if source_name and _same_normalized_name_tokens(source_name, candidate_name or ""):
                first_name = context.first_name.strip()
                last_name = _strip_trailing_name_suffix(context.last_name)
                canonical = f"{first_name} {context.last_name.strip()}"
            else:
                first_name = candidate_first
                last_name = _strip_trailing_name_suffix(candidate_last)
                if "," in (candidate_name or ""):
                    suffix = _name_suffix_from_display(candidate_name)
                    canonical = f"{first_name} {candidate_last}" + (f" {suffix}" if suffix else "")
                else:
                    canonical = candidate_name.strip()
        elif source_is_full:
            first_name = context.first_name.strip()
            last_name = _strip_trailing_name_suffix(context.last_name)
            canonical = f"{first_name} {context.last_name.strip()}"
        elif candidate_is_full:
            canonical = candidate_name.strip()
            first_name = candidate.first_name or candidate_first
            last_name = _strip_trailing_name_suffix(candidate.last_name or candidate_last)
        else:
            canonical = _preferred_canonical_name(context, candidate_name)
            first_name = candidate_first if candidate_is_full else None
            last_name = _strip_trailing_name_suffix(candidate_last) if candidate_is_full else None
        now = _utcnow()
        with self._db:
            self._db.execute(
                """
                INSERT INTO players
                    (player_id, canonical_name, first_name, last_name,
                     birth_date, nationality, height_cm, position,
                     identity_status, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,'unverified',?,?)
                """,
                (
                    player_id, canonical, first_name, last_name,
                    candidate.birth_date, candidate.nationality,
                    candidate.height_cm, candidate.position,
                    now, now,
                ),
            )
        return player_id

    # ── Write operations ──────────────────────────────────────────────────────

    def _create_player(self, context: IdentityContext) -> int:
        """Insert a new unverified player row and return the generated player_id."""
        player_id = self._next_player_id()
        canonical_name = _preferred_canonical_name(context)
        if context.first_name and context.last_name:
            first_name = context.first_name
            last_name = _strip_trailing_name_suffix(context.last_name)
        elif "," in canonical_name:
            first_name, last_name = _split_display_name(canonical_name)
        else:
            first_name, last_name = None, None
        now = _utcnow()
        with self._db:
            self._db.execute(
                """
                INSERT INTO players
                    (player_id, canonical_name, first_name, last_name,
                     position, identity_status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'unverified', ?, ?)
                """,
                (
                    player_id,
                    canonical_name,
                    first_name,
                    last_name,
                    context.position,
                    now,
                    now,
                ),
            )
        return player_id

    def _next_player_id(self) -> int:
        row = self._db.execute(
            "SELECT COALESCE(MAX(CAST(player_id AS INTEGER)), 0) + 1 AS next_id FROM players"
        ).fetchone()
        return int(row["next_id"])

    def _store_context_external_id(
        self, player_id: int | None, context: IdentityContext
    ) -> None:
        """Persist confirmed source identifiers after a successful resolution."""
        if player_id and context.external_player_id:
            self.store_external_id(
                player_id, context.provider, context.external_player_id
            )
        if player_id and context.photo_key:
            existing = self._find_by_external_id(_PHOTO_PROVIDER, context.photo_key)
            if existing is None:
                with self._db:
                    self._db.execute(
                        "INSERT INTO player_external_ids (player_id, provider, external_player_id) VALUES (?, ?, ?)",
                        (player_id, _PHOTO_PROVIDER, context.photo_key),
                    )
            elif existing != player_id:
                # Shared or placeholder image: keep the first owner, never merge.
                _LOGGER.info(
                    "Photo key %s already linked to ARC player %s; not linking %s",
                    context.photo_key, existing, player_id,
                )

    def _maybe_add_alias(
        self, player_id: int, raw_name: str, source: str
    ) -> None:
        """Store *raw_name* as an alias for *player_id* if it is not already the
        canonical name and has not been stored before.

        Only called when score >= _STRONG_MATCH, satisfying the spec requirement
        that name similarity alone must never automatically create an alias.
        """
        normalized_raw_name = normalize_alias(raw_name)
        if not normalized_raw_name:
            return

        row = self._db.execute(
            "SELECT canonical_name FROM players WHERE player_id = ?",
            (player_id,),
        ).fetchone()
        if row and normalize_alias(row["canonical_name"]) == normalized_raw_name:
            return  # incoming name IS the canonical name; no alias entry needed

        existing_aliases = self._db.execute(
            "SELECT alias_name FROM player_aliases WHERE player_id = ?",
            (player_id,),
        ).fetchall()
        if any(normalize_alias(alias["alias_name"]) == normalized_raw_name for alias in existing_aliases):
            return

        with self._db:
            self._db.execute(
                """
                INSERT OR IGNORE INTO player_aliases
                    (player_id, alias_name, source)
                VALUES (?, ?, ?)
                """,
                (player_id, raw_name, source),
            )


# ── Name utilities (module-level for testability) ─────────────────────────────

def _has_malformed_structured_name(player: dict) -> bool:
    first = str(player.get("first_name") or "").strip()
    last = str(player.get("last_name") or "").strip()
    canonical = str(player.get("canonical_name") or "").strip()
    if not first or not last:
        return False
    if _is_initial_like(first) or _is_initial_like(last):
        return True
    canonical_first, canonical_last = _split_display_name(canonical)
    if not canonical_first or not canonical_last:
        return False
    structured_last_tokens = _normalize_token_list(last)
    if structured_last_tokens and structured_last_tokens[-1] in _NAME_SUFFIXES:
        structured_last_tokens = structured_last_tokens[:-1]
    structured_last = "".join(structured_last_tokens)
    structured = (normalize_alias(first), structured_last)
    canonical_parts = (normalize_alias(canonical_first), normalize_alias(canonical_last))
    return structured not in (canonical_parts, tuple(reversed(canonical_parts)))


def _local_candidate_details(candidates: Sequence[dict]) -> list[dict[str, object]]:
    return [
        {
            "player_id": candidate["player_id"],
            "canonical_name": candidate["canonical_name"],
            "first_name": candidate.get("first_name"),
            "last_name": candidate.get("last_name"),
            "position": candidate.get("position"),
            "identity_status": candidate.get("identity_status"),
            "confidence": candidate["_score"],
            "structured_name_malformed": candidate.get("_structured_name_malformed", False),
        }
        for candidate in candidates
    ]


def _last_name_token(raw_name: str) -> str:
    """Return the last-name token used to seed the candidate DB search.

    Handles 'First Last', 'F. Last', and 'Last, First' formats.
    The full scoring is done in Python afterward; this is just a broad-net key.
    """
    raw_name = raw_name.strip()
    if not raw_name:
        return ""
    if "," in raw_name:
        return raw_name.split(",", 1)[0].strip()
    return raw_name.split()[-1]


def _candidate_lookup_terms(raw_name: str) -> tuple[str, ...]:
    """Return a small set of raw/normalized edge tokens for SQL discovery.

    The normal and reversed profiles contribute both possible surname positions;
    raw tokens retain diacritics for direct alias lookup, while normalized tokens
    find ASCII canonical forms of the same observed name.
    """
    terms: set[str] = set()
    for profile in _name_profiles(raw_name):
        last = profile["last"]
        if isinstance(last, str) and len(last) >= 2:
            terms.add(last)
    for token in re.findall(r"[^\s,./-]+", raw_name):
        normalized = normalize_alias(token)
        if normalized in _NAME_SUFFIXES:
            continue
        if len(token) >= 2:
            terms.add(token)
            if len(normalized) >= 2:
                terms.add(normalized)
    return tuple(sorted(terms))


def _parse_name_parts(name: str) -> tuple[str | None, str | None]:
    """Return (normalized_first, normalized_last) from a display name string.

    Handles 'First Last', 'F. Last', 'Last, First', and bare 'Last'.
    For two-token names, also tolerates reversed order by preferring the variant
    where the first token is more likely a given name.
    Returns normalized tokens (lowercase, no diacritics, no punctuation) so
    that comparisons are consistent regardless of source encoding.
    """
    profiles = _name_profiles(name)
    if not profiles:
        return None, None
    profile = profiles[0]
    first = profile["given_tokens"][0] if profile["given_tokens"] else None
    return first, profile["last"]


def _name_profiles(name: str) -> list[dict[str, list[str] | str | bool | None]]:
    """Build plausible normalized name profiles, keeping suffixes separate.

    Handles ``First Last``, ``Last First``, ``Last, First`` and common suffixes
    (Jr., Sr., II, III, IV, V). A suffix is identity context, never a surname.
    """
    raw = name.strip()
    if not raw:
        return []

    suffix: str | None = None

    if "," in raw:
        left, right = [part.strip() for part in raw.split(",", 1)]
        left_tokens = _normalize_token_list(left)
        right_tokens = _normalize_token_list(right)

        left_suffix = left_tokens[-1] if left_tokens and left_tokens[-1] in _NAME_SUFFIXES else None
        right_suffix = right_tokens[-1] if right_tokens and right_tokens[-1] in _NAME_SUFFIXES else None
        if left_suffix and right_suffix and left_suffix != right_suffix:
            return []
        suffix = left_suffix or right_suffix
        if left_suffix:
            left_tokens = left_tokens[:-1]
        if right_suffix:
            right_tokens = right_tokens[:-1]

        if not left_tokens:
            return []

        last = "".join(left_tokens) or None
        profiles: list[dict[str, list[str] | str | bool | None]] = [
            {
                "last": last,
                "given_tokens": right_tokens,
                "reversed_order": False,
                "suffix": suffix,
            }
        ]
        profiles.extend(
            {
                "last": component,
                "given_tokens": right_tokens,
                "reversed_order": False,
                "suffix": suffix,
            }
            for component in left_tokens
            if component and component != last
        )
        return profiles

    tokens = _normalize_token_list(raw)
    if tokens and tokens[-1] in _NAME_SUFFIXES:
        suffix = tokens.pop()

    if len(tokens) == 1:
        return [
            {
                "last": tokens[0] or None,
                "given_tokens": [],
                "reversed_order": False,
                "suffix": suffix,
            }
        ]
    if len(tokens) < 2:
        return []

    given_tokens = tokens[:-1]
    last = tokens[-1]
    profiles = [
        {
            "last": last or None,
            "given_tokens": given_tokens,
            "reversed_order": False,
            "suffix": suffix,
        }
    ]
    profiles.extend(
        {
            "last": component,
            "given_tokens": given_tokens,
            "reversed_order": False,
            "suffix": suffix,
        }
        for component in _normalize_token_list(raw.split()[-2] if suffix and len(raw.split()) >= 2 else raw.split()[-1])
        if component and component != last
    )
    # Compound surnames ("Jens Te Velde", "Bas van der Berg") are also written
    # joined ("Tevelde"); the given name must still match on its own.
    for size in (2, 3):
        if len(tokens) > size:
            profiles.append(
                {
                    "last": "".join(tokens[-size:]),
                    "given_tokens": tokens[:-size],
                    "reversed_order": False,
                    "suffix": suffix,
                }
            )
    profiles.append(
        {
            "last": tokens[0] or None,
            "given_tokens": tokens[1:],
            "reversed_order": True,
            "suffix": suffix,
        }
    )
    return profiles


def _normalize_token_list(text: str) -> list[str]:
    """Normalize and split name text into comparable tokens.

    Keeps initials as single-letter tokens and strips punctuation separators.
    """
    tokens = re.split(r"[\s\-./]+", text.strip())
    normalized = [normalize_alias(token) for token in tokens if token]
    return [token for token in normalized if token]


def _same_normalized_name_tokens(first: str, second: str) -> bool:
    first_tokens = _normalize_token_list(first)
    second_tokens = _normalize_token_list(second)
    return bool(first_tokens and sorted(first_tokens) == sorted(second_tokens))


# Common English given-name forms of one person (LiveStats feeds alternate
# between "Billy Garrett" and "William Garrett"). Equivalent forms score like
# a matching initial (0.80): team/season/jersey evidence must still confirm.
_NICKNAME_GROUPS = (
    {"william", "will", "bill", "billy", "willie", "liam"},
    {"joshua", "josh"}, {"michael", "mike", "mikey"}, {"matthew", "matt"},
    {"roderick", "rod", "roddy"}, {"wesley", "wes"}, {"christopher", "chris"},
    {"nicholas", "nick", "nicolas"}, {"anthony", "tony"}, {"alexander", "alex"},
    {"daniel", "dan", "danny"}, {"david", "dave"}, {"james", "jim", "jimmy", "jamie"},
    {"joseph", "joe", "joey"}, {"thomas", "tom", "tommy"}, {"samuel", "sam", "sammy"},
    {"benjamin", "ben"}, {"timothy", "tim"}, {"zachary", "zach", "zack"},
    {"jacob", "jake"}, {"robert", "rob", "bob", "bobby", "robbie"},
    {"richard", "rick", "ricky", "rich"}, {"steven", "stephen", "steve"},
    {"edward", "ed", "eddie"}, {"gregory", "greg"}, {"jeffrey", "jeff"},
    {"kenneth", "ken", "kenny"}, {"lawrence", "larry"}, {"patrick", "pat"},
    {"ronald", "ron", "ronnie"}, {"raymond", "ray"}, {"jonathan", "jon"},
    {"nathan", "nathaniel", "nate"}, {"andrew", "andy", "drew"}, {"andrzej", "andy"},
    {"evangelos", "vangelis", "vangelos"}, {"cameron", "cam"}, {"maximilian", "max"},
    {"frederick", "fred", "freddie"}, {"donald", "don"}, {"douglas", "doug"},
)


def _given_name_forms(token: str) -> set[str]:
    """The token, its Đ transliterations (Djoko/Doko) and nickname group."""
    forms = {token, token.replace("dj", "d")}
    for group in _NICKNAME_GROUPS:
        if forms & group:
            forms |= group
    return forms


def _surname_key(value: str | None) -> str | None:
    """Surname compared without spaces or hyphens ("Te Velde" = "Tevelde")."""
    return value.replace(" ", "").replace("-", "") if value else value


def _score_given_tokens(inc: list[str], ex: list[str]) -> float:
    """Score normalized given-name token lists when surnames already match."""
    if not inc and not ex:
        return 0.60
    if not inc or not ex:
        return 0.55

    inc0 = inc[0]
    ex0 = ex[0]
    if inc0 == ex0:
        if _conflicting_explicit_middle_names(inc, ex):
            return 0.65
        return 0.90

    # Initial-aware checks (e.g., 'K.' vs 'Kristjan', or middle-initial forms).
    inc_initials = {tok[0] for tok in inc if tok}
    ex_initials = {tok[0] for tok in ex if tok}
    if inc0 and ex0 and (len(inc0) == 1 or len(ex0) == 1):
        if inc0[0] == ex0[0]:
            return 0.80
        # "B." (Billy) for William: the initial of a nickname form.
        single, full = (inc0, ex0) if len(inc0) == 1 else (ex0, inc0)
        if len(full) > 1 and single in {form[0] for form in _given_name_forms(full)}:
            return 0.80
    if len(inc0) > 1 and len(ex0) > 1 and _given_name_forms(inc0) & _given_name_forms(ex0):
        return 0.80
    # Goes by a middle name: "Render Antonio Woods" / "Antonio Woods",
    # "Daniel Ionut Voicu" / "Ionut Voicu".
    shorter, longer = (inc, ex) if len(inc) < len(ex) else (ex, inc)
    if len(shorter[0]) > 1 and len(longer) > 1 and shorter[0] in longer[1:]:
        return 0.80
    # One added or dropped letter in a full given name: "Todrick" / "Toddrick".
    # (A substituted letter is a different name: Mario / Marco, Jason / Jaxon.)
    if (min(len(inc0), len(ex0)) >= 5 and abs(len(inc0) - len(ex0)) == 1 and inc0[0] == ex0[0]
            and _within_one_edit(inc0, ex0)):
        return 0.80
    # Prefix similarity covers practical truncations (e.g., Krist vs Kristjan)
    # while staying below auto-match thresholds.
    if len(inc0) >= 4 and ex0.startswith(inc0):
        return 0.72
    if len(ex0) >= 4 and inc0.startswith(ex0):
        return 0.72

    return 0.50


def _conflicting_explicit_middle_names(inc: list[str], ex: list[str]) -> bool:
    """Return true only for conflicting non-initial middle-name evidence."""
    incoming = [token for token in inc[1:] if len(token) > 1]
    existing = [token for token in ex[1:] if len(token) > 1]
    if not incoming or not existing:
        return False
    return not bool(set(incoming).intersection(existing))


def _score_first_names(inc: str | None, ex: str | None) -> float:
    """Score two normalized first-name tokens against each other.

    Returns:
        0.90  exact match
        0.80  one or both sides is a single-character initial that agrees
        0.60  last-name-only match — neither side has a first name
        0.55  one side is missing a first name
        0.50  both sides have first names that do not match
    """
    if not inc and not ex:
        return 0.60
    if not inc or not ex:
        return 0.55
    if inc == ex:
        return 0.90
    # Initial check: one or both sides reduce to a single character.
    inc_base = inc.replace(".", "")
    ex_base = ex.replace(".", "")
    if inc_base and ex_base and (len(inc_base) <= 1 or len(ex_base) <= 1):
        if inc_base[0] == ex_base[0]:
            return 0.80
    return 0.50


def _score_name(raw_name: str, player: dict) -> float:
    """Return a 0.0–1.0 confidence score for *raw_name* matching *player*.

    Score scale:
        1.00  exact normalized match against the canonical name
        0.95  exact normalized match against a stored alias
        0.90  last-name match + exact full first name (via DB fields or alias)
        0.80  last-name match + matching initial
        0.60  last-name match, neither side has a first name component
        0.55  last-name match, one side is missing a first name
        0.50  last-name match, but first names conflict
        0.00  no meaningful last-name match
    """
    raw_norm = normalize_alias(raw_name)
    raw_tokens = _normalize_token_list(raw_name)

    if raw_norm and raw_tokens == _normalize_token_list(player["canonical_name"]):
        return 1.0

    for alias in player["aliases"]:
        if raw_norm and raw_tokens == _normalize_token_list(alias):
            # An abbreviated alias such as "K. Kilk" is an observed display
            # form shared by many people, not identity evidence: it is worth
            # no more than an initial + surname match.
            return 0.80 if _alias_is_abbreviated(alias) else 0.95

    incoming_profiles = _name_profiles(raw_name)
    if not incoming_profiles:
        return 0.0

    existing_profiles: list[dict[str, list[str] | str | bool | None]] = []

    ex_last = normalize_alias(player.get("last_name") or "") or None
    ex_first_tokens = _normalize_token_list(player.get("first_name") or "")
    if ex_last:
        existing_profiles.append({"last": ex_last, "given_tokens": ex_first_tokens, "reversed_order": False})

    canonical_profiles = _name_profiles(player.get("canonical_name") or "")
    incoming_suffixes = {
        profile.get("suffix") for profile in incoming_profiles if profile.get("suffix")
    }
    canonical_suffixes = {
        profile.get("suffix") for profile in canonical_profiles if profile.get("suffix")
    }
    if incoming_suffixes and canonical_suffixes and not incoming_suffixes.intersection(canonical_suffixes):
        return 0.0
    existing_profiles.extend(canonical_profiles)

    # Aliases are observed forms, not additional structured identity evidence.
    # An exact normalized alias is handled above; allowing a short alias such as
    # "K. Kitsing" to fuzzy-match "Kris Kitsing" would turn a weak initial into
    # an unsafe automatic merge.

    best = 0.0
    for inc in incoming_profiles:
        inc_last = inc["last"]
        if not inc_last:
            continue
        inc_given = inc["given_tokens"]
        for ex in existing_profiles:
            ex_last_p = ex["last"]
            if not ex_last_p or _surname_key(inc_last) != _surname_key(ex_last_p):
                continue
            inc_suffix = inc.get("suffix")
            ex_suffix = ex.get("suffix")
            if inc_suffix and ex_suffix and inc_suffix != ex_suffix:
                continue
            score = _score_given_tokens(inc_given, ex["given_tokens"])
            if bool(inc_suffix) != bool(ex_suffix):
                score = min(score, 0.80)
            if (inc.get("reversed_order") or ex.get("reversed_order")) and score < 0.72:
                continue
            # A reversed reading ("Thomas" as surname) of a multi-word name must
            # agree on every remaining word: "Thomas Van Der Geijn" is not
            # "Thomas Van der Mars" just because both continue with "Van".
            if (inc.get("reversed_order") or ex.get("reversed_order")) and not _given_lists_agree(
                inc_given, ex["given_tokens"]
            ):
                continue
            if score > best:
                best = score

    return best


def _within_one_edit(a: str, b: str) -> bool:
    """True when a and b differ by at most one insertion, deletion or substitution."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = j = edits = 0
    while i < len(a) and j < len(b):
        if a[i] != b[j]:
            edits += 1
            if edits > 1:
                return False
            if len(a) == len(b):
                i += 1
            j += 1
            continue
        i += 1
        j += 1
    return edits + (len(b) - j) <= 1


def _given_lists_agree(inc: list[str], ex: list[str]) -> bool:
    """Every position present on both sides is equal or an initial of the other."""
    for a, b in zip(inc, ex):
        if a == b:
            continue
        if (len(a) == 1 and b.startswith(a)) or (len(b) == 1 and a.startswith(b)):
            continue
        return False
    return True


def _alias_is_abbreviated(alias: str) -> bool:
    tokens = [token for token in re.split(r"[\s,]+", alias.strip()) if token]
    if len(tokens) < 2:
        return True
    return any(len(token.strip(".-")) <= 1 or token.endswith(".") for token in tokens)


def _full_source_names(context: IdentityContext) -> tuple[str, ...]:
    names: list[str] = []
    if context.first_name and context.last_name:
        first = context.first_name.strip()
        last = context.last_name.strip()
        if first and last and not _is_initial_like(first):
            names.append(f"{first} {last}")
    if context.canonical_name_hint and _looks_like_full_name(context.canonical_name_hint):
        names.append(context.canonical_name_hint)
    return tuple(dict.fromkeys(names))


def _score_context_name(
    raw_name: str, player: dict, context: IdentityContext | None
) -> float:
    raw_score = _score_name(raw_name, player)
    if context is None:
        return raw_score
    for full_name in _full_source_names(context):
        full_score = _score_name(full_name, player)
        if raw_score < _MATCH or full_score < _MATCH:
            if max(raw_score, full_score) >= _MATCH:
                raw_score = max(_REVIEW_FLOOR, min(raw_score, full_score))
            else:
                raw_score = min(raw_score, full_score)
        elif full_score >= _STRONG_MATCH:
            raw_score = max(raw_score, full_score)
        else:
            raw_score = min(raw_score, full_score)
    return raw_score


def _candidate_player_dict(candidate: PlayerCandidate) -> dict[str, object]:
    return {
        "canonical_name": candidate.canonical_name or "",
        "first_name": candidate.first_name,
        "last_name": candidate.last_name,
        "aliases": list(candidate.aliases),
    }


def _score_candidate_name(raw_name: str, candidate: PlayerCandidate) -> float:
    """Score *raw_name* against a provider-supplied PlayerCandidate.

    Adapts the PlayerCandidate to the dict shape expected by _score_name().
    """
    return _score_name(raw_name, _candidate_player_dict(candidate))



def _is_api_sports_reversed_surname_initial_match(
    context: IdentityContext,
    candidate: PlayerCandidate,
) -> bool:
    """Recognize API-Sports ``Surname F.`` records against full LiveStats names.

    This is intentionally strict: it requires a full LiveStats given name and
    surname, an exact normalized surname match, and an API-Sports last-name
    initial matching the first letter of the LiveStats given name. It does not
    use jersey, team, or season alone to establish identity.
    """
    if context.provider != "fiba_livestats" or candidate.provider != "api_sports":
        return False

    if not context.first_name or not context.last_name:
        return False
    if _is_initial_like(context.first_name) or _is_initial_like(context.last_name):
        return False

    if not candidate.external_player_id or not candidate.first_name or not candidate.last_name:
        return False
    if not _is_initial_like(candidate.last_name):
        return False

    source_given_tokens = _normalize_token_list(context.first_name)
    if not source_given_tokens or _is_initial_like(source_given_tokens[0]):
        return False

    source_surname = normalize_alias(_strip_trailing_name_suffix(context.last_name))
    provider_surname = normalize_alias(candidate.first_name)
    provider_given_initial = normalize_alias(candidate.last_name)

    if not source_surname or provider_surname != source_surname:
        return False
    if not provider_given_initial or provider_given_initial != source_given_tokens[0][0]:
        return False

    # The provider's canonical display name must agree with its structured
    # fields. If it does not, do not apply this provider-specific exception.
    structured_name = f"{candidate.first_name} {candidate.last_name}"
    if candidate.canonical_name and not _same_normalized_name_tokens(
        candidate.canonical_name, structured_name
    ):
        return False

    # A suffix present on only one side is missing identity evidence, not a
    # safe match. Explicitly conflicting suffixes are also rejected.
    source_full_name = f"{context.first_name} {context.last_name}"
    source_suffixes = {
        profile.get("suffix")
        for profile in _name_profiles(source_full_name)
        if profile.get("suffix")
    }
    candidate_suffixes = {
        profile.get("suffix")
        for profile in _name_profiles(candidate.canonical_name or structured_name)
        if profile.get("suffix")
    }
    if bool(source_suffixes) != bool(candidate_suffixes):
        return False
    if source_suffixes and not source_suffixes.intersection(candidate_suffixes):
        return False

    return True

def _score_candidate_with_context(
    context: IdentityContext,
    candidate: PlayerCandidate,
) -> float:
    """Score a provider candidate using name evidence plus parser context signals."""
    player = _candidate_player_dict(candidate)
    score = _score_context_name(context.raw_name, player, context)

    # Context refines a plausible name match; it must never promote a
    # different-name candidate into a match by itself.
    if score < 0.80:
        return score

    if context.jersey_number and candidate.jersey_number:
        if str(context.jersey_number).strip() == str(candidate.jersey_number).strip():
            score += 0.20
        else:
            score -= 0.25

    if context.position and candidate.position:
        if context.position == candidate.position:
            score += 0.02
        else:
            score -= 0.02

    # candidate.team_id / season_id are provider-native identifiers, while
    # context.team_id / season_id are ARC internal IDs. The provider roster has
    # already been scoped by its external mappings, so these namespaces must
    # never be compared directly here.

    return max(0.0, min(1.0, score))


def _split_display_name(raw_name: str) -> tuple[str | None, str | None]:
    """Return given name and surname, excluding a trailing generational suffix."""
    raw_name = raw_name.strip()
    if not raw_name:
        return None, None
    if "," in raw_name:
        left, right = [part.strip() for part in raw_name.split(",", 1)]
        left_tokens = left.split()
        right_tokens = right.split()
        if left_tokens and normalize_alias(left_tokens[-1]) in _NAME_SUFFIXES:
            left_tokens = left_tokens[:-1]
        if right_tokens and normalize_alias(right_tokens[-1]) in _NAME_SUFFIXES:
            right_tokens = right_tokens[:-1]
        return " ".join(right_tokens) or None, " ".join(left_tokens) or None

    tokens = raw_name.split()
    if tokens and normalize_alias(tokens[-1]) in _NAME_SUFFIXES:
        tokens = tokens[:-1]
    if len(tokens) == 1:
        return None, tokens[0]
    if len(tokens) < 1:
        return None, None
    return " ".join(tokens[:-1]), tokens[-1]


def _preferred_canonical_name(
    context: IdentityContext,
    fallback: str | None = None,
) -> str:
    if context.canonical_name_hint and _looks_like_full_name(context.canonical_name_hint):
        return context.canonical_name_hint
    if context.first_name and context.last_name:
        full_name = f"{context.first_name} {context.last_name}".strip()
        if _looks_like_full_name(full_name):
            return full_name
    if fallback and _looks_like_full_name(fallback):
        return fallback
    return context.raw_name


def _coerce_arc_player_id(value: object) -> int | str:
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return value  # type: ignore[return-value]


def _looks_like_full_name(value: str | None) -> bool:
    if value is None:
        return False
    cleaned = value.strip()
    if not cleaned or "." in cleaned:
        return False
    parts = cleaned.split()
    return len(parts) >= 2 and all(not _is_initial_like(part) for part in parts)


def _is_initial_like(value: str | None) -> bool:
    if value is None:
        return True
    stripped = value.strip()
    if not stripped:
        return True
    return bool(re.fullmatch(r"[A-Za-zÄÖÜÕŠŽäöüõšž]\.?,?", stripped))



def _strip_trailing_name_suffix(value: str | None) -> str | None:
    """Remove a generational suffix from a structured surname field."""
    if value is None:
        return None
    tokens = value.strip().split()
    if tokens and normalize_alias(tokens[-1]) in _NAME_SUFFIXES:
        tokens = tokens[:-1]
    return " ".join(tokens) or None


def _name_suffix_from_display(value: str | None) -> str | None:
    """Return a recognized generational suffix from either side of a comma name."""
    if not value:
        return None
    left, right = (value.split(",", 1) + [""])[:2] if "," in value else (value, "")
    for part in (left, right):
        tokens = part.strip().split()
        if tokens and normalize_alias(tokens[-1]) in _NAME_SUFFIXES:
            return tokens[-1]
    return None

def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _normalize_alias_sql(value: object) -> str:
    if value is None:
        return ""
    return normalize_alias(str(value))
