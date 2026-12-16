"""Manual check: which API-Sports basketball leagues/seasons exist for candidate countries.

  py scripts/identity/manual_api_sports_leagues.py
Uses one request per country (Poland, Finland, Belgium, Netherlands, Europe for BNXT).
"""

from __future__ import annotations

import http.client
import json
import os
import urllib.parse
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")


def get(api_key: str, path: str) -> dict:
    conn = http.client.HTTPSConnection("v1.basketball.api-sports.io", timeout=30)
    try:
        conn.request("GET", path, headers={"x-apisports-key": api_key})
        return json.loads(conn.getresponse().read().decode("utf-8"))
    finally:
        conn.close()


def main() -> None:
    api_key = os.getenv("API_SPORTS_KEY")
    if not api_key:
        raise RuntimeError("API_SPORTS_KEY missing in .env")
    for country in ("Poland", "Finland", "Belgium", "Netherlands", "Europe"):
        payload = get(api_key, f"/leagues?country={urllib.parse.quote(country)}")
        if payload.get("errors"):
            print(f"{country}: ERROR {payload['errors']}")
            continue
        for league in payload.get("response") or []:
            name = league.get("name") or ""
            if country == "Europe" and "bnxt" not in name.lower():
                continue
            seasons = [str(season.get("season")) for season in league.get("seasons") or []]
            print(f"{country:12} id={league.get('id'):<5} {league.get('type', ''):7} {name:40} seasons={','.join(seasons[-6:])}")


if __name__ == "__main__":
    main()
