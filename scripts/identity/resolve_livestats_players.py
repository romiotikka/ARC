"""JSON bridge from the LiveStats Node importer to IdentityResolver.

The importer owns source parsing; the resolver owns matching policy. This
program builds a small in-memory working copy of the identity tables and the
player history the resolver reads, resolves every roster occurrence of one
game, enforces game-level invariants, and returns the proposed identity
changes. It never writes to the ARC database file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sqlite3
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
SCHEMA_PATH = ROOT_DIR / "database" / "schema.sql"

if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

try:  # Optional: only needed for provider API keys stored in .env.
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - dependency is listed in requirements.txt
    load_dotenv = None
if load_dotenv is not None:
    load_dotenv(ROOT_DIR / ".env")

from scripts.identity.exceptions import ManualReviewRequired, ProviderError
from scripts.identity.models import IdentityContext
from scripts.identity.overrides import Scope, scope_player_ids
from scripts.identity.providers import ApiSportsProvider, BasketProvider, BnxtProvider
from scripts.identity.providers.roster_cache import RosterCache
from scripts.identity.resolver import IdentityResolver
from scripts.identity.utils import normalize_position, source_name_key


_LOGGER = logging.getLogger(__name__)

_API_SPORTS_MAPPINGS_PATH = (
    Path(__file__).with_name("providers")
    / "api_sports_mappings.json"
)

_BASKET_MAPPINGS_PATH = (
    Path(__file__).with_name("providers")
    / "basket_mappings.json"
)


# Tables whose rows the resolver may change. Must match identityChangeTables /
# identityStateSha256 in import_livestats_games.mjs and _IDENTITY_CHANGE_TABLES
# in lineup_reconstructor.py.
_IDENTITY_TABLES = {
    "players": ("player_id",),
    "player_aliases": ("alias_id",),
    "player_external_ids": (
        "player_id",
        "provider",
        "external_player_id",
    ),
    "identity_overrides": ("override_id",),
    "team_external_ids": ("team_id", "provider", "external_team_id"),
    "season_external_ids": ("season_id", "provider"),
    "league_external_ids": ("league_id", "provider"),
}

# Reference and history tables the resolver reads; only these columns are
# copied. A reprocessed game keeps its own history as evidence, so repeated
# imports are stable; deliberate changes go through identity_overrides, which
# are applied before the resolver.
_WORKING_COPY = {
    "leagues": "*",
    "seasons": "*",
    "teams": "*",
    "team_aliases": "*",
    "players": "*",
    "player_aliases": "*",
    "player_external_ids": "*",
    "identity_overrides": "*",
    "team_external_ids": "*",
    "season_external_ids": "*",
    "league_external_ids": "*",
    "games": "game_id, league_id, season_id, game_date, status",
    # minutes: the resolver's concurrent-team safeguard ignores rows without minutes
    # (listed, did not play); without this column it never fired.
    "player_games": (
        "player_game_id, game_id, player_id, team_id, provider_team_id, "
        "player_name, team_name, shirt_number, position, minutes, source_player_occurrence_id"
    ),
    "source_player_occurrences": (
        "player_occurrence_id, normalization_id, team_occurrence_id, "
        "identity_occurrence_key, source_ordinal, original_name, first_name, last_name"
    ),
}

_CASCADE_REASON = (
    "Player creation was withheld because another occurrence in this "
    "decision set requires review."
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", required=True)
    return parser.parse_args()


def open_working_copy(source_path: Path) -> sqlite3.Connection:
    """Build the resolver's in-memory working copy from the ARC database."""
    connection = sqlite3.connect("file:arc_identity_working_copy?mode=memory", uri=True)
    connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    # schema.sql turns foreign keys on; the partial copy is loaded without them.
    connection.execute("PRAGMA foreign_keys = OFF")
    # The working copy holds partial history only; source-consistency
    # triggers would reject it and are enforced by the real database anyway.
    for (trigger,) in connection.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
        connection.execute(f'DROP TRIGGER "{trigger}"')
    connection.execute(
        "ATTACH DATABASE ? AS src",
        (f"{source_path.as_uri()}?mode=ro",),
    )
    try:
        for table, columns in _WORKING_COPY.items():
            exists = connection.execute(
                "SELECT 1 FROM src.sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchall()  # fetchall: an unfinished cursor would keep src locked
            if not exists:
                continue
            if columns == "*":
                source_columns = [row[1] for row in connection.execute(f'PRAGMA src.table_info("{table}")')]
                target_columns = {row[1] for row in connection.execute(f'PRAGMA main.table_info("{table}")')}
                selected = ", ".join(f'"{c}"' for c in source_columns if c in target_columns)
            else:
                selected = columns
            connection.execute(
                f'INSERT INTO main."{table}" ({selected}) SELECT {selected} FROM src."{table}"'
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.execute("DETACH DATABASE src")
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def main() -> int:
    logging.basicConfig(
        level=os.getenv("ARC_IDENTITY_LOG_LEVEL", "INFO").upper(),
        format="%(levelname)s %(name)s: %(message)s",
    )
    args = parse_args()
    payload = json.load(sys.stdin.buffer)
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object as input")
    occurrences = payload.get("occurrences")
    if not isinstance(occurrences, list):
        raise ValueError("Expected an object with an 'occurrences' list")
    _validate_occurrences(occurrences)

    source_path = Path(args.database).resolve()
    if not source_path.is_file():
        raise ValueError(f"Database file does not exist: {source_path}")

    connection = open_working_copy(source_path)
    try:
        connection.row_factory = sqlite3.Row
        _seed_additional_teams(connection, payload.get("additional_teams", []))
        before_identity = _snapshot_identity_tables(connection)
        basket_config = _load_basket_mapping_configuration()
        league_provider_config = _load_league_provider_configuration()
        resolver = IdentityResolver(
            connection,
            providers=_configured_providers(),
            roster_cache=RosterCache(),
            provider_priority_by_league={
                **_provider_priorities(basket_config),
                **_league_provider_priorities(league_provider_config),
            },
            signal_required_leagues=_signal_required_leagues(),
        )
        _apply_configured_api_sports_mappings(resolver, occurrences)
        _apply_configured_basket_mappings(resolver, occurrences, basket_config)
        _apply_league_provider_mappings(resolver, occurrences, league_provider_config)

        resolved: dict[str, dict[str, object]] = {}
        reviews: list[dict[str, object]] = []
        for occurrence in occurrences:
            context = _build_identity_context(occurrence)
            key = occurrence["key"]
            try:
                override = _apply_identity_override(connection, resolver, context, occurrence)
                if override is not None:
                    resolved[key] = override
                    continue
                result = resolver.resolve(context)
            except ManualReviewRequired as exc:
                reviews.append(_review_record(occurrence, context, exc, resolver))
                continue
            if result.player_id is None:
                raise ManualReviewRequired(f"No ARC player_id returned for {key!r}")
            resolved[key] = {
                "player_id": result.player_id,
                "status": result.status.value,
                "confidence": result.confidence,
            }

        _review_duplicate_players(resolved, reviews, occurrences)

        identity_changes: dict[str, list[dict[str, object]]] = {}
        if reviews:
            _withhold_new_players(resolved, reviews, occurrences, before_identity)
        else:
            identity_changes = _identity_table_changes(
                before_identity, _snapshot_identity_tables(connection),
            )
    finally:
        connection.close()

    base_json = json.dumps(before_identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    json.dump(
        {
            "resolved": resolved,
            "reviews": reviews,
            "identity_changes": identity_changes,
            "identity_base_sha256": hashlib.sha256(base_json.encode("utf-8")).hexdigest(),
        },
        sys.stdout,
        ensure_ascii=False,
    )
    return 0


def _load_league_provider_configuration() -> dict[str, object]:
    """config/identity_providers.json: league-scoped provider mappings
    (generated by scripts/identity/build_league_provider_mappings.mjs)."""
    path = Path(os.getenv("ARC_IDENTITY_PROVIDERS_CONFIG") or ROOT_DIR / "config" / "identity_providers.json")
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from exc
    leagues = config.get("leagues", {}) if isinstance(config, dict) else {}
    if not isinstance(leagues, dict):
        raise ValueError(f"{path}: leagues must be an object")
    return leagues


def _league_provider_priorities(config: dict[str, object]) -> dict[int, tuple[str, ...]]:
    priorities: dict[int, tuple[str, ...]] = {}
    for league_id, entry in config.items():
        order = entry.get("provider_order") if isinstance(entry, dict) else None
        if isinstance(order, list) and all(isinstance(name, str) for name in order):
            priorities[int(league_id)] = tuple(order)
    return priorities


def _apply_league_provider_mappings(
    resolver: IdentityResolver,
    occurrences: list[dict[str, object]],
    config: dict[str, object],
) -> None:
    """Register league-scoped roster mappings: (provider, league, season, team)
    -> (external league, external season, external team). Teams are looked up
    by the occurrence's stable club code (config/teams.json), then by its
    LiveStats code; "by_code" passes the club code to the provider."""
    for occurrence in occurrences:
        league_id = _required_int(occurrence.get("league_id"), "league_id")
        entry = config.get(str(league_id))
        if not isinstance(entry, dict):
            continue
        season_id = _required_int(occurrence.get("season_id"), "season_id")
        team_id = _required_int(occurrence.get("team_id"), "team_id")
        codes = [
            code for code in (
                _optional_text(occurrence.get("team_scope_code")),
                _optional_text(occurrence.get("provider_team_external_id")),
            ) if code
        ]
        for provider_name, mapping in entry.items():
            if provider_name == "provider_order" or not isinstance(mapping, dict):
                continue
            external_league = mapping.get("league")
            external_season = (mapping.get("seasons") or {}).get(str(season_id))
            teams = mapping.get("teams")
            external_team = None
            if teams == "by_code":
                external_team = codes[0] if codes else None
            elif isinstance(teams, dict):
                season_teams = teams.get(str(season_id), {})
                if isinstance(season_teams, dict):
                    external_team = next(
                        (
                            str(season_teams[key])
                            for code in codes
                            for key in season_teams
                            if key.strip().casefold() == code.strip().casefold()
                        ),
                        None,
                    )
            if external_league and external_season and external_team:
                resolver.configure_provider_roster_mapping(
                    provider_name, league_id, season_id, team_id,
                    str(external_league), str(external_season), str(external_team),
                )


def _signal_required_leagues() -> tuple[int, ...]:
    """Leagues configured with the stricter cross-season identity policy."""
    path = Path(os.getenv("ARC_LEAGUES_CONFIG") or ROOT_DIR / "config" / "leagues.json")
    try:
        leagues = json.loads(path.read_text(encoding="utf-8")).get("leagues", [])
    except FileNotFoundError:
        return ()
    return tuple(
        int(league["league_id"]) for league in leagues
        if league.get("identity_require_cross_season_signal") is True
    )


def _review_record(
    occurrence: dict[str, object],
    context: IdentityContext | None,
    exc: ManualReviewRequired | None = None,
    resolver: IdentityResolver | None = None,
    *,
    reason: str | None = None,
    reason_code: str | None = None,
) -> dict[str, object]:
    details = exc.details if exc is not None else {}
    candidates = details.get("candidate_players")
    if candidates is None and resolver is not None and context is not None:
        candidates = _candidate_details(resolver, context)
    return {
        "key": occurrence["key"],
        "game_id": occurrence.get("game_id"),
        "league_id": occurrence.get("league_id"),
        "season_id": occurrence.get("season_id"),
        "team_id": occurrence.get("team_id"),
        "team_code": occurrence.get("team_scope_code") or occurrence.get("provider_team_external_id"),
        "raw_name": occurrence.get("raw_name"),
        "canonical_name_hint": occurrence.get("canonical_name_hint"),
        "first_name": occurrence.get("first_name"),
        "last_name": occurrence.get("last_name"),
        "source_name_key": _occurrence_name_key(occurrence),
        "jersey_number": occurrence.get("jersey_number"),
        "position": occurrence.get("position"),
        "provider": occurrence.get("provider") or "fiba_livestats",
        "external_player_id": occurrence.get("external_player_id"),
        "resolver_status": "review",
        "confidence": None,
        "candidate_players": candidates or [],
        "candidate_information": details.get("candidate_information", []),
        "reason": reason if reason is not None else str(exc),
        "reason_code": reason_code or (exc.reason_code if exc is not None else "review"),
    }


def _review_duplicate_players(
    resolved: dict[str, dict[str, object]],
    reviews: list[dict[str, object]],
    occurrences: list[dict[str, object]],
) -> None:
    """One real person appears at most once per game (both rosters)."""
    by_player: dict[str, list[str]] = {}
    for key, result in resolved.items():
        by_player.setdefault(str(result["player_id"]), []).append(key)
    occurrence_by_key = {item["key"]: item for item in occurrences}
    for player_id, keys in by_player.items():
        if len(keys) < 2:
            continue
        names = ", ".join(str(occurrence_by_key[key].get("raw_name")) for key in keys)
        for key in keys:
            del resolved[key]
            reviews.append(_review_record(
                occurrence_by_key[key], None,
                reason=(
                    f"Occurrences {names} in one game all resolved to ARC player {player_id}; "
                    "one person cannot appear twice in a game."
                ),
                reason_code="duplicate_in_game",
            ) | {"candidate_players": [{"player_id": _coerce_id(player_id)}]})


def _withhold_new_players(
    resolved: dict[str, dict[str, object]],
    reviews: list[dict[str, object]],
    occurrences: list[dict[str, object]],
    before_identity: dict[str, list[dict[str, object]]],
) -> None:
    """A decision set containing a review must not introduce new players."""
    known_player_ids = {str(row["player_id"]) for row in before_identity["players"]}
    occurrence_by_key = {item["key"]: item for item in occurrences}
    for key, result in list(resolved.items()):
        if str(result.get("player_id")) in known_player_ids:
            continue
        reviews.append(_review_record(
            occurrence_by_key[key], None,
            reason=_CASCADE_REASON,
            reason_code="withheld_cascade",
        ))
        del resolved[key]


def _coerce_id(value: object) -> object:
    try:
        return int(str(value))
    except ValueError:
        return value


def _occurrence_name_key(occurrence: dict[str, object]) -> str:
    return source_name_key(
        _optional_text(occurrence.get("raw_name")),
        _optional_text(occurrence.get("first_name")),
        _optional_text(occurrence.get("last_name")),
        _optional_text(occurrence.get("canonical_name_hint")),
    )


def _apply_identity_override(
    connection: sqlite3.Connection,
    resolver: IdentityResolver,
    context: IdentityContext,
    occurrence: dict[str, object],
) -> dict[str, object] | None:
    """Apply a rare, scoped human decision for this player-team-season scope."""
    team_code = _optional_text(occurrence.get("team_scope_code") or occurrence.get("provider_team_external_id"))
    if not team_code:
        return None
    name_key = _occurrence_name_key(occurrence)
    row = connection.execute(
        """
        SELECT * FROM identity_overrides
        WHERE provider = ? AND league_id = ? AND season_id = ?
          AND lower(team_code) = lower(?) AND source_name_key = ?
          AND (jersey_number IS NULL OR TRIM(jersey_number) = TRIM(COALESCE(?, '')))
        ORDER BY jersey_number IS NULL, created_at DESC
        LIMIT 1
        """,
        (context.provider, context.league_id, context.season_id, team_code, name_key, context.jersey_number),
    ).fetchone()
    if row is None:
        return None
    if row["decision"] == "same_as":
        targets = scope_player_ids(connection, Scope(
            int(row["target_league_id"]), int(row["target_season_id"]),
            str(row["target_team_code"]), str(row["target_name_key"]), row["target_jersey_number"],
        ))
        if len(targets) != 1:
            raise ManualReviewRequired(
                f"Identity override {row['override_id']} points to "
                f"{row['target_team_code']}/{row['target_season_id']}/{row['target_name_key']}, "
                f"which matches {len(targets)} ARC players (expected exactly 1).",
                reason_code="override_target_missing" if not targets else "override_target_ambiguous",
            )
        player_id = next(iter(targets))
    else:
        # 'new_player': this scope is its own person. Reuse the person created
        # for the same scope in an earlier game; otherwise create one.
        own = {
            player_id
            for player_id in scope_player_ids(connection, Scope(
                context.league_id, context.season_id, team_code, name_key, row["jersey_number"],
            ))
            # A player who also appears outside this scope is somebody else
            # (typically the candidate this decision separates us from).
            if not connection.execute(
                """SELECT 1 FROM player_games pg JOIN games g ON g.game_id = pg.game_id
                   WHERE pg.player_id = ? AND NOT (g.league_id = ? AND g.season_id = ?
                         AND lower(trim(pg.provider_team_id)) = lower(trim(?)))
                   LIMIT 1""",
                (player_id, context.league_id, context.season_id, team_code),
            ).fetchall()
        }
        if len(own) > 1:
            raise ManualReviewRequired(
                f"Identity override {row['override_id']} scope already maps to {sorted(own)}.",
                reason_code="override_target_ambiguous",
            )
        player_id = next(iter(own)) if own else resolver.create_player_for_context(context)
    if context.external_player_id:
        mapped = resolver.resolve_by_external_id(context.provider, context.external_player_id)
        if mapped is not None and int(mapped) != int(player_id):
            raise ManualReviewRequired(
                f"Identity override {row['override_id']} selects ARC player {player_id}, but provider ID "
                f"{context.external_player_id!r} is already mapped to {mapped}.",
                reason_code="external_id_conflict",
            )
    return {"player_id": player_id, "status": "manual_match", "confidence": 1.0}


def _validate_occurrences(occurrences: list[object]) -> None:
    """Validate occurrence structure before opening the database."""
    seen_keys: set[str] = set()
    for index, occurrence in enumerate(occurrences):
        if not isinstance(occurrence, dict):
            raise ValueError(f"Occurrence at index {index} must be an object")
        key = occurrence.get("key")
        raw_name = occurrence.get("raw_name")
        if (
            not isinstance(key, str) or not key.strip()
            or not isinstance(raw_name, str) or not raw_name.strip()
        ):
            raise ValueError(f"Occurrence at index {index} requires non-empty string key and raw_name")
        if key in seen_keys:
            raise ValueError(f"Duplicate occurrence key: {key!r}")
        seen_keys.add(key)
        for field in ("team_id", "season_id", "league_id"):
            _required_int(occurrence.get(field), field)
        ambiguous = occurrence.get("ambiguous_source_name_group")
        if ambiguous is not None and not isinstance(ambiguous, bool):
            raise ValueError("ambiguous_source_name_group must be a boolean")


def _build_identity_context(occurrence: dict[str, object]) -> IdentityContext:
    return IdentityContext(
        raw_name=str(occurrence["raw_name"]),
        team_id=_required_int(occurrence.get("team_id"), "team_id"),
        season_id=_required_int(occurrence.get("season_id"), "season_id"),
        league_id=_required_int(occurrence.get("league_id"), "league_id"),
        jersey_number=_optional_text(occurrence.get("jersey_number")),
        game_id=_optional_text(occurrence.get("game_id")),
        provider=_optional_text(occurrence.get("provider")) or "fiba_livestats",
        external_player_id=_optional_text(occurrence.get("external_player_id")),
        canonical_name_hint=_optional_text(occurrence.get("canonical_name_hint")),
        first_name=_optional_text(occurrence.get("first_name")),
        last_name=_optional_text(occurrence.get("last_name")),
        position=normalize_position(_optional_text(occurrence.get("position"))),
        ambiguous_source_name_group=occurrence.get("ambiguous_source_name_group") is True,
        photo_key=_optional_text(occurrence.get("photo_key")),
    )


def _seed_additional_teams(
    connection: sqlite3.Connection,
    teams: object,
) -> None:
    if not isinstance(teams, list):
        raise ValueError("additional_teams must be a list")

    for team in teams:
        if not isinstance(team, dict):
            raise ValueError(
                "Each additional team must be an object"
            )

        team_id = _required_int(
            team.get("team_id"),
            "team_id",
        )

        name = _optional_text(
            team.get("canonical_name")
        )

        if not name:
            raise ValueError(
                "Each additional team requires a canonical_name"
            )

        connection.execute(
            """
            INSERT OR IGNORE INTO teams
                (team_id, canonical_name)
            VALUES (?, ?)
            """,
            (team_id, name),
        )


def _snapshot_identity_tables(
    connection: sqlite3.Connection,
) -> dict[str, list[dict[str, object]]]:
    snapshot: dict[str, list[dict[str, object]]] = {}

    for table in _IDENTITY_TABLES:
        columns = [
            row["name"]
            for row in connection.execute(
                f'PRAGMA table_info("{table}")'
            )
        ]

        if not columns:
            raise ValueError(
                f"Identity table {table!r} is missing "
                "from database schema"
            )

        rows = [
            dict(row)
            for row in connection.execute(
                f'SELECT * FROM "{table}" ORDER BY 1'
            )
        ]

        snapshot[table] = sorted(
            rows,
            key=lambda row: json.dumps(
                row,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ),
        )

    return snapshot


def _identity_table_changes(
    before: dict[str, list[dict[str, object]]],
    after: dict[str, list[dict[str, object]]],
) -> dict[str, list[dict[str, object]]]:
    changes: dict[str, list[dict[str, object]]] = {}

    for table, primary_key in _IDENTITY_TABLES.items():
        old_rows = {
            tuple(row[column] for column in primary_key): row
            for row in before[table]
        }

        changed = []

        for row in after[table]:
            key = tuple(
                row[column]
                for column in primary_key
            )

            if old_rows.get(key) != row:
                changed.append(row)

        changes[table] = changed

    return changes


def _optional_text(value: object) -> str | None:
    if value is None:
        return None

    value = str(value).strip()
    return value or None


def _required_int(
    value: object,
    field: str,
) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(
            f"Each occurrence requires integer {field}"
        )

    return value


def _configured_providers() -> tuple[object, ...]:
    configured = os.getenv(
        "ARC_IDENTITY_PROVIDERS",
        "api_sports,basket,bnxt",
    )

    providers = []

    constructors = {
        "api_sports": ApiSportsProvider,
        "basket": BasketProvider,
        "bnxt": BnxtProvider,
    }

    for provider_name in (
        name.strip().lower()
        for name in configured.split(",")
    ):
        if not provider_name:
            continue

        constructor = constructors.get(provider_name)

        if constructor is None:
            _LOGGER.warning(
                "Unknown identity provider ignored: %s",
                provider_name,
            )
            continue

        try:
            providers.append(constructor())

        except ProviderError as exc:
            _LOGGER.warning(
                "Identity provider %s disabled: %s",
                provider_name,
                exc,
            )

    return tuple(providers)


def _apply_configured_api_sports_mappings(
    resolver: IdentityResolver,
    occurrences: list[dict[str, object]],
) -> None:
    """Apply explicitly configured API-Sports mappings."""
    config = _load_api_sports_mapping_configuration()

    if config is None:
        return

    if not isinstance(config, dict):
        raise ValueError(
            "API-Sports mapping configuration must be a JSON object"
        )

    league_mappings = _mapping_section(
        config,
        "leagues",
    )

    season_mappings = _mapping_section(
        config,
        "seasons",
    )

    applied_leagues: set[tuple[int, str]] = set()
    applied_seasons: set[tuple[int, str]] = set()
    applied_teams: set[tuple[int, str]] = set()

    for occurrence in occurrences:
        league_id = _required_int(
            occurrence.get("league_id"),
            "league_id",
        )

        season_id = _required_int(
            occurrence.get("season_id"),
            "season_id",
        )

        team_id = _required_int(
            occurrence.get("team_id"),
            "team_id",
        )

        team_mappings = _team_mapping_section(
            config,
            league_id,
        )

        external_league_id = league_mappings.get(
            str(league_id)
        )

        if external_league_id:
            mapping = (league_id, external_league_id)

            if mapping not in applied_leagues:
                resolver.store_league_external_id(
                    league_id,
                    "api_sports",
                    external_league_id,
                )
                applied_leagues.add(mapping)

        external_season_id = season_mappings.get(
            str(season_id)
        )

        if external_season_id:
            mapping = (season_id, external_season_id)

            if mapping not in applied_seasons:
                resolver.store_season_external_id(
                    season_id,
                    "api_sports",
                    external_season_id,
                )
                applied_seasons.add(mapping)

        source_team_id = _optional_text(
            occurrence.get("provider_team_external_id")
        )

        external_team_id = _lookup_team_mapping(
            team_mappings,
            source_team_id,
        )

        if not external_team_id:
            external_team_id = team_mappings.get(
                str(team_id)
            )

        if external_team_id:
            mapping = (team_id, external_team_id)

            if mapping not in applied_teams:
                applied_teams.add(mapping)
                try:
                    resolver.store_team_external_id(
                        team_id,
                        "api_sports",
                        external_team_id,
                    )
                except (ManualReviewRequired, ProviderError, ValueError) as exc:
                    # The configured LiveStats code (e.g. KEI) is shared by two
                    # clubs over time; the API-Sports team already belongs to
                    # the other one. Skip this provider for this team rather
                    # than failing the game.
                    _LOGGER.warning(
                        "Skipping API-Sports team %s for ARC team %s: %s",
                        external_team_id, team_id, exc,
                    )


def _team_mapping_section(
    config: dict[str, object],
    league_id: int,
) -> dict[str, str]:
    section = config.get("teams", {})

    if not isinstance(section, dict):
        raise ValueError(
            "API-Sports teams mapping must be a JSON object"
        )

    league_section = section.get(str(league_id))

    has_league_scopes = any(
        isinstance(value, dict)
        for value in section.values()
    )

    if isinstance(league_section, dict):
        return _mapping_section(
            {"teams": league_section},
            "teams",
        )

    if has_league_scopes:
        if league_section is not None:
            raise ValueError(
                f"API-Sports teams mapping for league "
                f"{league_id} must be an object"
            )

        return {}

    return _mapping_section(config, "teams")


def _load_api_sports_mapping_configuration(
) -> dict[str, object] | None:
    if "ARC_API_SPORTS_MAPPINGS" in os.environ:
        raw_config = os.getenv(
            "ARC_API_SPORTS_MAPPINGS",
            "",
        ).strip()

        if not raw_config:
            return None

        try:
            config = json.loads(raw_config)

        except json.JSONDecodeError as exc:
            raise ValueError(
                f"ARC_API_SPORTS_MAPPINGS is not valid JSON: {exc}"
            ) from exc

        if not isinstance(config, dict):
            raise ValueError(
                "ARC_API_SPORTS_MAPPINGS must be a JSON object"
            )

        return config

    try:
        with _API_SPORTS_MAPPINGS_PATH.open(
            encoding="utf-8"
        ) as handle:
            config = json.load(handle)

    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"Could not load API-Sports mappings from "
            f"{_API_SPORTS_MAPPINGS_PATH}: {exc}"
        ) from exc

    if not isinstance(config, dict):
        raise ValueError(
            f"{_API_SPORTS_MAPPINGS_PATH} "
            "must contain a JSON object"
        )

    return config


def _mapping_section(
    config: dict[str, object],
    name: str,
) -> dict[str, str]:
    section = config.get(name, {})

    if not isinstance(section, dict):
        raise ValueError(
            f"Mapping section {name!r} must be a JSON object"
        )

    mappings: dict[str, str] = {}

    for source_id, external_id in section.items():
        if (
            not isinstance(source_id, (str, int))
            or isinstance(source_id, bool)
        ):
            raise ValueError(
                f"Invalid key in mapping section {name!r}"
            )

        if (
            not isinstance(external_id, (str, int))
            or isinstance(external_id, bool)
        ):
            raise ValueError(
                f"Invalid provider ID in mapping section {name!r}"
            )

        normalized_external_id = _optional_text(external_id)

        if not normalized_external_id:
            raise ValueError(
                f"Empty provider ID in mapping section {name!r}"
            )

        mappings[str(source_id)] = normalized_external_id

    return mappings


def _load_basket_mapping_configuration(
) -> dict[str, object]:
    try:
        with _BASKET_MAPPINGS_PATH.open(
            encoding="utf-8"
        ) as handle:
            config = json.load(handle)

    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"Could not load Basket.ee mappings from "
            f"{_BASKET_MAPPINGS_PATH}: {exc}"
        ) from exc

    if not isinstance(config, dict):
        raise ValueError(
            f"{_BASKET_MAPPINGS_PATH} "
            "must contain a JSON object"
        )

    return config


def _provider_priorities(
    config: dict[str, object],
) -> dict[int, tuple[str, ...]]:
    raw_priorities = config.get(
        "provider_order_by_arc_league",
        {},
    )

    if not isinstance(raw_priorities, dict):
        raise ValueError(
            "Basket provider_order_by_arc_league "
            "must be a JSON object"
        )

    priorities: dict[int, tuple[str, ...]] = {}

    for league_id, order in raw_priorities.items():
        if (
            not isinstance(order, list)
            or not all(isinstance(name, str) for name in order)
        ):
            raise ValueError(
                f"Provider order for ARC league {league_id} "
                "must be a string array"
            )

        try:
            normalized_league_id = int(league_id)

        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Invalid ARC league ID in provider priorities: "
                f"{league_id!r}"
            ) from exc

        priorities[normalized_league_id] = tuple(
            order
        )

    return priorities


