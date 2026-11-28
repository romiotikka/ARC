"""Manual API-Sports connectivity check. Run explicitly, never during pytest collection."""

from __future__ import annotations

import http.client
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")


def main() -> None:
    api_key = os.getenv("API_SPORTS_KEY")
    print("Project root:", ROOT)
    print(".env exists:", (ROOT / ".env").exists())
    print("API key loaded:", api_key is not None)

    if not api_key:
        raise RuntimeError("API_SPORTS_KEY not found in .env")

    conn = http.client.HTTPSConnection("v1.basketball.api-sports.io", timeout=30)
    try:
        conn.request("GET", "/status", headers={"x-apisports-key": api_key})
        response = conn.getresponse()
        data = response.read().decode("utf-8")
        print("Status:", response.status)
        print(data[:1000])
    finally:
        conn.close()


if __name__ == "__main__":
    main()
