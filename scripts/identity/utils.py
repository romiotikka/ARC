from __future__ import annotations

import unicodedata
from functools import lru_cache


ARC_POSITIONS = frozenset({"G", "F", "C", "G-F", "F-C"})

_POSITION_ALIASES = {
    "G": "G",
    "F": "F",
    "PG": "G",
    "SG": "G",
    "SF": "F",
    "PF": "F",
    "C": "C",
    "1": "G",
    "2": "G",
    "3": "F",
    "4": "F",
    "5": "C",
    "G+F": "G-F",
    "G-F": "G-F",
    "F+C": "F-C",
    "F-C": "F-C",
}


@lru_cache(maxsize=262_144)
def normalize_alias(value: str) -> str:
    """Return a stable comparison key for a player name or alias.

    Cached: the resolver registers this as an SQL function and its name
    searches call it for every stored name (over a million calls per game).
    """

    decomposed = unicodedata.normalize("NFKD", value)
    normalized: list[str] = []
    latin_base = False
    for character in decomposed.casefold():
        if unicodedata.category(character).startswith("M"):
            if not latin_base:
                normalized.append(character)
        elif character.isalnum():
            normalized.append(character)
            latin_base = unicodedata.name(character, "").startswith("LATIN ")
        else:
            latin_base = False
    return "".join(normalized)


def normalize_position(value: str | None) -> str | None:
    """Convert documented provider position forms to ARC internal positions."""

    if value is None:
        return None

    normalized = value.strip().upper().replace(" ", "")
    return _POSITION_ALIASES.get(normalized)


def _is_initial_token(value: str) -> bool:
    stripped = value.strip(" .,-")
    return len(stripped) <= 1


def source_full_name(
    first_name: str | None,
    last_name: str | None,
    hint: str | None = None,
) -> str | None:
    """Return a reliable full source name, or None for initials-only names.

    "Kardo" + "Kilk" -> "Kardo Kilk"; "K." + "Kilk" -> None.
    """
    first = (first_name or "").strip()
    last = (last_name or "").strip()
    if first and last:
        if _is_initial_token(first) or _is_initial_token(last):
            return None
        return f"{first} {last}"
    text = (hint or "").strip()
    if not text or "." in text:
        return None
    parts = [part for part in text.replace(",", " ").split() if part.strip(" .,-")]
    if len(parts) < 2 or _is_initial_token(parts[0]) or _is_initial_token(parts[-1]):
        return None
    return text


def source_name_key(
    raw_name: str | None,
    first_name: str | None = None,
    last_name: str | None = None,
    hint: str | None = None,
) -> str:
    """Stable comparison key for an occurrence scope (overrides, review grouping).

    Uses the full source name when the feed has one; otherwise the display
    name. Accents and punctuation are folded via normalize_alias().
    """
    full = source_full_name(first_name, last_name, hint)
    return normalize_alias(full or raw_name or "")