def _apply_configured_basket_mappings(
    resolver: IdentityResolver,
    occurrences: list[dict[str, object]],
    config: dict[str, object],
) -> None:
    league_scopes = _mapping_section(
        config,
        "league_scopes",
    )

    season_mappings = _mapping_section(
        config,
        "seasons",
    )

    team_sections = config.get("teams", {})

    if not isinstance(team_sections, dict):
        raise ValueError(
            "Basket teams mappings must be a JSON object"
        )

    for occurrence in occurrences:
        league_id = _required_int(
            occurrence.get("league_id"),
            "league_id",
        )

        season_id = _required_int(
            occurrence.get("season_id"),
            "season_id",
        )

        team_id = _required_int(
            occurrence.get("team_id"),
            "team_id",
        )

        source_team_id = _optional_text(
            occurrence.get("provider_team_external_id")
        )

        season_mappings_for_league = team_sections.get(
            str(season_id),
            {},
        )

        if not isinstance(season_mappings_for_league, dict):
            raise ValueError(
                f"Basket team mappings for ARC season "
                f"{season_id} must be an object"
            )

        normalized_team_mappings = _mapping_section(
            {"teams": season_mappings_for_league},
            "teams",
        )

        external_team_id = _lookup_team_mapping(
            normalized_team_mappings,
            source_team_id,
        )

        external_season_id = season_mappings.get(
            str(season_id)
        )

        external_league_id = league_scopes.get(
            str(league_id)
        )

        if (
            external_team_id
            and external_season_id
            and external_league_id
        ):
            resolver.configure_provider_roster_mapping(
                "basket",
                league_id,
                season_id,
                team_id,
                external_league_id,
                external_season_id,
                external_team_id,
            )


