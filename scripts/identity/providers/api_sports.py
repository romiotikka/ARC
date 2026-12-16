
from __future__ import annotations

import http.client
import json
import os
from typing import Any
from urllib.parse import urlencode

from dotenv import load_dotenv

from ..exceptions import ProviderCoverageError, ProviderError
from ..models import PlayerCandidate, TeamInfo
from .base import IdentityProvider


class ApiSportsProvider(IdentityProvider):
    """Thin HTTP adapter over API-Sports basketball."""

    provider_name = "api_sports"

    _HOST = "v1.basketball.api-sports.io"
    _PLAYERS_ENDPOINT = "/players"
    _TEAMS_ENDPOINT = "/teams"
    _REQUEST_TIMEOUT = 30

    _POSITION_MAP: dict[str, str] = {
        "pg": "G", "sg": "G", "g": "G",
        "sf": "F", "pf": "F", "f": "F",
        "c": "C",
        "guard": "G", "point guard": "G", "shooting guard": "G",
        "forward": "F", "small forward": "F", "power forward": "F",
        "center": "C",
        "1": "G", "2": "G",
        "3": "F", "4": "F",
        "5": "C",
        "g-f": "G-F", "f-c": "F-C",
    }

    _POSITION_ORDER = ("G", "F", "C")

    def __init__(self) -> None:
        load_dotenv()
        api_key = os.getenv("API_SPORTS_KEY")

        if not api_key:
            raise ProviderError(
                "API_SPORTS_KEY is not set. Add it to your .env file."
            )

        self._api_key = api_key

    # ── Public interface ──────────────────────────────────────────────

    def search_players(self, search: str) -> tuple[PlayerCandidate, ...]:
        payload = self._get(self._PLAYERS_ENDPOINT, {"search": search})
        return self._parse_player_response(payload)

    def get_teams(
        self,
        external_league_id: str,
        external_season: str,
    ) -> tuple[TeamInfo, ...]:
        payload = self._get(
            self._TEAMS_ENDPOINT,
            {
                "league": external_league_id,
                "season": external_season,
            },
        )
        return self._parse_teams_response(payload)

    def get_season_roster(
        self,
        external_team_id: str,
        external_season: str,
    ) -> tuple[PlayerCandidate, ...]:
        payload = self._get(
            self._PLAYERS_ENDPOINT,
            {
                "team": external_team_id,
                "season": external_season,
            },
        )
        return self._parse_player_response(payload)

    # ── HTTP transport ────────────────────────────────────────────────

    def _get(
        self,
        endpoint: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        path = f"{endpoint}?{urlencode(params)}"
        conn = http.client.HTTPSConnection(
            self._HOST,
            timeout=self._REQUEST_TIMEOUT,
        )

        try:
            conn.request(
                "GET",
                path,
                headers={"x-apisports-key": self._api_key},
            )
            response = conn.getresponse()
            body = response.read()

        except OSError as exc:
            raise ProviderError(
                f"Network error contacting API-Sports: {exc}"
            ) from exc

        finally:
            conn.close()

        if response.status != 200:
            raise ProviderError(
                f"API-Sports returned HTTP {response.status} "
                f"for {endpoint}"
            )

        try:
            payload = json.loads(body)

        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ProviderError(
                f"API-Sports returned an invalid JSON body: {exc}"
            ) from exc

        if not isinstance(payload, dict):
            raise ProviderError(
                f"API-Sports returned an invalid response envelope "
                f"for {endpoint}: expected a JSON object"
            )

        self._validate_envelope(payload, endpoint)
        return payload

    def _validate_envelope(
        self,
        payload: dict[str, Any],
        endpoint: str,
    ) -> None:
        errors = payload.get("errors")

        if errors not in (None, {}, []):
            if isinstance(errors, dict) and any(
                key in errors for key in ("plan", "coverage")
            ):
                raise ProviderCoverageError(
                    f"API-Sports coverage unavailable for "
                    f"{endpoint}: {errors}"
                )

            raise ProviderError(
                f"API-Sports reported errors for {endpoint}: {errors}"
            )

        if "response" not in payload:
            raise ProviderError(
                f"API-Sports response for {endpoint} "
                "is missing the 'response' key"
            )

    # ── Player parsing ─────────────────────────────────────────────────

    def _parse_player_response(
        self,
        payload: dict[str, Any],
    ) -> tuple[PlayerCandidate, ...]:
        entries = payload.get("response", [])

        if not isinstance(entries, list):
            raise ProviderError(
                "API-Sports players 'response' is not a list"
            )

        candidates: list[PlayerCandidate] = []

        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise ProviderError(
                    f"API-Sports player entry at index {index} "
                    "is not an object"
                )

            candidates.append(self._player_to_candidate(entry))

        return tuple(candidates)

    def _player_to_candidate(
        self,
        entry: dict[str, Any],
    ) -> PlayerCandidate:
        player_id = entry.get("id")

        if player_id is None:
            raise ProviderError(
                f"API-Sports player entry is missing 'id': {entry!r}"
            )

        first_name = self._optional_text(entry.get("firstname"))
        last_name = self._optional_text(entry.get("lastname"))

        if not first_name and not last_name:
            first_name, last_name = self._parse_name_field(
                entry.get("name")
            )

        birth = entry.get("birth")

        if not isinstance(birth, dict):
            birth = {}

        birth_date = self._optional_text(birth.get("date"))
        leagues = entry.get("leagues")

        return PlayerCandidate(
            provider=self.provider_name,
            external_player_id=str(player_id),
            canonical_name=self._build_canonical_name(
                first_name,
                last_name,
            ),
            first_name=first_name,
            last_name=last_name,
            birth_date=birth_date,
            nationality=(
                self._optional_text(entry.get("nationality"))
                or self._optional_text(entry.get("country"))
            ),
            height_cm=self._parse_height(entry.get("height")),
            position=(
                self._extract_position(leagues)
                or self._normalize_position(entry.get("position"))
            ),
            jersey_number=(
                self._extract_jersey(leagues)
                or self._optional_text(entry.get("number"))
            ),
        )

    def _parse_name_field(
        self,
        raw_name: Any,
    ) -> tuple[str | None, str | None]:
        """Parse API-Sports compact Last First name field."""
        if not isinstance(raw_name, str):
            return None, None

        parts = raw_name.split()

        if len(parts) < 2:
            return None, raw_name.strip() or None

        return " ".join(parts[1:]), parts[0]

    @staticmethod
    def _optional_text(value: Any) -> str | None:
        if value is None:
            return None

        text = str(value).strip()
        return text or None

    # ── Team parsing ───────────────────────────────────────────────────

    def _parse_teams_response(
        self,
        payload: dict[str, Any],
    ) -> tuple[TeamInfo, ...]:
        entries = payload.get("response", [])

        if not isinstance(entries, list):
            raise ProviderError(
                "API-Sports teams 'response' is not a list"
            )

        teams: list[TeamInfo] = []

        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise ProviderError(
                    f"API-Sports team entry at index {index} "
                    "is not an object"
                )

            teams.append(self._team_to_info(entry))

        return tuple(teams)

    def _team_to_info(
        self,
        entry: dict[str, Any],
    ) -> TeamInfo:
        team_id = entry.get("id")

        if team_id is None:
            raise ProviderError(
                f"API-Sports team entry is missing 'id': {entry!r}"
            )

        try:
            normalized_team_id = int(team_id)

        except (TypeError, ValueError) as exc:
            raise ProviderError(
                f"API-Sports team entry has an invalid "
                f"'id': {team_id!r}"
            ) from exc

        return TeamInfo(
            team_id=normalized_team_id,
            name=self._optional_text(entry.get("name")) or "",
            code=self._optional_text(entry.get("code")),
            city=self._optional_text(entry.get("city")),
        )

    # ── Field extraction ───────────────────────────────────────────────

    def _build_canonical_name(
        self,
        first_name: str | None,
        last_name: str | None,
    ) -> str | None:
        parts = [
            part
            for part in (first_name, last_name)
            if part
        ]

        return " ".join(parts) if parts else None

    def _parse_height(self, height_obj: Any) -> int | None:
        if not isinstance(height_obj, dict):
            return None

        meters = height_obj.get("meters")

        if meters is None:
            return None

        try:
            return round(float(meters) * 100)

        except (ValueError, TypeError):
            return None

    def _extract_position(self, leagues: Any) -> str | None:
        """Return position only when all league entries agree.

        League-specific selection requires the resolver's league context.
        """
        if not isinstance(leagues, dict) or not leagues:
            return None

        positions = {
            self._normalize_position(league["pos"])
            for league in leagues.values()
            if isinstance(league, dict) and league.get("pos")
        }

        positions.discard(None)

        return (
            next(iter(positions))
            if len(positions) == 1
            else None
        )

    def _extract_jersey(self, leagues: Any) -> str | None:
        """Return jersey only when all league entries agree."""
        if not isinstance(leagues, dict) or not leagues:
            return None

        jerseys = {
            str(league["jersey"]).strip()
            for league in leagues.values()
            if (
                isinstance(league, dict)
                and league.get("jersey") is not None
                and str(league["jersey"]).strip()
            )
        }

        return (
            next(iter(jerseys))
            if len(jerseys) == 1
            else None
        )

    # ── Position normalization ────────────────────────────────────────

    def _normalize_position(self, raw: Any) -> str | None:
        if raw is None:
            return None

        key = str(raw).strip().lower()

        if not key:
            return None

        direct = self._POSITION_MAP.get(key)

        if direct is not None:
            return direct

        tokens = [
            token.strip()
            for token in key.replace("-", "/").split("/")
            if token.strip()
        ]

        if len(tokens) > 1:
            groups = {
                self._POSITION_MAP[token]
                for token in tokens
                if (
                    token in self._POSITION_MAP
                    and self._POSITION_MAP[token]
                    in self._POSITION_ORDER
                )
            }

            if groups:
                return self._combine_position_groups(groups)

        return None

    def _combine_position_groups(
        self,
        groups: set[str],
    ) -> str | None:
        ordered = sorted(
            groups & {"G", "F", "C"},
            key=lambda group: self._POSITION_ORDER.index(group),
        )

        candidate = "-".join(ordered)

        return (
            candidate
            if candidate in {"G", "F", "C", "G-F", "F-C"}
            else None
        )
