"""Fill players.height_cm / birth_date / nationality / position from basket.ee.

Flow
  1. For EstLatBL games in arc2.db, fetch the basket.ee game page (?gid=<provider game id>).
     Each box-score row has the basket.ee player id (pid), jersey, minutes and points.
     A row is linked to an ARC player_games row of the same game by jersey + points
     (+ minutes, + surname when needed). Only unambiguous links are kept.
     Games are visited newest first and skipped once all their players are linked,
     so only a fraction of the ~1200 game pages is requested.
  2. For every linked pid, fetch the basket.ee profile page and parse height,
     birth date, nationality and (if shown) weight.
  3. Position is derived from LiveStats player_games.position over all games:
     PG/SG/G -> G, SF/PF/F -> F, C -> C; two groups with >= 25 % each -> G-F or F-C.

Everything fetched is cached under .cache/basket_ee/ (HTML) and the result is kept in
data/basket_player_profiles.json, which survives a database rebuild.

Modes
  --probe            fetch one game page and one profile, print what was parsed, write nothing
  (default)          collect + parse, write data/basket_player_profiles.json, print a dry-run
                     summary of what would change in the database
  --apply            same, then write players columns + player_external_ids(provider='basket')
                     in one transaction after confirmation (rollback on any error)

Requests are throttled (--delay, default 1.0 s) and cached; re-runs only fetch what is missing.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict
from datetime import datetime
import html as html_lib
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DATABASE_PATH = ROOT_DIR / "data" / "arc2.db"
DEFAULT_OUTPUT_PATH = ROOT_DIR / "data" / "basket_player_profiles.json"
CACHE_DIR = ROOT_DIR / ".cache" / "basket_ee"

BASKET_EE = "https://www.basket.ee/et/ajakava-ja-tulemused"
USER_AGENT = "ARC research (basketball analytics; contact via basket.ee)"
LEAGUE_KEY = "estlatbl"
PROVIDER = "basket"

POSITION_GROUP = {"PG": "G", "SG": "G", "G": "G", "SF": "F", "PF": "F", "F": "F", "C": "C"}
POSITION_SHARE_FOR_HYBRID = 0.25

ROW_RE = re.compile(
    r'<tr>\s*<td[^>]*>\s*([0-9]{1,3})\s*</td>\s*<td[^>]*>\s*<a href="[^"]*\?pid=(\d+)"[^>]*>([^<]*)</a>(.*?)</tr>',
    re.S,
)
CELL_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
TAG_RE = re.compile(r"<[^>]+>")


# --------------------------------------------------------------------------- utils

def normalize_name(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def name_tokens(value: object) -> set[str]:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    return {token for token in re.split(r"[^a-z0-9]+", text) if len(token) >= 2}


def minutes_to_seconds(value: object) -> int | None:
    match = re.fullmatch(r"\s*(\d+):(\d{1,2})(?::\d+)?\s*", str(value or ""))
    return int(match.group(1)) * 60 + int(match.group(2)) if match else None


def strip_tags(value: str) -> str:
    return " ".join(html_lib.unescape(TAG_RE.sub(" ", value)).split())


class Fetcher:
    def __init__(self, delay: float, offline: bool) -> None:
        self.delay = delay
        self.offline = offline
        self.requests = 0
        self.cache_hits = 0
        self._last = 0.0

    def get(self, url: str, cache_path: Path) -> str | None:
        if cache_path.is_file():
            self.cache_hits += 1
            return cache_path.read_text(encoding="utf-8")
        if self.offline:
            return None
        wait = self.delay - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()
        self.requests += 1
        request = Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urlopen(request, timeout=30) as response:
                text = response.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            print(f"  ! HTTP {exc.code} {url}", file=sys.stderr)
            return None
        except (URLError, OSError) as exc:
            print(f"  ! {exc} {url}", file=sys.stderr)
            return None
        if "cf-browser-verification" in text or "challenges.cloudflare.com" in text:
            print(f"  ! browser check on {url}", file=sys.stderr)
            return None
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(text, encoding="utf-8")
        return text


# --------------------------------------------------------------------------- parsing

@dataclass
class BoxRow:
    pid: str
    jersey: str
    name: str
    seconds: int | None
    points: int | None


def parse_game_page(text: str) -> list[BoxRow]:
    rows = []
    for jersey, pid, raw_name, rest in ROW_RE.findall(text):
        cells = [strip_tags(cell) for cell in CELL_RE.findall(rest)]
        # cells: [pos, min, 2P, 3P, VV, KL, RL, L, RS, VL, BL, PK, V, VM, PNK, EF]
        seconds = minutes_to_seconds(cells[1]) if len(cells) > 1 else None
        points = None
        if len(cells) >= 2 and re.fullmatch(r"-?\d+", cells[-2] or ""):
            points = int(cells[-2])
        rows.append(BoxRow(pid=pid, jersey=str(int(jersey)), name=html_lib.unescape(raw_name).strip(),
                           seconds=seconds, points=points))
    return rows


def parse_profile(text: str) -> dict:
    body = strip_tags(re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I))
    result: dict = {}

    height_m = re.search(r"Pikkus\s*:?\s*([12])[.,](\d{2})\b", body, re.I)
    height_cm = re.search(r"Pikkus\s*:?\s*(\d{3})\s*(?:cm)?\b", body, re.I)
    if height_m:
        result["height_cm"] = int(height_m.group(1)) * 100 + int(height_m.group(2))
    elif height_cm:
        result["height_cm"] = int(height_cm.group(1))
    if "height_cm" in result and not 150 <= result["height_cm"] <= 235:
        result["_height_out_of_range"] = result.pop("height_cm")

    weight = re.search(r"Kaal\s*:?\s*(\d{2,3})\s*kg", body, re.I)
    if weight:
        result["weight_kg"] = int(weight.group(1))

    birth = re.search(r"Sünni(?:aeg|kuupäev)\s*:?\s*(\d{1,2})\.(\d{1,2})\.(\d{4})", body, re.I)
    if birth:
        try:
            result["birth_date"] = datetime(int(birth.group(3)), int(birth.group(2)), int(birth.group(1))).date().isoformat()
        except ValueError:
            pass
    else:
        year = re.search(r"Sünniaasta\s*:?\s*(\d{4})", body, re.I)
        if year:
            result["birth_year"] = int(year.group(1))

    labels = r"(?:Pikkus|Kaal|Sünniaeg|Positsioon|Riik|Võistkonnad|Hooajad|Statistika|Klubi|Üldkontaktid)"
    country = re.search(rf"\bRiik\s*:?\s*(.+?)(?=\s+{labels}\b|$)", body)
    if country and len(country.group(1)) <= 40:
        result["nationality"] = country.group(1).strip()

    position = re.search(rf"\bPositsioon\s*:?\s*(.+?)(?=\s+{labels}\b|$)", body)
    if position and len(position.group(1)) <= 30:
        value = position.group(1).strip()
        result["profile_position"] = {"1": "PG", "2": "SG", "3": "SF", "4": "PF", "5": "C"}.get(value, value)

    # A short window around the first label, kept so parsing can be verified by eye.
    anchor = re.search(r"Pikkus|Sünni|Kaal|Riik", body)
    if anchor:
        result["_snippet"] = body[max(0, anchor.start() - 120): anchor.start() + 260]
    return result


# --------------------------------------------------------------------------- database

def connect(database_path: Path, read_only: bool) -> sqlite3.Connection:
    uri = f"{database_path.resolve().as_uri()}{'?mode=ro' if read_only else ''}"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def load_games(connection: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = connection.execute(
        """
        SELECT g.game_id, COALESCE(s.provider_game_id, SUBSTR(g.game_id, INSTR(g.game_id, '_') + 1)) AS gid,
               g.game_date
        FROM games g
        LEFT JOIN source_livestats_games s ON s.game_id = g.game_id
        WHERE g.game_id LIKE ? AND EXISTS (SELECT 1 FROM player_games p WHERE p.game_id = g.game_id)
        ORDER BY gid DESC
        """,
        (f"{LEAGUE_KEY}_%",),
    ).fetchall()
    return [(row["game_id"], str(row["gid"])) for row in rows]


def load_player_games(connection: sqlite3.Connection) -> dict[str, list[sqlite3.Row]]:
    by_game: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in connection.execute(
        """
        SELECT pg.game_id, pg.player_id, pg.player_name, pg.shirt_number, pg.minutes, pg.points,
               p.canonical_name
        FROM player_games pg JOIN players p ON p.player_id = pg.player_id
        WHERE pg.player_id IS NOT NULL
        """
    ):
        by_game[row["game_id"]].append(row)
    return by_game


def link_rows(box: list[BoxRow], arc_rows: list[sqlite3.Row]) -> tuple[list[tuple[BoxRow, int]], list[dict]]:
    links, problems = [], []
    used: set[int] = set()
    for row in box:
        candidates = [r for r in arc_rows if str(r["shirt_number"] or "").lstrip("0") == row.jersey.lstrip("0")
                      or (row.jersey == "0" and str(r["shirt_number"] or "") in ("0", "00"))]
        if row.points is not None:
            candidates = [r for r in candidates if r["points"] is None or r["points"] == row.points] or candidates
        if len(candidates) > 1 and row.seconds is not None:
            timed = [r for r in candidates if (s := minutes_to_seconds(r["minutes"])) is not None and abs(s - row.seconds) <= 2]
            candidates = timed or candidates
        if len(candidates) > 1:
            scored = [(name_score(row.name, r), r) for r in candidates]
            best = max(score for score, _ in scored)
            if best > 0:
                candidates = [r for score, r in scored if score == best]
        candidates = [r for r in candidates if r["player_id"] not in used]
        if len(candidates) == 1:
            arc = candidates[0]
            # sanity: at least one name token in common, otherwise flag rather than link
            if not (name_tokens(row.name) & (name_tokens(arc["canonical_name"]) | name_tokens(arc["player_name"]))):
                problems.append({"reason": "name_mismatch", "pid": row.pid, "basket_name": row.name,
                                 "arc_player_id": arc["player_id"], "arc_name": arc["canonical_name"]})
                continue
            used.add(arc["player_id"])
            links.append((row, arc["player_id"]))
        else:
            problems.append({"reason": "no_match" if not candidates else "ambiguous", "pid": row.pid,
                             "basket_name": row.name, "jersey": row.jersey, "points": row.points,
                             "candidates": [c["player_id"] for c in candidates]})
    return links, problems


def name_score(basket_name: str, arc_row) -> int:
    """Surname match counts 2, each first-name token 1. basket.ee writes 'Surname, First'."""
    surname, _, first = basket_name.partition(",")
    arc_tokens = name_tokens(arc_row["canonical_name"]) | name_tokens(arc_row["player_name"])
    score = 2 * len(name_tokens(surname) & arc_tokens)
    score += len(name_tokens(first) & arc_tokens)
    return score


def derive_positions(connection: sqlite3.Connection) -> dict[int, dict]:
    counts: dict[int, Counter] = defaultdict(Counter)
    for row in connection.execute("SELECT player_id, UPPER(TRIM(position)) AS pos FROM player_games WHERE player_id IS NOT NULL"):
        group = POSITION_GROUP.get(row["pos"] or "")
        if group:
            counts[row["player_id"]][group] += 1
    result = {}
    for player_id, counter in counts.items():
        total = sum(counter.values())
        shares = {k: v / total for k, v in counter.items()}
        top = max(shares, key=shares.get)
        position = top
        if shares.get("G", 0) >= POSITION_SHARE_FOR_HYBRID and shares.get("F", 0) >= POSITION_SHARE_FOR_HYBRID:
            position = "G-F"
        elif shares.get("F", 0) >= POSITION_SHARE_FOR_HYBRID and shares.get("C", 0) >= POSITION_SHARE_FOR_HYBRID:
            position = "F-C"
        result[player_id] = {"position": position, "games": total,
                             "shares": {k: round(v, 3) for k, v in sorted(shares.items())}}
    return result


# --------------------------------------------------------------------------- main steps

def probe(connection: sqlite3.Connection, fetcher: Fetcher) -> None:
    games = load_games(connection)
    if not games:
        print("no EstLatBL games found")
        return
    by_game = load_player_games(connection)
    for game_id, gid in (games[0], games[len(games) // 2], games[-1]):
        url = f"{BASKET_EE}?gid={gid}"
        text = fetcher.get(url, CACHE_DIR / "games" / f"{gid}.html")
        rows = parse_game_page(text) if text else []
        links, problems = link_rows(rows, by_game.get(game_id, []))
        print(f"game {game_id}: {url}\n  box rows={len(rows)} linked={len(links)} problems={len(problems)}")
        for problem in problems[:5]:
            print("   ", problem)
        if links and game_id == games[0][0]:
            row, player_id = links[0]
            purl = f"{BASKET_EE}?pid={row.pid}"
            ptext = fetcher.get(purl, CACHE_DIR / "players" / f"{row.pid}.html")
            print(f"profile pid={row.pid} ({row.name}) -> ARC {player_id}: {purl}")
            print("  parsed:", json.dumps(parse_profile(ptext) if ptext else None, ensure_ascii=False, indent=2))


def collect(connection: sqlite3.Connection, fetcher: Fetcher, max_games: int | None) -> dict:
    games = load_games(connection)
    by_game = load_player_games(connection)
    all_players = {r["player_id"] for rows in by_game.values() for r in rows}

    pid_by_player: dict[int, Counter] = defaultdict(Counter)
    pid_names: dict[str, str] = {}
    arc_names = {r["player_id"]: r["canonical_name"] for rows in by_game.values() for r in rows}
    problems: list[dict] = []
    pages_failed: list[str] = []
    visited = 0
    for game_id, gid in games:
        arc_rows = by_game.get(game_id, [])
        if all(pid_by_player.get(r["player_id"]) for r in arc_rows):
            continue
        if max_games is not None and visited >= max_games:
            break
        visited += 1
        text = fetcher.get(f"{BASKET_EE}?gid={gid}", CACHE_DIR / "games" / f"{gid}.html")
        if not text:
            pages_failed.append(game_id)
            continue
        rows = parse_game_page(text)
        if not rows:
            pages_failed.append(game_id)
            continue
        links, game_problems = link_rows(rows, arc_rows)
        for row, player_id in links:
            pid_by_player[player_id][row.pid] += 1
            pid_names[row.pid] = row.name
        for problem in game_problems:
            problems.append({"game_id": game_id, **problem})
        if visited % 25 == 0:
            linked = sum(1 for p in all_players if pid_by_player.get(p))
            print(f"  games visited {visited}, players linked {linked}/{len(all_players)}", file=sys.stderr)

    # one pid per player; one player per pid
    player_pid: dict[int, str] = {}
    extra_pids: dict[int, list[str]] = {}
    duplicate_profiles = []
    birth_conflicts: dict[int, list[str]] = {}
    conflicts = []
    for player_id, counter in pid_by_player.items():
        if len(counter) > 1:
            # basket.ee often has two profiles for one person (diacritics, full vs short name).
            # Same birth date on every profile that shows one -> same person: keep all ids,
            # take data from the profile seen in most games. Otherwise flag a possible ARC merge.
            details = {}
            for pid in counter:
                text = fetcher.get(f"{BASKET_EE}?pid={pid}", CACHE_DIR / "players" / f"{pid}.html")
                parsed = parse_profile(text) if text else {}
                details[pid] = {"name": pid_names.get(pid), "games": counter[pid],
                                "birth_date": parsed.get("birth_date"), "height_cm": parsed.get("height_cm")}
            births = {d["birth_date"] for d in details.values() if d["birth_date"]}
            heights = [d["height_cm"] for d in details.values() if d["height_cm"]]
            years = [int(b[:4]) for b in births]
            clearly_different = (len(years) >= 2 and max(years) - min(years) >= 2
                                 and len(heights) >= 2 and max(heights) - min(heights) >= 5)
            entry = {"arc_player_id": player_id, "arc_name": arc_names.get(player_id), "basket": details}
            if len(births) > 1 and not clearly_different:
                # same person, basket.ee typo in one birth date (e.g. day/month swapped): keep ids, drop the date
                birth_conflicts[player_id] = sorted(births)
            if len(births) <= 1 or not clearly_different:
                main_pid = counter.most_common(1)[0][0]
                player_pid[player_id] = main_pid
                extra_pids[player_id] = [pid for pid in counter if pid != main_pid]
                duplicate_profiles.append({**entry, "resolved": "same_person_basket_duplicate_profiles", "main_pid": main_pid})
            else:
                conflicts.append({"type": "one_arc_player_many_basket_ids", **entry,
                                  "note": "different birth year and height: ARC merged two people"})
            continue
        player_pid[player_id] = next(iter(counter))
    pid_players: dict[str, list[int]] = defaultdict(list)
    for player_id, pid in player_pid.items():
        pid_players[pid].append(player_id)
    for pid, players in pid_players.items():
        if len(players) > 1:
            conflicts.append({"type": "one_basket_id_many_arc_players", "pid": pid, "basket_name": pid_names.get(pid),
                              "arc_players": {p: arc_names.get(p) for p in players},
                              "note": "possible ARC duplicate players (one person split into two player_ids)"})
            for player_id in players:
                player_pid.pop(player_id, None)

    profiles = {}
    for index, (player_id, pid) in enumerate(sorted(player_pid.items())):
        text = fetcher.get(f"{BASKET_EE}?pid={pid}", CACHE_DIR / "players" / f"{pid}.html")
        profiles[player_id] = {"pid": pid, **(parse_profile(text) if text else {"_error": "fetch_failed"})}
        if extra_pids.get(player_id):
            profiles[player_id]["extra_pids"] = extra_pids[player_id]
        if player_id in birth_conflicts:
            profiles[player_id].pop("birth_date", None)
            profiles[player_id]["_birth_date_conflict"] = birth_conflicts[player_id]
        if (index + 1) % 50 == 0:
            print(f"  profiles {index + 1}/{len(player_pid)}", file=sys.stderr)

    return {
        "games_total": len(games),
        "games_visited": visited,
        "game_pages_failed": pages_failed,
        "players_total": len(all_players),
        "players_linked": len(player_pid),
        "players_unlinked": sorted(all_players - set(player_pid)),
        "conflicts": conflicts,
        "duplicate_basket_profiles_resolved": duplicate_profiles,
        "link_problems": problems,
        "profiles": profiles,
    }


NATIONALITY_FIX = {"KAN": "CAN", "UK": "GBR", "NZ": "NZL"}


def combine_position(livestats: str | None, basket: str | None) -> str | None:
    """LiveStats group, widened to G-F / F-C when basket.ee lists the neighbouring group."""
    basket_group = POSITION_GROUP.get((basket or "").upper())
    if livestats is None:
        return basket_group
    if livestats in ("G-F", "F-C") or basket_group in (None, livestats):
        return livestats
    pair = {livestats, basket_group}
    if pair == {"G", "F"}:
        return "G-F"
    if pair == {"F", "C"}:
        return "F-C"
    return livestats  # G vs C: trust the game-by-game LiveStats label


def plan_changes(connection: sqlite3.Connection, collected: dict, positions: dict) -> list[dict]:
    current = {row["player_id"]: row for row in connection.execute(
        "SELECT player_id, canonical_name, height_cm, birth_date, nationality, position FROM players")}
    changes = []
    for player_id, row in current.items():
        profile = collected["profiles"].get(player_id) or collected["profiles"].get(str(player_id)) or {}
        new = {
            "height_cm": profile.get("height_cm"),
            "birth_date": profile.get("birth_date"),
            "nationality": NATIONALITY_FIX.get(profile.get("nationality"), profile.get("nationality")),
            "position": combine_position((positions.get(player_id) or {}).get("position"), profile.get("profile_position")),
        }
        diff = {k: {"old": row[k], "new": v} for k, v in new.items() if v is not None and v != row[k]}
        if diff or profile.get("pid"):
            changes.append({"player_id": player_id, "name": row["canonical_name"], "pid": profile.get("pid"),
                            "extra_pids": profile.get("extra_pids", []), "changes": diff})
    return changes


def apply_changes(database_path: Path, changes: list[dict]) -> None:
    connection = connect(database_path, read_only=False)
    try:
        connection.execute("BEGIN")
        for change in changes:
            sets = {k: v["new"] for k, v in change["changes"].items()}
            if sets:
                assignments = ", ".join(f"{k} = ?" for k in sets) + ", updated_at = CURRENT_TIMESTAMP"
                connection.execute(f"UPDATE players SET {assignments} WHERE player_id = ?", (*sets.values(), change["player_id"]))
            for pid in ([change["pid"]] if change["pid"] else []) + change.get("extra_pids", []):
                connection.execute(
                    "INSERT OR IGNORE INTO player_external_ids (player_id, provider, external_player_id) VALUES (?, ?, ?)",
                    (change["player_id"], PROVIDER, pid),
                )
        problems = connection.execute("PRAGMA foreign_key_check").fetchall()
        if problems:
            raise RuntimeError(f"foreign key check failed: {problems[:5]}")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Enrich ARC players with basket.ee height, birth date, nationality; derive G/F/C position")
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH))
    parser.add_argument("--delay", type=float, default=1.0, help="seconds between basket.ee requests")
    parser.add_argument("--max-games", type=int, default=None, help="stop after this many game pages (testing)")
    parser.add_argument("--offline", action="store_true", help="use cached pages only")
    parser.add_argument("--probe", action="store_true", help="fetch a few pages, print parsing, write nothing")
    parser.add_argument("--apply", action="store_true", help="write changes to the database after confirmation")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation prompt with --apply")
    args = parser.parse_args()

    database_path = Path(args.database)
    if not database_path.is_file():
        parser.error(f"database not found: {database_path}")
    fetcher = Fetcher(args.delay, args.offline)

    connection = connect(database_path, read_only=True)
    try:
        if args.probe:
            probe(connection, fetcher)
            return
        collected = collect(connection, fetcher, args.max_games)
        positions = derive_positions(connection)
        changes = plan_changes(connection, collected, positions)
    finally:
        connection.close()

    output = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": BASKET_EE,
        **{k: v for k, v in collected.items() if k != "profiles"},
        "profiles": {str(k): v for k, v in collected["profiles"].items()},
        "positions": {str(k): v for k, v in positions.items()},
    }
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")

    profiles = collected["profiles"].values()
    filled = Counter(k for p in profiles for k in ("height_cm", "birth_date", "birth_year", "nationality", "weight_kg") if p.get(k))
    field_changes = Counter(k for c in changes for k in c["changes"])
    position_counts = Counter(
        combine_position(positions.get(c["player_id"], {}).get("position"),
                         (collected["profiles"].get(c["player_id"]) or {}).get("profile_position"))
        for c in changes)
    print(f"requests: {fetcher.requests}, cache hits: {fetcher.cache_hits}")
    print(f"games: visited {collected['games_visited']} / {collected['games_total']}, pages failed: {len(collected['game_pages_failed'])}")
    print(f"players linked to basket.ee: {collected['players_linked']} / {collected['players_total']}, "
          f"basket duplicate profiles resolved: {len(collected['duplicate_basket_profiles_resolved'])}, "
          f"conflicts: {len(collected['conflicts'])}, link problems: {len(collected['link_problems'])}")
    print(f"profile fields found: {dict(filled)}")
    print(f"positions (LiveStats + basket.ee): {dict(position_counts)}")
    print(f"database changes planned: {dict(field_changes)}, new basket ids: {sum(1 for c in changes if c['pid'])}")
    print(f"report: {output_path}")

    if not args.apply:
        print("dry run: nothing written to the database (use --apply)")
        return
    if not args.yes:
        answer = input(f"Write these changes to {database_path}? Type 'yes': ").strip().lower()
        if answer != "yes":
            print("aborted, nothing written")
            return
    apply_changes(database_path, changes)
    print("applied")


if __name__ == "__main__":
    main()
