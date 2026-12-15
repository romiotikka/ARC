import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "analytics"))

from analyze_synergy_parts import mean_and_se, segment_for  # noqa: E402


def test_segment_for_picks_containing_segment_and_last_on_ties():
    segments = [(10, 20, 0), (20, 30, 1), (31, 40, 2)]
    assert segment_for(12, segments) == 0
    assert segment_for(20, segments) == 1          # boundary action: later segment
    assert segment_for(35, segments) == 2
    assert segment_for(99, segments) == 2          # outside every range: last segment


def test_mean_and_se_matches_weighted_formulas():
    rng = np.random.default_rng(1)
    w = rng.uniform(0.3, 1.0, 400)
    r = rng.normal(2.0, 5.0, 400) / np.sqrt(w)     # variance ~ 25 / w, as for per-possession rates
    wr, wr2 = np.array([[(w * r).sum()]]), np.array([[(w * r * r).sum()]])
    mean, var = mean_and_se(np.array([w.sum()]), wr, wr2, np.array([len(w)]))
    assert abs(mean[0, 0] - (w * r).sum() / w.sum()) < 1e-12
    # se^2 should be close to sigma^2 / sum(w) with sigma^2 = 25
    assert 0.6 < var[0, 0] / (25.0 / w.sum()) < 1.5
