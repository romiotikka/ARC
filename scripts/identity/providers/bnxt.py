"""BNXT League roster provider (bnxt.sportpress.info, the bnxtleague.com backend).

external_season: the Sportpress competition id of a season (2026-27 = 25).
external_team_id: the club's code (Sportpress short_name, e.g. "LIM"), which
is also its code in config/teams.json; a numeric competition_team id works too.
A club can have several competition teams in a season (regular season and
playoff entries); their rosters are merged.
"""

from __future__ import annotations

import json
import os
import urllib.request
from urllib.error import HTTPError, URLError

from ..exceptions import ProviderCoverageError, ProviderError
from ..models import PlayerCandidate
from .base import IdentityProvider

_API = "https://bnxt.sportpress.info/api/v1"
# Public key shipped in the bnxtleague.com web app bundle.
_DEFAULT_KEY = "BWSyE7sgg9QAurh2JX9cpjzjGc652BWLuNUS"

_POSITIONS = {
    "point_guard": "G",
    "shooting_guard": "G",
    "guard": "G",
    "small_forward": "F",
    "power_forward": "F",
    "forward": "F",
    "center": "C",
}


class BnxtProvider(IdentityProvider):
    provider_name = "bnxt"

    def __init__(self, timeout: float = 30.0) -> None:
        self._timeout = timeout
        self._key = os.getenv("BNXT_API_KEY", _DEFAULT_KEY)
        self._teams_by_competition: dict[str, list[dict]] = {}

    def _get(self, path: str) -> object:
        separator = "&" if "?" in path else "?"
        request = urllib.request.Request(
            f"{_API}/{path}{separator}lang=en",
            headers={
                "User-Agent": "Mozilla/5.0 (ARC basketball identity provider)",
                "Accept": "application/json",
                "X-Authorization": self._key,
                "Origin": "https://www.bnxtleague.com",
                "Referer": "https://www.bnxtleague.com/",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                return json.loads(response.read().decode("utf-8")).get("data")
        except (HTTPError, URLError, TimeoutError, ValueError) as exc:
            raise ProviderError(f"BNXT API request failed for {path}: {exc}") from exc

    def _competition_teams(self, competition_id: str) -> list[dict]:
        if competition_id not in self._teams_by_competition:
            data = self._get(f"competition-team/all?competition_id={competition_id}")
            self._teams_by_competition[competition_id] = list(data or [])
        return self._teams_by_competition[competition_id]

    def get_season_roster(
        self, external_team_id: str, external_season: str
    ) -> tuple[PlayerCandidate, ...]:
        team_key = str(external_team_id or "").strip()
        competition_id = str(external_season or "").strip()
        if not team_key or not competition_id:
            raise ProviderError("BNXT roster needs a team code and a competition id")

        teams = [
            team
            for team in self._competition_teams(competition_id)
            if str(team.get("id")) == team_key
            or str(team.get("short_name") or "").upper() == team_key.upper()
        ]
        if not teams:
            raise ProviderCoverageError(
                f"BNXT competition {competition_id} has no team {team_key}"
            )

        candidates: dict[str, PlayerCandidate] = {}
        for team in teams:
            for entry in self._get(f"roster/team-players/{team['id']}") or []:
                player = entry.get("player") or {}
                player_id = player.get("id")
                if player_id is None:
                    continue
                first = (player.get("first_name") or "").strip() or None
                last = (player.get("last_name") or "").strip() or None
                position = (entry.get("player_position") or {}).get("name")
                height = entry.get("height")
                candidates[str(player_id)] = PlayerCandidate(
                    provider=self.provider_name,
                    external_player_id=str(player_id),
                    canonical_name=" ".join(part for part in (first, last) if part) or None,
                    first_name=first,
                    last_name=last,
                    team_id=team_key,
                    jersey_number=(str(entry.get("jersey")).strip() or None) if entry.get("jersey") not in (None, "") else None,
                    birth_date=player.get("birthdate") or None,
                    height_cm=int(height) if isinstance(height, (int, float)) and height > 0 else None,
                    nationality=player.get("nationality_code") or None,
                    position=_POSITIONS.get(str(position or "").lower()),
                )
        return tuple(candidates.values())
