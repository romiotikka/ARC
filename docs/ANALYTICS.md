# ARC analytics layer

Derived tables built from the analytics tables (`events`, `player_games`,
`lineup_segments`). They never change source or identity data and can be dropped
and rebuilt at any time. A rebuild of the database (`rebuild_arc.mjs`) creates
them empty; run the pipeline afterwards:

```
py scripts/identity/enrich_players_from_basket.py --apply   # player height, birth date, nationality, position
py scripts/analytics/run_all.py                             # everything below, ~1-2 min
```

Requires `numpy` (see `requirements.txt`). Tests: `py -m pytest tests/test_analytics.py`.

## Pipeline

| Step | Script | Tables / views |
|---|---|---|
| 1 | `build_possessions.py` | `possessions`, `possession_segments` |
| 2 | `build_shot_tags.py` | `shot_tags` |
| 3 | `build_player_stats.py` | `player_game_stats`, `team_game_stats`; views `v_player_team_season`, `v_player_season`, `v_player_season_rates`, `v_player_on_off`, `v_team_season`, `v_player_season_shooting` |
| 4 | `build_assists.py` | `assist_links`, `player_game_playmaking`, `assist_pairs`; view `v_player_season_playmaking`; report `data/assist_report.json` |
| 5 | `build_rapm.py` | `player_rapm` |
| 6 | `validate_analytics.py` | `stat_stabilization`, view `v_player_season_shrunk`, report `data/analytics_validation.json` |
| 7 | `build_archetypes.py` | `player_archetypes`, view `v_player_archetype_current` |
| 8 (separate, about 4 h with 7 leagues) | `analyze_synergy.py` | `synergy_pairs`, `synergy_player_partners`, report `data/synergy_report.json` |
| 9 (separate, about 15 min) | `analyze_archetype_fit.py` | `archetype_fit`, `data/archetype_fit.json`, heatmap page `data/archetype_fit.html` |
| 10 (separate, about 1.5 h) | `analyze_synergy_parts.py` | `synergy_pair_parts`, `synergy_player_partner_parts`, report `data/synergy_parts_report.json` |
| 11 (separate, about 10 min) | `test_role_prediction.py` | report `data/role_prediction_report.json` (a test; no tables) |
| 12 (separate, about 3 h with 7 leagues) | `test_synergy_split_half.py` | report `data/synergy_split_half_report.json` (a test; no tables) |

Each script has `--dry-run` (build and validate, write nothing). Each replaces only
its own tables; `build_possessions.py` also drops `shot_tags`, which points at
possession ids (step 2 rebuilds it).

Steps 8-10 read the archetype labels of step 7 and record a fingerprint of them in `analytics_inputs`
(output table -> labels sha256). Step 9 compares its cells with `synergy_pairs` only if both were built
from the same labels; otherwise it logs that the synergy model is stale or missing and leaves the
comparison out. So after rebuilding archetypes, run step 8 before step 9.

## Event order

All steps use the lineup reconstructor's order: logical period (1-4, OT1 = 5,
OT2 = 6, ...), clock descending with hundredths, then action number. Lineup
segments are located by position in that order.

## Possessions

A team owns the ball when it shoots (field goal or free throw), turns the ball
over or rebounds. A possession ends when the owner changes or the period ends.

* Offensive rebound: same possession.
* And-one free throw: same possession as the made basket.
* Technical-type free throws (technical, coach/bench technical, disruptive): no
  change of owner; points go to `points` or `defense_points` of the current
  possession (or the first possession of the period when shot before it).
* Held / lodged ball: no change by itself; the next owner event decides.
* `start_type`: `period_start`, `opp_made_fg`, `opp_made_ft`, `def_rebound`,
  `steal`, `dead_ball_turnover`, `jumpball`, `other` (ball changed hands with no
  recorded cause, ~0.2 %).
* `end_type`: `made_fg`, `made_ft`, `def_rebound`, `turnover`, `period_end`, `other`.
* Garbage time: possession starts in the last 2:00 of the final period with a
  margin of 25 or more.

Validation (every run): the possessions' points of both teams equal the final
score in every game; a failing game is not written.

`possession_segments` splits a possession wherever either five changes (usually
during free throws). Points go to the fives on the floor when scored; the
possession is counted once, for the fives on the floor at its end
(`ends_possession = 1`).

## Shot tags

From LiveStats x/y (0-100 on a 28 x 15 m FIBA court, nearest basket):
`distance_m` and `zone` = `rim` (<= 1.5 m), `paint`, `midrange`, `corner3`
(<= 3.0 m from the baseline and >= 5.5 m from the centre line), `above_break3`.
2pt/3pt always follows the official label. Context: `seconds_into_possession`,
`is_transition` (defensive rebound or steal and shot within 8 s), `is_second_chance`,
`is_putback` (own offensive rebound within 3 s), `is_assisted`, `is_blocked`,
`is_clutch` (last 5:00 of 4th/OT, margin <= 5 before the shot), `is_garbage_time`,
`margin_before`. LiveStats' own `fastbreak` / `2ndchance` qualifiers are kept as
`ls_fastbreak` / `ls_second_chance` for comparison.

## Player and team stats

