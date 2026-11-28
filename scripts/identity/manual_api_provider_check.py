"""Manual live API-Sports smoke check. Run explicitly from the ARC project root."""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")

from scripts.identity.providers.api_sports import ApiSportsProvider  # noqa: E402


def main() -> None:
    provider = ApiSportsProvider()

    print("=" * 50)
    print("SEARCH")
    print("=" * 50)
    players = provider.search_players("Kitsing")
    print(f"Found {len(players)} players\n")
    for player in players:
        print(player)

    print("\n" + "=" * 50)
    print("TEAMS")
    print("=" * 50)
    teams = provider.get_teams(
        external_league_id="204",
        external_season="2025",
    )
    print(f"Found {len(teams)} teams\n")
    for team in teams[:5]:
        print(team)

    print("\n" + "=" * 50)
    print("ROSTER")
    print("=" * 50)
    roster = provider.get_season_roster(
        external_team_id="480",
        external_season="2025",
    )
    print(f"Roster size: {len(roster)}\n")
    for player in roster:
        print(player)


if __name__ == "__main__":
    main()
