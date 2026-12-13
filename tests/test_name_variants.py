"""Nickname, transliteration and surname-spacing variants score like a matching
initial (0.80), never higher; unrelated given names stay at 0.50."""

from scripts.identity.resolver import _score_name


def _player(name: str, first: str, last: str) -> dict:
    return {"canonical_name": name, "first_name": first, "last_name": last, "aliases": []}


def test_variants_score_like_initial_match():
    william = _player("William Garrett", "William", "Garrett")
    assert _score_name("B. Garrett", william) == 0.80
    assert _score_name("Billy Garrett", william) == 0.80
    assert _score_name("Josh Sharma", _player("Joshua Sharma", "Joshua", "Sharma")) == 0.80
    assert _score_name("Djoko Salic", _player("Doko Salic", "Doko", "Salic")) == 0.80
    assert _score_name("J. Tevelde", _player("Jens Te Velde", "Jens", "Te Velde")) == 0.80


def test_unrelated_given_names_still_conflict():
    assert _score_name("K. Garrett", _player("William Garrett", "William", "Garrett")) == 0.50
    assert _score_name("John Moore", _player("Michael Moore", "Michael", "Moore")) == 0.50


def test_middle_name_and_one_letter_variants():
    from scripts.identity.resolver import _score_name
    def score(a, b):
        return _score_name(a, {"canonical_name": b, "first_name": None, "last_name": None, "aliases": []})
    assert score("Render Antonio Woods", "Antonio Woods") == 0.8
    assert score("Daniel Ionut Voicu", "Ionut Voicu") == 0.8
    assert score("Todrick Gotcher", "Toddrick Gotcher") == 0.8
    assert score("Mario Smith", "Marco Smith") == 0.5
    assert score("Jason Smith", "Jaxon Smith") == 0.5
    assert score("Kevin Johnson", "Devin Johnson") == 0.5