`player_game_stats` holds the box score, time on floor (`seconds_on`, from
lineups), possessions on the floor (`off_poss`, `def_poss`) and team/opponent
events while on the floor (`*_on`), which are the denominators of the rate stats:

| Stat | Formula |
|---|---|
| TS% | PTS / (2 (FGA + 0.44 FTA)) |
| eFG% | (FGM + 0.5 3PM) / FGA |
| USG% | (FGA + 0.44 FTA + TOV) / team (FGA + 0.44 FTA + TOV) on floor |
| AST% | AST / (team FGM on floor - FGM) |
| TOV% | TOV / (FGA + 0.44 FTA + TOV) |
| ORB% / DRB% | OREB / (team OREB + opp DREB on floor), DREB / (team DREB + opp OREB on floor) |
| STL% | STL / defensive possessions on floor |
| BLK% | BLK / opponent 2PA on floor |
| On-court ratings | 100 x points for / against per possession on the floor |
| On/off | on-court net rating minus the team's net rating with the player off the floor |

Team four factors (`v_team_season`): eFG%, TOV% (per possession), ORB%, FT rate
(FTM / FGA), offense and defense.

## Assists: who assisted whom (`assist_links`, `assist_pairs`)

Every assist is linked to the basket it set up through the assist event's `previousAction`
(2026-12-11 on the ELBL snapshot: 43,423 of 43,423 linked; per player-game identical to the box score).
90 % go to field goals; 10 % to free throws: the passer is credited when the shooter is fouled and
scores from the line, and LiveStats links those to the first made free throw of a 2- or 3-shot trip.
Assist points = the basket's points, or the made free throws of that trip (and-ones are not assist
points); 2.33 points per assist.

`v_player_season_playmaking` (per 100 offensive possessions, shrunk like `v_player_season_shrunk`):

| Stat | Definition | k (split half) | Year to year r |
|---|---|---|---|
| `ast_pts_per100` | points from his assists | 117 poss | 0.85 |
| `points_created_per100` | own points + assist points (an assisted basket counts for both players) | 109 poss | 0.74 |
| `ast_3pt_share`, `ast_rim_share` | where his field-goal assists end up | 55 / 79 assists | 0.34 / 0.21 |
| `assisted_pts_share` | share of his own points that were assisted (free-throw trips included) | 30 pts | 0.76 |
| `pts_per_ast`, `ast_corner3_share`, `ast_ft_share`, `ast_transition_share` | descriptive, unshrunk | | |
| `teammates_assisted`, `top_target_share` | how many teammates he assisted; share of his assists to the most frequent one | | |

Volume (assist points) is as stable as AST%; where the assists go (threes vs rim) is much less
stable from season to season, i.e. it depends on the teammates.

### Passer-scorer chemistry (`assist_pairs`)

