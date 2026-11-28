from __future__ import annotations

from scripts.identity.providers.api_sports import ApiSportsProvider


def test_get_teams_uses_provider_native_identifiers(monkeypatch) -> None:
    provider = object.__new__(ApiSportsProvider)
    calls: list[tuple[str, dict[str, str]]] = []

    def fake_get(endpoint: str, params: dict[str, str]) -> dict:
        calls.append((endpoint, params))
        return {"response": [{"id": 204, "name": "Test Team", "code": "TST"}]}

    monkeypatch.setattr(provider, "_get", fake_get)

    teams = provider.get_teams(
        external_league_id="204",
        external_season="2025",
    )

    assert calls == [("/teams", {"league": "204", "season": "2025"})]
    assert len(teams) == 1
    assert teams[0].team_id == 204
    assert teams[0].name == "Test Team"


def test_get_season_roster_uses_provider_native_identifiers(monkeypatch) -> None:
    provider = object.__new__(ApiSportsProvider)
    calls: list[tuple[str, dict[str, str]]] = []

    def fake_get(endpoint: str, params: dict[str, str]) -> dict:
        calls.append((endpoint, params))
        return {
            "response": [
                {
                    "id": 4801,
                    "firstname": "Test",
                    "lastname": "Player",
                    "nationality": "Estonia",
                }
            ]
        }

    monkeypatch.setattr(provider, "_get", fake_get)

    roster = provider.get_season_roster(
        external_team_id="480",
        external_season="2025",
    )

    assert calls == [("/players", {"team": "480", "season": "2025"})]
    assert len(roster) == 1
    assert roster[0].external_player_id == "4801"
    assert roster[0].canonical_name == "Test Player"
