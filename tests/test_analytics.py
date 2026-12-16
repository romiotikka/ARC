"""Unit tests for the analytics layer (no database needed)."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "analytics"))

import common  # noqa: E402
from build_possessions import Event, build_game  # noqa: E402


def test_shot_zones():
    rim = common.shot_geometry(5.625, 50.0)          # on the basket
    assert rim["distance_m"] < 0.01
    assert common.shot_zone("2pt", rim) == "rim"
    assert common.shot_zone("2pt", common.shot_geometry(20.0, 50.0)) == "paint"       # 4.0 m out, centre
    assert common.shot_zone("2pt", common.shot_geometry(22.0, 20.0)) == "midrange"
    assert common.shot_zone("3pt", common.shot_geometry(5.0, 97.0)) == "corner3"
    assert common.shot_zone("3pt", common.shot_geometry(35.0, 50.0)) == "above_break3"
    right = common.shot_geometry(94.375, 50.0)       # the other basket
    assert right["distance_m"] < 0.01


def test_logical_period_and_order():
    assert common.logical_period(1, "OVERTIME") == 5
    assert common.logical_period(3, "REGULAR") == 3
    a = common.order_key(1, "05:00:00", 10)
    b = common.order_key(1, "04:59:50", 9)
    assert a < b  # clock runs down


def _event(n, kind, team=None, sub=None, result=None, points=0, clock="09:00:00", period=1):
    return Event(n, period, clock, team, kind, sub, result, points, n)


def test_possessions_and_one_offensive_rebound_technical():
    events = [
        _event(1, "period", sub="start", clock="10:00:00"),
        _event(2, "jumpball", "A", "won", clock="10:00:00"),
        _event(3, "2pt", "A", "layup", "made", 2, "09:50:00"),            # A scores
        _event(4, "foul", "B", "personal", clock="09:50:00"),
        _event(5, "freethrow", "A", "1of1", "made", 1, "09:50:00"),       # and-one: same possession
        _event(6, "3pt", "B", "jumpshot", "missed", 0, "09:30:00"),
        _event(7, "rebound", "B", "offensive", clock="09:29:00"),         # B keeps the ball
        _event(8, "foul", "A", "technical", clock="09:25:00"),
        _event(9, "freethrow", "B", "1of1", "made", 1, "09:25:00"),       # technical FT, owner unchanged
        _event(10, "2pt", "B", "layup", "missed", 0, "09:20:00"),
        _event(11, "rebound", "A", "defensive", clock="09:19:00"),        # A's possession
        _event(12, "turnover", "A", "badpass", clock="09:10:00"),
        _event(13, "steal", "B", clock="09:10:00"),
        _event(14, "period", sub="end", clock="00:00:00"),
    ]
    possessions, info = build_game(events, "A", "B")
    assert [p.offense for p in possessions] == ["A", "B", "A"]
    assert possessions[0].points == 3 and possessions[0].end_type == "made_ft"
    assert possessions[1].points == 1 and possessions[1].oreb == 1 and possessions[1].fga == 2
    assert possessions[1].start_type == "opp_made_ft" and possessions[1].end_type == "def_rebound"
    assert possessions[2].start_type == "def_rebound" and possessions[2].end_type == "turnover"
    assert info["score"] == {"A": 3, "B": 1}


def _poisson_pairs(rng, passer, scorer, exposure, chemistry=None):
    counts = {}
    for (a, b), e in exposure.items():
        for p, q in ((a, b), (b, a)):
            mu = e * passer[p] * scorer[q] * ((chemistry or {}).get((p, q), 1.0))
            counts[(p, q)] = int(rng.poisson(mu))
    return counts


def test_assist_model_recovers_expected_and_finds_no_chemistry_under_null():
    import numpy as np
    from build_assists import dispersion, fit_team

    rng = np.random.default_rng(0)
    players = list(range(10))
    passer = {p: 0.02 + 0.01 * p for p in players}
    scorer = {p: 0.5 + 0.1 * (9 - p) for p in players}
    fits = {}
    for team in range(60):
        exposure = {(a, b): int(rng.integers(100, 900)) for a in players for b in players if a < b}
        counts = _poisson_pairs(rng, passer, scorer, exposure)
        fit = fit_team(counts, exposure)
        # margins of the fitted model equal the observed margins (Poisson ML)
        for p in players:
            assert abs(sum(v[0] for k, v in fit.items() if k[0] == p) -
                       sum(v[1] for k, v in fit.items() if k[0] == p)) < 1e-6
        fits[(1, 1, team)] = fit
    assert dispersion(fits)[1]["multiplier_sd"] < 0.06


def test_assist_model_detects_chemistry():
    import numpy as np
    from build_assists import dispersion, fit_team

    rng = np.random.default_rng(1)
    players = list(range(10))
    passer = {p: 0.03 for p in players}
    scorer = {p: 1.0 for p in players}
    fits = {}
    for team in range(60):
        exposure = {(a, b): 600 for a in players for b in players if a < b}
        chemistry = {(a, b): float(rng.gamma(25, 1 / 25)) for a in players for b in players if a != b}  # SD 0.2
        fits[(1, 1, team)] = fit_team(_poisson_pairs(rng, passer, scorer, exposure, chemistry), exposure)
    assert 0.12 < dispersion(fits)[1]["multiplier_sd"] < 0.28