Per team-season and ordered pair, `assists(A -> B) ~ Poisson(shared_off_poss * exp(passer_A + scorer_B))`:
the passer effect is how much A assists anybody, the scorer effect how much B finishes anybody's
passes, and the shared offensive possessions (from the lineups) how long they are on the floor together.
`chemistry` is the ratio of actual to expected assists, shrunk towards 1 by empirical Bayes
(multipliers Gamma(s, s), s from the league's over-dispersion: `(assists + s) / (expected + s)`).

First run (2026-12-11, ELBL, 90 team-seasons, 17,149 pairs):

| Check | Result |
|---|---|
| over-dispersion beyond the passer and scorer effects | chi2 / df 1.06: chemistry multiplier SD 0.14 (s = 50 assists) |
| split half (whole games, one draw per game, model fitted in each half; >= 3 expected per half) | r = 0.11 (90 % CI 0.06 .. 0.15), 1,305 pairs; same pipeline on data simulated without chemistry: r = 0.00 |
| season to season (same pair and team, >= 5 expected each season) | r = 0.16 (-0.00 .. 0.28), 215 pairs |

Reading: pairs that find each other more (or less) often than the two players' tendencies predict do
exist, but the effect is small (about +/- 14 %) and a single pair's season is mostly noise: with 25
expected assists the shrunk value keeps only a third of the observed deviation. Use `chemistry`, not
`chemistry_raw`. Open question: how much of it is role complementarity (e.g. a passing guard and a rim
runner) rather than chemistry between the two players.

## Shrinkage (`v_player_season_shrunk`)

Raw rates from small samples are mostly noise. `validate_analytics.py` measures
for each stat the split-half reliability r at half-season sample size n and the
stabilization constant k = n (1 - r) / r: the sample size at which the stat is
half signal, half noise. The view reports

    stat = (numerator + k * league_mean) / (denominator + k)
    stat_reliability = denominator / (denominator + k)

and the unshrunk `stat_raw`. Rank and compare players on the shrunk values and
show the reliability next to them.

## RAPM (`player_rapm`)

Ridge regression on possession segments (garbage time excluded):
`100 * points = intercept + home + offense coefficients of the 5 attackers +
defense coefficients of the 5 defenders`, weighted by the segment's share of a
possession. `orapm` = offense coefficient, `drapm` = minus the defense
coefficient (positive = good), `rapm = orapm + drapm`, in points per 100
possessions relative to an average player.

* `lambda` chosen by 5-fold cross-validation holding out whole games.
* Uncertainty: bootstrap over whole games (default 200 resamples); `rapm_se` and
  a 90 % interval `rapm -/+ 1.645 rapm_se`. Percentile intervals are not used
  because ridge estimates are biased towards 0.
* Scopes: `season` (one model per league-season) and `multi` (all seasons of a
  league, older seasons weighted 0.6 per season of age, season intercepts).
* Caveat: the interval describes the variability of the shrunk estimate, not the
  uncertainty about a player's true value. Players with few possessions get
  estimates pinned near 0 with narrow intervals; read `off_poss`/`def_poss` with
  every number.

### Box-score prior (`--prior box`, default)

Plain RAPM shrinks every player towards 0 (league average). With `--prior box` each
coefficient is split into a box-score part and a residual,
`offense_i = gamma_off . f_off(i) + u_off(i)` (defense likewise), and only the residual
is penalized, so a player is shrunk towards what his box score predicts. Features are
the shrunk season rates, standardized within the league-season:

* offense: USG%, TS%, scoring = USG% x (TS% - league TS%), AST%, TOV%, ORB%, FT rate,
  3PA rate (shrunk with k = 50 FGA)
* defense: DRB%, STL%, BLK%, fouls per 100 (shrunk with k = 300 possessions)

The weights `gamma` are fitted from the lineup data in the same regression
(unpenalized columns with the sum of the five attackers' or defenders' features), so
there is no separately fitted prior and no circularity. Players with lots of
possessions barely move; low-minute players get a box-score-based estimate instead of
~0. `--prior none` gives plain RAPM.

`test_rapm_prior.py` fits plain and box RAPM on seasons up to t and scores the
prediction of season t+1 possession segments (overall and on segments with low-sample
players), with a game bootstrap of the difference. Report:
`data/rapm_prior_report.json`. Result on 4 leagues (2026-12-13, 4,688 test games): share
of the baseline error removed, plain vs box, season scope 0.105 % vs 0.121 %
(difference 90 % [+0.006, +0.027]), multi-season scope 0.134 % vs 0.159 % (difference
90 % [+0.015, +0.034]). The prior helps most for low-minute players; it is not better in
every league-season (PLK is mixed). Fitted weights are stable in sign: offense rises with
AST%, TS%, ORB%, USG%, 3PA rate and falls with TOV%; DRB%, STL% and BLK% lower points
allowed. Hence box is the default.

## Archetypes (`player_archetypes`)

Every player gets a primary and a secondary archetype from his style, never from
his impact (RAPM is shown next to it, not inside it).

* **Profile, not one season.** Rates are pooled over all seasons up to the season
  in question, each older season weighted 0.6 per year of age, and shrunk with the
  stabilization constants. `scope = 'season'` keeps the single-season label to show
  how a player was used that year.
* **Functional position.** `guard` also covers ball handlers up to 201 cm (AST%
  >= 20 %) who are among the two tallest < 35 % of their minutes and do not
  rebound like forwards (e.g. Bernard, Kasper Suurorg). `big`: 205 cm+, or one of the two tallest players on
  the floor for at least 55 % of his minutes (ties share the slot) *and* either
  rebounding and shot blocking at least average for players 196 cm+ or stretch-big
  shooting (>= 40 % threes, >= 5.5 3PA/100). Being tall in small lineups is not
  enough. `guard`: under
  196 cm and almost never among the two tallest. Everyone else: `wing`. This
  separates a 3/4 from a 4/5 of the same height and style; LiveStats' listed
  positions are inconsistent and are not used.
* **Rules** (definitions agreed with the domain expert, per-game thresholds turned
  into minute-independent rates):

| Group | Archetype | Rule (shrunk rates) |
|---|---|---|
| big | Stretch big | >= 40 % of FGA from three, >= 5.5 3PA/100, 3P% >= .30 |
| big | Rim runner | < 25 % threes; above-the-rim finishing (dunks, alley-oops, tip-ins) above the position average and at least as distinctive as post play |
| big | Back-to-the-basket big | < 25 % threes; post moves (hooks, turnarounds, fadeaways within 5 m) dominate |
| big | Passing big | >= 6 assists per 100 possessions (~3.5 per game for a big playing 25-30 min) |
| guard | Floor general | AST% >= 25 % and AST% / USG% >= 1.2 |
| wing | Point forward | AST% >= 24 % |
| guard, wing | Pure scorer | AST% / USG% < 0.9 (low assists for the volume) and either USG% >= 24 % or points per 100 possessions at least 1 SD above the position, not from catch-and-shoot shooting |
| guard, wing | Shooter | >= 50 % of FGA from three, >= 55 % of makes assisted, AST% < 20 % |
| guard, wing | 3-and-D | Shooter style plus defence in the top quarter of the position (defensive RAPM, STL% or BLK% at or above the 75th percentile) |
| guard, wing | Slasher | < 45 % threes, rim rate and FT rate above the position |
| guard, wing | Off-the-dribble shooter | >= 45 % of FGA from three, < 50 % of makes assisted |
| guard | Pass-first guard | usage below the position, AST% / USG% >= 1.2 |
| guard | Scoring guard | USG% >= 18 %, AST% < 17 %, not a shooter |
| guard | Combo guard | AST% >= 17 % and USG% >= 18 % (generic) |
| guard, wing | Lockdown defender | defensive RAPM (multi-season) in the top quarter of the position, its 90 % interval above zero, at least 1,500 defensive possessions behind the estimate, usage below the position average and offensive RAPM < +1 (a scorer who also defends is two-way); primary only when no specific role fits (in place of Combo guard, Role player, Hustler or Versatile forward), otherwise the preferred secondary label |
| any | Two-way guard / forward / big | defensive RAPM >= +1.5 with RAPM interval low end > -1; not given to a lockdown defender |
| any | Hustler | usage and scoring clearly below the position, offensive rebounds above it and steals or fouls drawn above it; primary only for wings/bigs with no specific role, otherwise secondary |
| any | Role player | usage and scoring clearly below the position, no specific role; for wings/bigs also no rebounding, defensive or passing number that stands out |
| any (secondary) | Shot blocker | BLK% >= 3 % and clearly above the position |
| big (secondary) | Rim runner | a stretch big who also finishes above the rim (dunk rate above the position) |
| big (secondary) | Rim protector | BLK% in the top 15 % of bigs and DRB% above the position average |
| any (secondary) | Glass cleaner | ORB% and DRB% both in about the top 20 % of the position |
| any (secondary) | Foul magnet | FTA rate in the top 10 % of the league |
| any (secondary) | Midrange specialist | share of midrange shots in the top 10 % of the league |
| any (secondary) | Transition player | share of shots in transition in the top 10 % of the league and points per transition shot (shrunk, k = 100 shots) above average |
| any (secondary) | Bench scorer | started fewer than 30 % of his games, usage in the top 25 % of the league |

Fallbacks: Versatile big, Versatile forward, Combo guard. The primary label is the
first match in the order above. The secondary label is another specific role if one
fits, otherwise a specialty tag (bench scorer, rim protector, glass cleaner, shot
blocker, foul magnet, transition player, midrange specialist), otherwise a generic or two-way label. `fg3_quality` is
the probability that the player's true 3P% is above the league mean.

Check against the expert's labels (2026-12-06):

* 26 players used to set the rules: all match the label or an alternative the
  expert accepted (in-sample, not an accuracy measure).
* 13 further players labelled afterwards and not used before the check
  (out-of-sample): 10 of 13 matched as primary or secondary label (77 %, 95 %
  interval roughly 50-92 %), 8 of 13 as primary. Two misses (Suvi, Kajupank)
  exposed rule flaws that were then fixed (rim runner decided by dunks vs post
  moves; stretch-shooting 4/5s count as bigs), so they are no longer out-of-sample.
* A player's profile keeps the same primary archetype from one season to the next
  in 61 % of cases (single-season labels: 43 %) with the current set of roles.

### Why lockdown defence rests on defensive RAPM

Play-by-play does not record who guarded whom, so individual matchup defence cannot be measured.
Year-to-year correlations of on/off differences (players with >= 600 defensive possessions in
consecutive seasons, n = 273; 96 who changed team) show that opponent-based on/off numbers are noise
at the player level: opponent FG% r = 0.04 (team changers 0.03), opponent points per possession
r = 0.01 (0.06), opponent turnovers r = 0.17 (0.16). Steals and blocks per possession are stable
(r = 0.65 and 0.80) but describe a style, not stopping power. The label therefore requires
multi-season defensive RAPM with a 90 % interval that excludes zero.

## Synergy (`synergy_pairs`, `synergy_player_partners`)

`analyze_synergy.py` extends the RAPM model with archetype pairs: for every possession segment,
each unordered pair of primary archetypes among the attackers gets an offense column and each pair
among the defenders a defense column. A pair effect is what the pair adds (points per 100
possessions) beyond the two players' own RAPM. Pair effects have their own ridge penalty, so a pair
with little evidence stays near 0 (no synergy).

Individual deviations: one column per (player, archetype of a teammate, side). It measures whether a
player does better or worse with that kind of teammate than his archetype does on average; shrunk
towards 0 with its own penalty and fitted with LSQR (column scaling gives each block its penalty).

Validation in the run (all out of sample, whole games held out):

- gain of player + pair model over the player-only model, 90 % interval from a game bootstrap;
- permutation test: labels shuffled between players of the same season;
- the same with impact-based labels (Two-way, Lockdown defender come from RAPM) replaced;
- forward test: train on earlier seasons, test on the next one, with labels from earlier seasons
  only and with labels as of the target season.

Results of the full run (2026-12-07: 499 shuffles, 1000 bootstrap resamples, 63 min):

| Test | Gain in CV MSE (90 % CI) |
|---|---|
| pairs over players (5-fold) | +3.4 (+1.3 .. +5.4), 3.6 % of what RAPM adds over intercepts |
| permutation, 499 shuffles | shuffled mean -0.4, max +2.1; p = 0.002 |
| without impact labels | +2.7 (+0.8 .. +4.9); permutation p = 0.008 (124 shuffles) |
| forward, labels as of target season | +5.6 (+3.1 .. +7.8); without impact labels +4.9 (+2.5 .. +7.2) |
| forward, labels from earlier seasons only | -0.1 (-2.0 .. +1.9) |
| individual deviations over pairs | none at any penalty (best +0.00, CI -0.03 .. +0.03) |

Strongest pairs with at least 3,000 possessions on each side (net per 100, 90 % CI):
Floor general + Rim runner +2.2 (+1.5 .. +3.0), Floor general + Pure scorer +1.9 (+1.1 .. +2.7),
3-and-D + Rim runner +1.8 (+1.0 .. +2.6); weakest: Role player + Stretch big -1.7 (-2.4 .. -1.0),
3-and-D + Shooter -1.5 (-2.3 .. -0.7), Combo guard + Shooter -1.3 (-2.1 .. -0.5).

Reading (revised 2026-12-07 after the role-prediction test below): every test that uses labels
from the same season as the outcome (5-fold CV, permutation, forward with labels as of the target
season) can be inflated by leakage: a season's labels are computed from the same games whose results
are predicted, so a player's good or bad stretch moves both his label and the outcome. The permutation
test does not guard against this. The leak-free test is labels from earlier seasons only: -0.1 over all
lineups, but +3.8 (-0.8 .. +8.6) on lineups where at least 8 of the 10 players have a label from an
earlier season (44,434 segments). Synergy is therefore plausible and the direction is consistent across
methods, but not yet proven out of sample; more seasons and leagues are needed. Individual deviations
are not detectable with this data: a player is treated as his archetype. Single pair estimates have
wide intervals; 52 of 173 pairs exclude 0 at 90 %, against about 17 expected by chance.
`synergy_player_partners` is written but its values are shrunk to about 0 because cross-validation
picked the largest penalty; do not use it for decisions.

Five leagues (2026-12-14: EstLat, BNXT, PLK, Romania, Slovakia; 1.21 M segments, 3,792 players,
6,510 games; reduced resampling: 49 shuffles, 200 bootstrap resamples, 20 for individual deviations;
124 min):

| Test | Gain in CV MSE (90 % CI) |
|---|---|
| pairs over players (5-fold) | +5.3 (+4.2 .. +6.3), 7.4 % of what RAPM adds over intercepts |
| permutation, 49 shuffles | shuffled mean +0.3, max +1.1; p = 0.02 (the smallest possible with 49) |
| without impact labels | +4.4 (+3.3 .. +5.3); permutation p = 0.05 (19 shuffles) |
| forward, labels as of target season (leaks) | +14.1 (+12.4 .. +15.7); without impact labels +12.3 |
| **forward, labels from earlier seasons only (leak-free)** | **+3.3 (+2.4 .. +4.1)**; by season +3.5, +4.3, +3.3, +3.3, -1.4 (2026-27, season in progress) |
| individual deviations over pairs | at most +0.1 (+0.01 .. +0.24) at one penalty, 0 at the others |

Strongest pairs (at least 3,000 possessions each side, net per 100, 90 % CI): Pure scorer + Pure scorer
+4.5 (+3.7 .. +5.3), Floor general + Pure scorer +2.9 (+2.2 .. +3.6), Pure scorer + Two-way forward
+2.7, 3-and-D + Floor general +2.5; weakest: Shooter + Versatile forward -2.8 (-3.5 .. -2.1),
Role player + Slasher -1.5, Role player + Shooter -1.3. 79 of 221 pairs exclude 0 (about 22 by chance).

Reading (2026-12-14): with five leagues the leak-free forward test, which was -0.1 with three, is
+3.3 and excludes 0; four of the five complete seasons show a gain of +3 to +4. Together with the
split-half test (+2.5, p = 0.01) archetype synergy now passes both leak-free tests: archetype pairs
measured from past seasons predict next season's lineup results beyond the players' own RAPM.
The leaky same-season numbers (+5 to +14) still overstate it. Individual deviations remain undetectable.

Seven leagues (2026-12-15: the five above plus Finland and LKL; 1.51 M segments, 4,404 players,
8,034 games; same reduced resampling; 245 min):

| Test | Gain in CV MSE (90 % CI) |
|---|---|
| pairs over players (5-fold) | +4.6 (+3.7 .. +5.6), 6.6 % of what RAPM adds over intercepts |
| permutation, 49 shuffles | shuffled mean +0.3, 95th percentile +0.9, max +1.1; p = 0.02 (the smallest possible with 49) |
| without impact labels | +4.0 (+3.0 .. +4.9); permutation p = 0.05 (19 shuffles, the smallest possible) |
| forward, labels as of target season (leaks) | +13.7 (+12.2 .. +15.1); without impact labels +12.2 |
| **forward, labels from earlier seasons only (leak-free)** | **+3.1 (+2.3 .. +3.9)**; by season +4.2, +4.3, +2.7, +2.6, -0.2 (2026-27, season in progress) |
| individual deviations over pairs | at most +0.2 (+0.08 .. +0.30) at one penalty, about 0 at the others |

Strongest pairs (at least 3,000 possessions each side, net per 100, 90 % CI): Pure scorer + Pure scorer
+4.4 (+3.7 .. +5.1), 3-and-D + Floor general +2.6 (+1.9 .. +3.4), Floor general + Pure scorer +2.3,
Back-to-the-basket big + Floor general +2.2, Two-way guard + Versatile forward +2.2; weakest: Shooter +
Versatile forward -2.5 (-3.2 .. -1.8), Role player + Slasher -1.4, Role player + Shooter -1.1, Pure scorer +
Shooter -0.9. 89 of 221 pairs exclude 0 (about 22 by chance).

Reading (2026-12-16): two more leagues leave the leak-free forward gain where it was (+3.1 vs +3.3; the
intervals overlap almost entirely) and the in-progress season is no longer clearly negative (-0.2 vs
-1.4). The strongest and weakest pairs are the same, in the same order, with slightly smaller sizes.
Compare like with like: the "without impact labels" CV gain (+4.0) is a same-season number and is not
the leak-free result; the leak-free numbers are the forward test above and the split-half test.

## Synergy parts (`synergy_pair_parts`, `synergy_player_partner_parts`)

`py scripts/analytics/analyze_synergy_parts.py [--league N] [--quick] [--dry-run]`

Splits synergy into what it is made of, so a coach can see what a combination gains and what it gives up.
Parts, per 100 possessions of the lineup: points, field-goal attempts, threes attempted, rim attempts,
free throws, turnovers, offensive rebounds, assisted makes. Shot tags and events are assigned to possession
segments by action range.

1. **Archetype × archetype** (`synergy_pair_parts`): same ridge model as Synergy (players + archetype
   pairs), fitted once per part, for offense (`side = 'off'`: what the pair's team gets) and defense
   (`side = 'def'`: what the opponent gets; positive = the opponent gets more). 90 % intervals from a
   20-group game jackknife with a t quantile. The pair penalty per part is the one chosen by the backtest
   (step 2), not by same-season CV, which leaks and picks penalties that are too small.
2. **Backtest**: train on seasons up to t, predict t+1 with archetype labels from seasons up to t only.
   The pair penalty for each season pair is chosen on the other season pairs (nested), so the reported gain
   is not tuned on its own test. Subsets: all lineups, lineups with a combination new to the model, known
   combinations, lineups where at least 8 of 10 players have a label from an earlier season.
3. **Player × partner archetype** (`synergy_player_partner_parts`): from out-of-fold residuals of the
   players-only model, a player's raw difference with each partner archetype, shrunk towards his own
   archetype's average (`type_average`) with weight tau² / (tau² + se²); `estimate` is the shrunk value,
   `weight` how much the player's own record counts.

Results (2026-12-14, five leagues, 1.21 M segments, 38 min). Backtest, gain in MSE over players-only RAPM
(90 % game-bootstrap CI):

| Part | All lineups (1.01 M segments) | Lineups with labelled players (150 k) | Pair penalty |
|---|---|---|---|
| points | **+1.9 (+1.1 .. +2.6)** | **+4.0 (+1.7 .. +6.3)** | 320,000 |
| threes attempted | **+1.3 (+1.1 .. +1.5)** | **+1.9 (+1.4 .. +2.4)** | 80,000 |
| turnovers | +0.07 (+0.03 .. +0.10) | +0.24 (+0.12 .. +0.37) | 80,000 |
| shots, rim, free throws, off. rebounds, assisted makes | about 0 | about 0 | |

Same-season CV gains are positive for every part (points +5.3, threes +1.3, free throws +1.1, rim +0.6,
shots +0.6) but leak; only points, threes and (slightly) turnovers carry over to a new season.

Largest effects with at least 3,000 possessions (offense, per 100, shrunk):
points: Floor general + Pure scorer +0.85, Pure scorer + Pure scorer +0.72, Shooter + Versatile forward -0.51,
Slasher + Versatile forward -0.35; threes: Off-the-dribble shooter + Shooter +0.71, Shooter + Shooter +0.64,
Slasher + Slasher -0.65, Slasher + Versatile forward -0.61. Values are heavily shrunk (the backtest
prefers a large penalty), so they understate the size and the jackknife intervals only describe the
shrunk estimate; read them as direction and ranking.

Individual level: the shrink weight is about 0 for almost every player and part (median 0; rim 0.29), and
a player's difference with a partner archetype in odd games does not predict even games (r between -0.10
and +0.08). `estimate` is therefore effectively the player's archetype average. What does repeat for a
player is his role shift with each partner archetype (see Archetype fit).

Seven leagues (2026-12-15, 1.51 M segments, 79 min). Backtest, gain in MSE over players-only RAPM
(90 % game-bootstrap CI):

| Part | All lineups (1.27 M segments) | Lineups with labelled players (220 k) | Pair penalty |
|---|---|---|---|
| points | **+2.2 (+1.5 .. +2.9)** | **+5.5 (+3.8 .. +7.2)** | 320,000 |
| free throws | **+2.4 (+2.2 .. +2.7)** | **+3.0 (+2.4 .. +3.6)** | 320,000 |
| threes attempted | **+1.5 (+1.3 .. +1.7)** | **+1.8 (+1.3 .. +2.3)** | 80,000 |
| assisted makes | +0.55 (+0.44 .. +0.65) | +1.2 (+0.9 .. +1.4) | 80,000 |
| rim attempts | +0.52 (+0.30 .. +0.72) | +0.8 (+0.3 .. +1.4) | 80,000 |
| turnovers, off. rebounds | about +0.1 | about +0.2 | |
| shots | about 0 | about 0 | 1,280,000 |

New with seven leagues: free throws, assisted makes and rim attempts now also carry over to a new season
(with five they were about 0); points and threes still lead. On lineups made only of combinations the
model has already seen, the points gain is smaller and its interval includes 0 (+1.5, -0.1 .. +3.2):
most of the forward gain comes from applying archetype pairs to new combinations, which is what the model
is for. Largest offensive effects (at least 3,000 possessions, shrunk): points Floor general + Pure scorer
+0.78, Pure scorer + Pure scorer +0.77, Shooter + Versatile forward -0.56; threes Shooter + Shooter +0.92,
Floor general + Shooter +0.74, Slasher + Slasher -0.77; free throws Pure scorer + Slasher +0.22,
Slasher + Slasher +0.22, Shooter + Versatile forward -0.24.

Individual level unchanged: shrink weight about 0 for every part except rim (median 0.24), and odd vs even
games r between -0.12 and +0.06.

## Archetype fit (`archetype_fit`)

`analyze_archetype_fit.py` is the descriptive counterpart of the synergy model. For every
(own archetype, partner archetype) cell it compares a player's possessions with at least one teammate
of the partner archetype on the floor against his possessions without one:

- impact: lineup result beyond the RAPM of the ten players (cross-fitted residuals: each game's
  residual comes from a players-only RAPM that never saw that game), per 100 possessions, offense,
  defense (points prevented) and net;
- role: the player's own field-goal attempts, threes, rim attempts and assists per 100 offensive
  possessions.

Intervals are 90 % from a game bootstrap; cells need 3,000 possessions with and without. The page
`data/archetype_fit.html` shows the matrix for each measure, with the synergy model's pair effect
alongside.

First run (2026-12-07, 242 cells, 200 resamples):

| Check | Result |
|---|---|
| net impact cells with an interval excluding 0 | 33 (about 24 by chance) |
| A with B vs B with A, net | r = 0.31 |
| agreement with the synergy model's pair effects, net | r = 0.70, same sign 78 % |
| role cells with an interval excluding 0 | shots 111, threes 111, rim 87, assists 91 |

Individual level (one player and one partner archetype over the player's career, at least 300
possessions with and without in each half, 1,193 pairs; odd vs even games):

| Measure | r | Player's own part (cell average removed), r |
|---|---|---|
| impact: net / offense / defense | -0.08 / -0.13 / -0.03 | -0.13 / -0.14 / -0.04 |
| role: shots / threes / rim / assists | 0.40 / 0.37 / 0.24 / 0.30 | 0.34 / 0.34 / 0.22 / 0.24 |

Five leagues (2026-12-14, 355 cells): net impact cells excluding 0: 75 (about 36 by chance);
A with B vs B with A r = 0.39; agreement with the synergy model r = 0.36, same sign 65 % (lower than
before; at that point `synergy_pairs` still held the three-league run). Individual
level, odd vs even games: impact net r = -0.05 (own part -0.06), role shots 0.36, threes 0.31, rim 0.23,
assists 0.25 (own parts 0.32 / 0.27 / 0.21 / 0.21). Same picture as with three leagues.

Seven leagues (2026-12-15, 379 cells, 1,000 resamples): net impact cells excluding 0: 80 (about 38 by
chance); offense 53, defense 48; role cells shots 229, threes 219, rim 194, assists 179. A with B vs B with
A r = 0.27; agreement with the seven-league synergy model r = 0.55, same sign 74 % (a first run
compared against the five-league `synergy_pairs` by mistake and got 0.46 / 70 %; the label fingerprint
check now prevents that). Individual level, odd vs even games:
impact net r = -0.06 (own part -0.08), role shots 0.38, threes 0.32, rim 0.21, assists 0.27 (own parts
0.33 / 0.29 / 0.19 / 0.22). Same picture again.

Reading: how much a partner archetype helps is an archetype-level effect that the raw with/without
numbers and the synergy model agree on; a single player's impact difference with a partner archetype
does not repeat (noise). What does repeat at the player level is the change in his role: how much he
shoots, from where and how much he passes next to each partner archetype.

## Role prediction test (`test_role_prediction.py`)

Question: does predicting a player's role for a new season make lineup synergy predictable in advance?
For each target season, using only earlier seasons: role profile (shots, threes, rim attempts,
assists per 100 offensive possessions, recency weight 0.6, shrunk), plus the player's shift with each
partner archetype (shrunk to his archetype's average shift) times the change in how often he is on the
floor with that partner (from the season's lineups, or estimated from the roster and teammates' earlier
minutes). Synergy model: RAPM + interactions of 13 style features for every pair on the floor.

First run (2026-12-07, 200 resamples; gains in CV MSE over players-only RAPM, interaction penalty 2e7):

| Inputs (model trained on the same kind of inputs) | All lineups | Lineups with >= 80 % players with history |
|---|---|---|
| B: last season's profile | +0.4 (-1.6 .. +2.1) | +4.0 (-1.4 .. +7.9) |
| C: predicted role, lineups version | +0.3 (-1.9 .. +2.4) | +3.9 (-1.3 .. +8.9) |
| C: predicted role, roster version | +0.3 (-1.7 .. +2.3) | +3.9 (-0.1 .. +8.1) |
| D: profile as of the target season (leaks) | +5.7 (+3.8 .. +7.8) | +7.8 (+2.8 .. +12.2) |

Role accuracy (players with history and >= 500 offensive possessions in the target season, n = 402):
predicting the change of role from partner shifts correlates only weakly with the actual change
(r = 0.11 shots, 0.14 threes, 0.02 rim attempts, 0.17 assists) and overshoots it (slope 0.2-0.4), so
the predicted role is slightly less accurate than last season's role unchanged (mean absolute error,
shots per 100: 2.40 vs 2.25).

A model trained on same-season profiles and applied to last season's profiles does clearly worse than
RAPM alone (-2.8 .. -7.9): same-season profiles carry information about that season's results, which is
why D is not a usable upper bound and why same-season label tests overstate synergy (see Synergy).

Reading: partners explain little of how a player's role changes from one season to the next (minutes,
team and development matter more); the predicted role adds nothing over last season's profile. For
lineups of players with history, last season's profile gives a positive but not yet significant gain
(about +4). Next: more seasons and leagues, and labels computed without the target games for a
leak-free in-season test.

