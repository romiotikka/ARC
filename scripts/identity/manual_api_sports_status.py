"""Manual API-Sports check: which key/plan is used and which EstLatBL seasons it can read.

Run explicitly (never during pytest):  py scripts/identity/manual_api_sports_status.py
Prints only the last 4 characters of the key. Uses 4 requests.
"""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")
LEAGUE = "204"  # Estonian-Latvian Basketball League in API-Sports


def get(api_key: str, path: str) -> dict:
    conn = http.client.HTTPSConnection("v1.basketball.api-sports.io", timeout=30)
    try:
        conn.request("GET", path, headers={"x-apisports-key": api_key})
        response = conn.getresponse()
        return json.loads(response.read().decode("utf-8"))
    finally:
        conn.close()


def main() -> None:
    api_key = os.getenv("API_SPORTS_KEY")
    if not api_key:
        raise RuntimeError(f"API_SPORTS_KEY not found in {ROOT / '.env'}")
    print(f"Key in use: ...{api_key[-4:]} (from .env)")

    status = get(api_key, "/status").get("response") or {}
    subscription = status.get("subscription") or {}
    requests = status.get("requests") or {}
    print(f"Account: {(status.get('account') or {}).get('email', '?')}")
    print(f"Plan: {subscription.get('plan')}  active: {subscription.get('active')}  ends: {subscription.get('end')}")
    print(f"Requests today: {requests.get('current')}/{requests.get('limit_day')}")

    for season in ("2025", "2026"):
        payload = get(api_key, f"/teams?league={LEAGUE}&season={season}")
        errors = payload.get("errors")
        teams = payload.get("response") or []
        if errors:
            print(f"Season {season}: ERROR {errors}")
        else:
            print(f"Season {season}: {len(teams)} teams")
            for team in teams:
                print(f"   {team.get('id')}  {team.get('name')}")


if __name__ == "__main__":
    main()
