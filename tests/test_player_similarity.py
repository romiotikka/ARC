"""Player similarity: distance with missing features, similarity scale, drivers."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "analytics"))
import player_similarity as ps  # noqa: E402


def test_missing_feature_is_skipped_and_rescaled():
    n = len(ps.STYLE_FEATURES)
    a = [1.0] * n
    b = [0.0] * n
    b_missing = [0.0] * (n - 1) + [None]
    assert abs(ps.distance(a, b) - n ** 0.5) < 1e-9
    assert abs(ps.distance(a, b_missing) - n ** 0.5) < 1e-9  # same per-feature gap, rescaled


def test_similarity_scale():
    assert ps.similarity(0.0, 3.0) == 100.0
    assert round(ps.similarity(3.0, 3.0)) == 37


def test_drivers_name_shared_distinctive_traits():
    n = len(ps.STYLE_FEATURES)
    query = [0.0] * n
    match = [0.0] * n
    i = ps.STYLE_FEATURES.index("rim_rate")
    query[i], match[i] = 1.5, 1.2
    shared, _ = ps.drivers(query, match)
    assert shared == ["high rim shots"]