## Leak-free in-season synergy test (`test_synergy_split_half.py`)

Games of each season are split alternately by date into halves A and B. Archetypes are rebuilt
from one half only (profiles pool earlier seasons' games of the same half), without RAPM, so the
impact-based labels are off. Each possession is then modelled with the labels built from the other
half, so a label never saw the game it helps predict. Same model and 5-fold game CV as
`analyze_synergy.py` (pair penalty 20,000).

Results (2026-12-12, 1,000 bootstrap resamples, 199 label shuffles):

| Labels | Gain over players-only RAPM (90 % CI) |
|---|---|
| other half (leak-free) | +1.2 (-0.9 .. +3.0); permutation p = 0.05 (shuffled mean -0.3, 95th percentile +0.8) |
| same half (leaky) | +1.6 (-0.1 .. +3.4) |
| all games, no RAPM (leaky) | +1.9 (-0.2 .. +3.9) |
| current labels, with RAPM-based archetypes (leaky) | +3.4 (+1.2 .. +5.5) |

A label built from half the games agrees with the other half's label for 59 % of player-seasons.

Five leagues (2026-12-14: EstLat, BNXT, PLK, Romania, Slovakia; 1.21 M segments, 3,792 players,
6,510 games; 99 label shuffles):

| Labels | Gain over players-only RAPM (90 % CI) |
|---|---|
| other half (leak-free) | +2.5 (+1.5 .. +3.4); permutation p = 0.01 (shuffled mean +0.9, 95th percentile +1.4, max +1.7) |
| same half (leaky) | +4.4 (+3.3 .. +5.5) |
| all games, no RAPM (leaky) | +3.9 (+2.9 .. +4.9) |
| current labels, with RAPM-based archetypes (leaky) | +5.3 (+4.2 .. +6.3) |

With five leagues the leak-free gain excludes 0 and beats every one of 99 label shuffles. The shuffled
labels themselves gain about +0.9 (a pair column still soaks up some lineup noise), so the part that
belongs to the archetype pairs is about +1.6 (in CV MSE), roughly a third of
the leaky estimates, as in the three-league run.

Reading: the +3.4 of the original test splits roughly into +1.5 from the RAPM-based archetypes
(Two-way, Lockdown defender carry the players' own results), about +0.4 from same-season style
labels, and about +1.2 that survives a leak-free test. The leak-free gain beats 95 % of label
shuffles (p = 0.05) but its interval still includes 0: archetype synergy is probably real and small
(about a third of the first estimate), and half-season labels are noisy, which biases this test
towards zero. More seasons and leagues will settle it.

## Player similarity ("plays like")

`py scripts/analytics/player_similarity.py "<name or ARC id>" [--top 10] [--season S] [--min-minutes 300]`

Nearest neighbours on the archetype style profile (`player_archetypes`, scope `profile`): shot profile
(3PA share, rim, midrange, post-ups, dunks, FT rate, transition, pull-ups, assisted makes), usage, assist %,
offensive and defensive rebounds, steals, blocks, fouls drawn and height. Impact (RAPM) and shooting
accuracy are left out: "plays like" means the same role, not the same quality. Features are standardized
over all profiles with at least 300 minutes, pooled across leagues; height is compared only when both
players have it. Similarity = 100 · exp(−(d/d0)²), d0 = median distance between two random profiles
(a random pair scores about 37). Each match lists the shared distinctive traits and the biggest differences.

Validation (`--validate`, data/similarity_report.json): single-season style vectors; each player's next
season is ranked among all ~450 next-season profiles. Own next season is the nearest neighbour 33.8 % of
the time (chance 0.2 %) and in the top 10 72.9 % (chance 2.2 %); without height, which never changes and
so flatters the test, 31.4 % and 69.3 %. 873 player season-pairs, 2021-22 to 2026-27, three leagues.
Not yet adjusted for league style differences (rates are pooled across EstLat, BNXT and PLK).
