"""Forward test: does a predicted role make lineup synergy predictable for a new season?

For every target season S (all but the first), using only seasons before S:

  1. Role profile: each player's shots, threes, rim attempts and assists per 100 offensive
     possessions on the floor, over his earlier seasons with recency weight 0.6 per season
     (as for archetypes), shrunk towards the league mean.
  2. Role shifts: from earlier seasons, how each player's role differs with vs without a teammate
     of each partner archetype on the floor; the player's own shift is shrunk towards the average
     shift of his archetype with that partner.
  3. Predicted role in S = profile + sum over partner archetypes of
     (expected share of his possessions with that partner in S - his historical share) x his shift.
     Two versions of the expected share:
       lineups - the share he actually had in S (the coach's choices; not known in advance);
       roster  - from his S teammates, their known archetypes and their earlier minutes share
                 (what a scout knows when the roster is set).
  4. Synergy model: RAPM + interactions of player style features (13 features: the four role
     rates and nine stable traits from the profile) for every pair on the floor, trained on
     seasons before S with each season's own profile features.
  5. Season S is predicted with the same model and different inputs for the players' features:
       B  last season's profile (role as it was)
       C  last season's profile with the predicted role (lineups / roster version)
       D  the profile as of S (true role; an upper bound, not available in advance)
     and compared with A, the players-only RAPM. All on the same possessions, out of sample.

Also reported: how close each predicted role is to the role the player actually had in S
(players with history and >= 500 offensive possessions in S).

Usage:
  py scripts/analytics/test_role_prediction.py                  # about 10-30 min
  py scripts/analytics/test_role_prediction.py --bootstrap 200
Writes data/role_prediction_report.json; no tables.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import sys
import time

import numpy as np
from scipy import sparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from analyze_archetype_fit import ROLE, load  # noqa: E402
from analyze_synergy import Base, game_bootstrap_gain, load_labels  # noqa: E402
from common import DEFAULT_DATABASE_PATH, ROOT_DIR, connect  # noqa: E402

SEED = 20261207
DECAY = 0.6
ROLE_SHRINK_POSS = 300          # pseudo-possessions of league mean in a role profile
SHIFT_SHRINK_POSS = 1500        # effective possessions at which a player's own shift gets half weight
PLAYER_LAMBDA = 1000
SYNERGY_PLAYER_LAMBDA = 2000
INTERACTION_LAMBDAS = [5_000_000, 20_000_000]
STATIC = ["height_cm", "orb_pct", "drb_pct", "blk_pct", "stl_pct", "post_rate", "dunk_rate", "fg3_pct",
          "self_created_rate"]
MIN_ACCURACY_POSS = 500
REPORT_PATH = ROOT_DIR / "data" / "role_prediction_report.json"


def log(message: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


# ---------------------------------------------------------------- per player-season sums

def season_sums(rows, role, labels):
    """Offensive possessions and role counts per (player, team, season), plus with-partner sums.

    with_sums[(player, season, partner)] = [poss, counts...]  (partner = label of a teammate as of that season)
    """
    width = 1 + len(ROLE)
    totals = defaultdict(lambda: np.zeros(width))
    team_poss = defaultdict(float)                       # (team, season) -> offensive possessions
    on_team = defaultdict(lambda: defaultdict(float))    # (team, season) -> player -> possessions
    with_sums = defaultdict(lambda: np.zeros(width))
    zero = np.zeros(len(ROLE))
    for k, (_, season, _, off, _, _, w, team) in enumerate(rows):
        team_poss[(team, season)] += w
        present = [labels.get((p, season)) for p in off]
        for i, p in enumerate(off):
            v = np.r_[w, role.get((k, p), zero)]
            totals[(p, season)] += v
            on_team[(team, season)][p] += w
            for partner in {present[j] for j in range(5) if j != i and present[j] is not None}:
                with_sums[(p, season, partner)] += v
    return totals, team_poss, on_team, with_sums


def role_profile(totals, player, seasons_before, league_mean):
    """Decay-weighted role rates per 100 over the given seasons (latest weighted 1), shrunk to the league."""
    acc = np.zeros(1 + len(ROLE))
    for age, season in enumerate(sorted(seasons_before, reverse=True)):
        acc += DECAY ** age * totals.get((player, season), 0)
    if acc[0] <= 0:
        return None
    return 100.0 * (acc[1:] + ROLE_SHRINK_POSS * league_mean / 100.0) / (acc[0] + ROLE_SHRINK_POSS)


# ---------------------------------------------------------------- features and design

def static_features(connection):
    out = {}
    for player, as_of, features in connection.execute(
            "SELECT player_id, as_of_season_id, features_json FROM player_archetypes WHERE scope = 'profile'"):
        f = json.loads(features)
        out[(player, as_of)] = np.array([np.nan if f.get(k) is None else float(f[k]) for k in STATIC])
    return out


def interaction_matrix(rows, features):
    """Sum over ordered teammate pairs of products of standardized features, offense and defense blocks."""
    k = len(ROLE) + len(STATIC)
    pairs = [(a, b) for a in range(k) for b in range(a, k)]
    ia = np.array([a for a, _ in pairs])
    ib = np.array([b for _, b in pairs])
    diag = ia == ib
    out = np.zeros((len(rows), 2 * len(pairs)))
    zero = np.zeros(k)
    for r, row in enumerate(rows):
        for side, lineup in ((0, row[3]), (1, row[4])):
            V = np.array([features.get((p, row[1]), zero) for p in lineup])
            s = V.sum(0)
            T = np.outer(s, s) - V.T @ V
            vals = T[ia, ib]
            vals[diag] /= 2
            out[r, side * len(pairs):(side + 1) * len(pairs)] = vals
    return sparse.csr_matrix(out.astype(np.float64))


def solve(X, w, y, mask, n_players, base_size, lam_players, lam_extra):
    Xt = X[mask]
    A = (Xt.T @ sparse.diags(w[mask]) @ Xt).toarray()
    b = Xt.T @ (w[mask] * y[mask])
    pen = np.full(X.shape[1], 1e-6)
    pen[: 2 * n_players] = lam_players
    pen[base_size:] = lam_extra
    return np.linalg.solve(A + np.diag(pen), b)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--bootstrap", type=int, default=1000)
    args = parser.parse_args()
    started = time.monotonic()
    rng = np.random.default_rng(SEED)
    connection = connect(args.database, read_only=True)

    log("loading segments, shots, archetypes and profile features")
    rows7, role, offense_teams = load(connection)
    rows = [r + (t,) for r, t in zip(rows7, offense_teams)]
    labels, _, _ = load_labels(connection)
    static = static_features(connection)
    base = Base(rows7)
    seasons = base.seasons
    log(f"  {len(rows)} segments, seasons {seasons}")

    totals, team_poss, on_team, with_sums = season_sums(rows, role, labels)
    league = np.zeros(1 + len(ROLE))
    for v in totals.values():
        league += v
    league_mean = 100.0 * league[1:] / league[0]
    player_seasons = defaultdict(set)
    for (p, s) in totals:
        player_seasons[p].add(s)
    defense_team = {}
    for (team, season), players in on_team.items():
        for p in players:
            defense_team.setdefault((p, season), team)
    teams_of = defaultdict(set)
    for (team, season), players in on_team.items():
        for p in players:
            teams_of[(p, season)].add(team)

    # ---------------- role inputs per season S
    def shift_table(before):
        """Shrunk role shift per (player, partner) and the cell averages, from the given seasons."""
        raw = {}
        cell = defaultdict(lambda: [np.zeros(len(ROLE)), 0.0])
        for (p, s, partner), v in with_sums.items():
            if s not in before:
                continue
            raw.setdefault((p, partner), [np.zeros(1 + len(ROLE)), np.zeros(1 + len(ROLE))])
            raw[(p, partner)][0] += v
        for (p, partner), (wv, _) in list(raw.items()):
            tot = sum((totals.get((p, s), 0) for s in before if s in player_seasons[p]), np.zeros(1 + len(ROLE)))
            ov = tot - wv
            if wv[0] < 50 or ov[0] < 50:
                del raw[(p, partner)]
                continue
            diff = 100.0 * (wv[1:] / wv[0] - ov[1:] / ov[0])
            n_eff = 1.0 / (1.0 / wv[0] + 1.0 / ov[0])
            last = max(s for s in before if (p, s) in labels) if any((p, s) in labels for s in before) else None
            own = labels.get((p, last)) if last else None
            raw[(p, partner)] = (diff, n_eff, own)
            if own:
                c = cell[(own, partner)]
                c[0] += n_eff * diff
                c[1] += n_eff
        cell_mean = {k: v[0] / v[1] for k, v in cell.items() if v[1] > 0}
        shifts = {}
        for (p, partner), (diff, n_eff, own) in raw.items():
            prior = cell_mean.get((own, partner), np.zeros(len(ROLE)))
            weight = n_eff / (n_eff + SHIFT_SHRINK_POSS)
            shifts[(p, partner)] = prior + weight * (diff - prior)
        return shifts, cell_mean

    with_index = defaultdict(dict)
    for (p, s, partner), v in with_sums.items():
        with_index[(p, s)][partner] = v[0]

    rows_by_player_season = defaultdict(list)
    for k, r in enumerate(rows):
        for p in r[3]:
            rows_by_player_season[(p, r[1])].append(k)

    def share_prior_labels(p, s, prior_last):
        """Share of p's offensive possessions in season s with each partner archetype, partners labelled
        with their last label before s (the labels a scout would know)."""
        acc = defaultdict(float)
        total = 0.0
        for k in rows_by_player_season[(p, s)]:
            w = rows[k][6]
            total += w
            present = set()
            for q in rows[k][3]:
                if q != p and prior_last.get(q) is not None:
                    a = labels.get((q, prior_last[q]))
                    if a:
                        present.add(a)
            for a in present:
                acc[a] += w
        return {a: v / total for a, v in acc.items()} if total else {}

    def share_from_index(p, s):
        tot = totals.get((p, s))
        if tot is None or tot[0] <= 0:
            return {}
        return {partner: poss / tot[0] for partner, poss in with_index[(p, s)].items()}

    def share_roster(p, s, label_of, minutes_of):
        """Expected share with each partner archetype from the roster: P(at least one on the floor)."""
        out = defaultdict(lambda: 1.0)
        for team in teams_of[(p, s)]:
            for q in on_team[(team, s)]:
                if q == p:
                    continue
                a, m = label_of(q), minutes_of(q)
                if a is None or m is None:
                    continue
                out[a] *= 1.0 - min(m, 0.95) * 0.8      # 4 other slots out of 5: rough conditional factor
        return {a: 1.0 - v for a, v in out.items()}

    def minutes_share(q, s):
        best = None
        for team in teams_of.get((q, s), ()):
            share = on_team[(team, s)][q] / team_poss[(team, s)]
            best = share if best is None else max(best, share)
        return best

    # ---------------- features per segment row for each variant
    feats = {name: {} for name in ("actual", "B", "C_lineups", "C_roster")}
    history = np.zeros(len(rows))
    accuracy = defaultdict(list)
    change_records = defaultdict(list)
    for si, s in enumerate(seasons):
        before = set(seasons[:si])
        shifts, _ = shift_table(before) if before else ({}, {})
        rows_s = [k for k, r in enumerate(rows) if r[1] == s]
        players_s = {p for k in rows_s for p in rows[k][3] + rows[k][4]}
        prior_last = {}
        for p in players_s:
            past = [t for t in before if (p, t) in labels]
            prior_last[p] = max(past) if past else None
        per_player = {}
        for p in players_s:
            actual_role = role_profile(totals, p, [t for t in seasons[: si + 1] if t in player_seasons[p]], league_mean)
            actual_static = static.get((p, s))
            entry = {"actual": None, "B": None, "C_lineups": None, "C_roster": None}
            if actual_role is not None and actual_static is not None:
                entry["actual"] = np.r_[actual_role, actual_static]
            last = prior_last[p]
            prior_role = role_profile(totals, p, [t for t in before if t in player_seasons[p]], league_mean)
            if last is not None and prior_role is not None and (p, last) in static:
                prior_static = static[(p, last)]
                entry["B"] = np.r_[prior_role, prior_static]
                hist = defaultdict(float)
                hist_poss = 0.0
                for t in before:
                    tot = totals.get((p, t))
                    if tot is None:
                        continue
                    for partner, share in share_from_index(p, t).items():
                        hist[partner] += share * tot[0]
                    hist_poss += tot[0]
                hist = {a: v / hist_poss for a, v in hist.items()} if hist_poss else {}
                # lineups version: partners labelled with their last label before S (known in advance)
                new_lineups = share_prior_labels(p, s, prior_last)
                new_roster = share_roster(
                    p, s, lambda q: labels.get((q, prior_last.get(q))) if prior_last.get(q) else None,
                    lambda q: minutes_share(q, prior_last[q]) if prior_last.get(q) else None)
                hist_roster = defaultdict(float)
                for t in before:
                    tot = totals.get((p, t))
                    if tot is None:
                        continue
                    for a, v in share_roster(p, t, lambda q, t=t: labels.get((q, t)),
                                             lambda q, t=t: minutes_share(q, t)).items():
                        hist_roster[a] += v * tot[0]
                hist_roster = {a: v / hist_poss for a, v in hist_roster.items()} if hist_poss else {}
                for name, new, old in (("C_lineups", new_lineups, hist), ("C_roster", new_roster, hist_roster)):
                    change = np.zeros(len(ROLE))
                    for a in set(new) | set(old):
                        sh = shifts.get((p, a))
                        if sh is not None:
                            change += (new.get(a, 0.0) - old.get(a, 0.0)) * sh
                    entry[name] = np.r_[np.maximum(prior_role + change, 0.0), prior_static]
                tot_s = totals.get((p, s))
                if tot_s is not None and tot_s[0] >= MIN_ACCURACY_POSS:
                    season_role = 100.0 * tot_s[1:] / tot_s[0]
                    for name in ("B", "C_lineups", "C_roster"):
                        accuracy[name].append(np.abs(entry[name][: len(ROLE)] - season_role))
                    for name in ("C_lineups", "C_roster"):
                        change_records[name].append((entry[name][: len(ROLE)] - prior_role, season_role - prior_role))
            per_player[p] = entry
            for name in feats:
                if entry[name] is not None:
                    feats[name][(p, s)] = entry[name]
        for k in rows_s:
            n_hist = 0
            for p in rows[k][3] + rows[k][4]:
                e = per_player[p]
                if e["B"] is not None:
                    n_hist += 1
                pass
            history[k] = n_hist / 10.0
        log(f"  season {s}: features ready ({len(players_s)} players)")

    # standardize with the actual features
    allv = np.array(list(feats["actual"].values()))
    mean, sd = np.nanmean(allv, 0), np.nanstd(allv, 0)
    for name in feats:
        feats[name] = {key: np.nan_to_num((v - mean) / sd) for key, v in feats[name].items()}
    log("building the training matrix (profile features as of each season)")
    X_actual = sparse.hstack([base.X, interaction_matrix(rows, feats["actual"])]).tocsr()
    betas = {}
    beta_players = {}
    for si, s in enumerate(seasons[1:], start=1):
        train = base.row_season < s
        col = 2 * base.n + 1 + si
        b0 = solve(base.X, base.w, base.y, train, base.n, base.size, PLAYER_LAMBDA, 0)
        b0[col] = b0[col - 1]
        beta_players[s] = b0
        for lam in INTERACTION_LAMBDAS:
            b = solve(X_actual, base.w, base.y, train, base.n, base.size, SYNERGY_PLAYER_LAMBDA, lam)
            b[col] = b[col - 1]
            betas[(s, lam)] = b
        log(f"  trained models for target season {s}")
    errors = {lam: {} for lam in INTERACTION_LAMBDAS}
    tested = base.row_season > seasons[0]
    err_a = np.zeros(len(rows))
    for s in seasons[1:]:
        test = base.row_season == s
        err_a[test] = base.w[test] * (base.y[test] - base.X[test] @ beta_players[s]) ** 2
    # "as trained": every model is trained on the same kind of inputs it predicts with
    # (B on last-season profiles, C on predicted roles, D on same-season profiles)
    for name, key in (("D", "actual"), ("B", "B"), ("C_lineups", "C_lineups"), ("C_roster", "C_roster")):
        X = X_actual if key == "actual" else sparse.hstack([base.X, interaction_matrix(rows, feats[key])]).tocsr()
        for lam in INTERACTION_LAMBDAS:
            e = np.zeros(len(rows))
            e_cross = np.zeros(len(rows))
            for si, s in enumerate(seasons[1:], start=1):
                train = base.row_season < s
                test = base.row_season == s
                col = 2 * base.n + 1 + si
                b = betas[(s, lam)] if key == "actual" else solve(X, base.w, base.y, train, base.n, base.size,
                                                                     SYNERGY_PLAYER_LAMBDA, lam)
                b[col] = b[col - 1]
                e[test] = base.w[test] * (base.y[test] - X[test] @ b) ** 2
                e_cross[test] = base.w[test] * (base.y[test] - X[test] @ betas[(s, lam)]) ** 2
            errors[lam][name] = e
            errors[lam][name + "_model_D"] = e_cross
        if key != "actual":
            del X
        log(f"  evaluated variant {name}")

    report = {"generated": datetime.now().isoformat(timespec="seconds"), "per_season": {}, "gains": {},
              "role_accuracy": {}, "settings": {"decay": DECAY, "role_shrink_poss": ROLE_SHRINK_POSS,
                                                "shift_shrink_poss": SHIFT_SHRINK_POSS, "bootstrap": args.bootstrap}}
    for name, values in accuracy.items():
        v = np.array(values)
        report["role_accuracy"][name] = {"players": len(v), **{f"mae_{r}": float(v[:, i].mean()) for i, r in enumerate(ROLE)}}
    log("role accuracy (mean absolute error per 100 offensive possessions; B = last season's role unchanged):")
    for name, r in report["role_accuracy"].items():
        log(f"  {name:10s} n={r['players']}: " + ", ".join(f"{k} {r['mae_' + k]:.2f}" for k in ROLE))
    report["role_change"] = {}
    for name, recs in change_records.items():
        pred = np.array([r[0] for r in recs])
        act = np.array([r[1] for r in recs])
        out = {}
        for i, r in enumerate(ROLE):
            slope = float(np.dot(pred[:, i], act[:, i]) / max(np.dot(pred[:, i], pred[:, i]), 1e-9))
            out[r] = {"corr": float(np.corrcoef(pred[:, i], act[:, i])[0, 1]), "slope": slope,
                      "sd_predicted": float(pred[:, i].std()), "sd_actual": float(act[:, i].std())}
        report["role_change"][name] = out
        log(f"  predicted vs actual change of role, {name}: " + ", ".join(
            f"{r} r {v['corr']:+.2f} (slope {v['slope']:+.2f}, SD pred {v['sd_predicted']:.2f} vs actual {v['sd_actual']:.2f})"
            for r, v in out.items()))

    for lam in INTERACTION_LAMBDAS:
        err = dict(errors[lam], A=err_a)
        out = {}
        for subset, mask in (("all", tested), ("history_80", tested & (history >= 0.8))):
            sub = Base.__new__(Base)
            sub.__dict__.update(base.__dict__)
            sub.w = np.where(mask, base.w, 0.0)
            denom = base.w[mask].sum()
            out[subset] = {"segments": int(mask.sum())}
            for name in ("B", "C_lineups", "C_roster", "D", "B_model_D", "C_lineups_model_D", "C_roster_model_D"):
                g = float((err["A"][mask].sum() - err[name][mask].sum()) / denom)
                lo, hi = game_bootstrap_gain(sub, np.where(mask, err["A"], 0), np.where(mask, err[name], 0),
                                             args.bootstrap, rng)
                out[subset][name] = {"gain": g, "ci90": [lo, hi]}
            for name in ("C_lineups", "C_roster"):
                lo, hi = game_bootstrap_gain(sub, np.where(mask, err["B"], 0), np.where(mask, err[name], 0),
                                             args.bootstrap, rng)
                out[subset][name + "_over_B"] = {
                    "gain": float((err["B"][mask].sum() - err[name][mask].sum()) / denom), "ci90": [lo, hi]}
        report["gains"][str(lam)] = out
        log(f"interaction lambda {lam}: gains over players-only RAPM (90 % CI)")
        for subset, o in out.items():
            log(f"  {subset} ({o['segments']} segments)")
            for name in ("B", "C_lineups", "C_roster", "D", "B_model_D", "C_lineups_model_D", "C_roster_model_D"):
                log(f"    {name:18s} {o[name]['gain']:+.2f} ({o[name]['ci90'][0]:+.2f} .. {o[name]['ci90'][1]:+.2f})")
            for name in ("C_lineups", "C_roster"):
                v = o[name + "_over_B"]
                log(f"    {name} over B {v['gain']:+.2f} ({v['ci90'][0]:+.2f} .. {v['ci90'][1]:+.2f})")
    report["runtime_minutes"] = (time.monotonic() - started) / 60
    REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    log(f"written {REPORT_PATH}; done in {report['runtime_minutes']:.0f} min")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
