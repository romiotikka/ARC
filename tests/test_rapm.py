import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "analytics"))
from build_rapm import Design, fit_scope  # noqa: E402


def synthetic_games(seed=7, n_players=80, n_games=300, rows_per_game=60, noise=60.0):
    """Offense value of player i = 3 * f_i; defense value 0. Half the players appear rarely."""
    rng = np.random.default_rng(seed)
    f = rng.normal(size=n_players)
    true_off = 3.0 * f
    appear = np.where(np.arange(n_players) < n_players // 2, 1.0, 0.08)
    appear = appear / appear.sum()
    games = {}
    for g in range(n_games):
        rows = []
        for _ in range(rows_per_game):
            ten = rng.choice(n_players, size=10, replace=False, p=appear)
            off, dfn = tuple(int(p) for p in ten[:5]), tuple(int(p) for p in ten[5:])
            home = int(rng.random() < 0.5)
            y = 105.0 + 3.0 * home + true_off[list(off)].sum() + rng.normal(scale=noise)
            rows.append((off, dfn, home, y, 1.0))
        games[f"g{g}"] = {"league": 1, "season": 2020, "rows": rows}
    features = {i: (np.array([f[i]]), np.array([0.0])) for i in range(n_players)}
    return games, features, true_off, appear


def test_plain_design_has_no_feature_columns():
    games, _, _, _ = synthetic_games(n_games=5)
    design = Design(games, {}, [2020])
    assert design.size == 2 * design.n_players + 2
    beta = np.arange(design.size, dtype=float)
    off, dfn = design.player_values(beta)
    assert np.allclose(off, beta[: design.n_players])


def test_box_prior_recovers_weights_and_helps_rare_players():
    games, features, true_off, appear = synthetic_games()
    rng = np.random.default_rng(1)
    plain = Design(games, {}, [2020])
    boxed = Design(games, {}, [2020], features, 1, 1)
    fit_plain = fit_scope(plain, 3000.0, 0, rng)
    fit_box = fit_scope(boxed, 3000.0, 0, rng)

    assert abs(fit_box["gamma_off"][0] - 3.0) < 0.6
    rare = np.array([appear[p] < appear.max() for p in plain.players])
    truth = true_off[np.array(plain.players)]
    err_plain = np.mean((fit_plain["orapm"][rare] - truth[rare]) ** 2)
    err_box = np.mean((fit_box["orapm"][rare] - truth[rare]) ** 2)
    assert err_box < 0.5 * err_plain