def _lookup_team_mapping(
    mappings: dict[str, str],
    source_team_id: str | None,
) -> str | None:
    if source_team_id is None:
        return None

    normalized = source_team_id.strip().casefold()

    return next(
        (
            external_id
            for source_id, external_id in mappings.items()
            if source_id.strip().casefold() == normalized
        ),
        None,
    )


def _candidate_details(
    resolver: IdentityResolver,
    context: IdentityContext,
) -> list[dict[str, object]]:
    candidates = resolver._search_candidates(
        context.raw_name,
        context,
    )

    return [
        {
            "player_id": candidate["player_id"],
            "canonical_name": candidate["canonical_name"],
            "first_name": candidate["first_name"],
            "last_name": candidate["last_name"],
            "position": candidate["position"],
            "identity_status": candidate["identity_status"],
            "confidence": candidate["_score"],
        }
        for candidate in candidates
    ]


if __name__ == "__main__":
    try:
        raise SystemExit(main())

    except (
        ManualReviewRequired,
        ProviderError,
        ValueError,
        sqlite3.Error,
    ) as exc:
        if os.getenv("ARC_IDENTITY_LOG_LEVEL", "").upper() == "DEBUG":
            import traceback
            traceback.print_exc()
        print(
            f"Identity resolution failed: {exc}",
            file=sys.stderr,
        )
        raise SystemExit(2)
