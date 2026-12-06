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
| 4 | `build_rapm.py` | `player_rapm` |
| 5 | `validate_analytics.py` | `stat_stabilization`, view `v_player_season_shrunk`, report `data/analytics_validation.json` |
| 6 | `build_archetypes.py` | `player_archetypes`, view `v_player_archetype_current` |

Each script has `--dry-run` (build and validate, write nothing). Each replaces only
its own tables; `build_possessions.py` also drops `shot_tags`, which points at
possession ids (step 2 rebuilds it).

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

