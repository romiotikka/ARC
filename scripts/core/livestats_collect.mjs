// Database writes shared by schedule collectors that map official games to
// FIBA LiveStats match ids (see docs/ADDING_A_LEAGUE.md, step 2).

import { persistValidatedGameDate } from "./game_dates.mjs";
import { LIVESTATS_DATA_URL } from "./livestats_ids.mjs";

export function upsertSeason(database, season) {
  database.prepare(`
    INSERT INTO seasons (season_id, label, start_year, end_year) VALUES (?, ?, ?, ?)
    ON CONFLICT (season_id) DO UPDATE SET label = excluded.label, start_year = excluded.start_year, end_year = excluded.end_year
  `).run(season.seasonId, season.label, season.startYear, season.endYear);
}

/** provider_game_id -> { matchId, gameDate } for one league season. */
export function existingMappings(database, leagueId, seasonId) {
  const rows = database.prepare(`
    SELECT s.provider_game_id, s.match_id, g.game_date
    FROM source_livestats_games s LEFT JOIN games g ON g.game_id = s.game_id
    WHERE s.league_id = ? AND s.season_id = ?
  `).all(leagueId, seasonId);
  return new Map(rows.map((row) => [String(row.provider_game_id), { matchId: Number(row.match_id), gameDate: row.game_date ?? null }]));
}

/** Every LiveStats match id already mapped to any ARC game, in any league. */
export function mappedMatchIds(database) {
  return new Set(database.prepare("SELECT match_id FROM source_livestats_games").all().map((row) => Number(row.match_id)));
}

/**
 * Insert or refresh one game and its LiveStats mapping.
 * `status` is 'scheduled' (id known, not played) or 'scheduled_or_import_pending'
 * (played, ready for import_livestats_games.mjs); imported games keep their status.
 * Returns { ok, issue? }: ok=false when the match id belongs to another game.
 */
export function writeLiveStatsMapping(database, { leagueKey, leagueId, seasonId }, game, matchId, status, competitionType = null) {
  const gameId = `${leagueKey}_${game.providerGameId}`;
  const owner = database.prepare("SELECT game_id FROM source_livestats_games WHERE match_id = ?").get(String(matchId));
  if (owner && owner.game_id !== gameId) {
    return { ok: false, issue: `match_id_${matchId}_already_mapped_to_${owner.game_id}` };
  }
  database.prepare(`
    INSERT INTO games (game_id, league_id, season_id, status, competition_type) VALUES (?, ?, ?, ?, ?)
    ON CONFLICT (game_id) DO UPDATE SET
      league_id = excluded.league_id,
      season_id = excluded.season_id,
      competition_type = COALESCE(excluded.competition_type, games.competition_type),
      status = CASE
        WHEN games.status IN ('boxscore_imported', 'boxscore_imported_events_only') THEN games.status
        ELSE excluded.status
      END
  `).run(gameId, leagueId, seasonId, status, competitionType);
  database.prepare(`
    INSERT INTO source_livestats_games (game_id, league_id, season_id, provider_game_id, match_id, json_url)
    VALUES (?, ?, ?, ?, ?, ?)
    ON CONFLICT (game_id) DO UPDATE SET
      league_id = excluded.league_id, season_id = excluded.season_id,
      provider_game_id = excluded.provider_game_id, match_id = excluded.match_id, json_url = excluded.json_url
  `).run(gameId, leagueId, seasonId, game.providerGameId, String(matchId), LIVESTATS_DATA_URL(matchId));
  if (game.gameDate) {
    const persisted = persistValidatedGameDate(database, gameId, game.gameDate);
    if (persisted.status === "conflict") {
      return { ok: true, issue: `game_date_conflict_${persisted.existingDate}_vs_${persisted.candidateDate}` };
    }
  }
  return { ok: true };
}
