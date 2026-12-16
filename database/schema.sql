PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS leagues (
    league_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    country TEXT,
    region TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS seasons (
    season_id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    start_year INTEGER NOT NULL,
    end_year INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS teams (
    team_id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_name TEXT NOT NULL,
    country TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS team_aliases (
    alias_id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id INTEGER NOT NULL,
    alias_name TEXT NOT NULL,
    valid_from_season_id INTEGER,
    valid_to_season_id INTEGER,
    source TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (team_id) REFERENCES teams(team_id),
    FOREIGN KEY (valid_from_season_id) REFERENCES seasons(season_id),
    FOREIGN KEY (valid_to_season_id) REFERENCES seasons(season_id),
    UNIQUE (team_id, alias_name)
);

CREATE TABLE IF NOT EXISTS players (
    player_id INTEGER PRIMARY KEY AUTOINCREMENT,
    first_name TEXT,
    last_name TEXT,
    canonical_name TEXT NOT NULL,
    birth_date TEXT,
    nationality TEXT,
    height_cm INTEGER,
    position TEXT CHECK (position IS NULL OR position IN ('G', 'F', 'C', 'G-F', 'F-C')),
    identity_status TEXT NOT NULL DEFAULT 'unverified'
        CHECK (identity_status IN ('unverified', 'conflicted', 'verified')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS player_aliases (
    alias_id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL,
    alias_name TEXT NOT NULL,
    source TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (player_id) REFERENCES players(player_id),
    UNIQUE (player_id, alias_name)
);

CREATE TABLE IF NOT EXISTS player_external_ids (
    player_id INTEGER NOT NULL,
    provider TEXT NOT NULL,
    external_player_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (player_id) REFERENCES players(player_id),
    PRIMARY KEY (player_id, provider, external_player_id),
    UNIQUE (provider, external_player_id)
);

-- Rare, human-confirmed identity decisions. A decision is scoped to one
-- player-team-season occurrence scope (league, season, source team code,
-- normalized source name, optional jersey). It never applies to another
-- team or season. Decisions reference people through natural source keys,
-- not ARC player_ids, so they survive a full rebuild. The canonical copy
-- lives in data/identity_overrides.json; this table is loaded from it.
CREATE TABLE IF NOT EXISTS identity_overrides (
    override_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL DEFAULT 'fiba_livestats',
    league_id INTEGER NOT NULL,
    season_id INTEGER NOT NULL,
    team_code TEXT NOT NULL,
    source_name_key TEXT NOT NULL,
    jersey_number TEXT,
    decision TEXT NOT NULL CHECK (decision IN ('same_as', 'new_player')),
    target_league_id INTEGER,
    target_season_id INTEGER,
    target_team_code TEXT,
    target_name_key TEXT,
    target_jersey_number TEXT,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((decision = 'same_as' AND target_league_id IS NOT NULL AND target_season_id IS NOT NULL
            AND target_team_code IS NOT NULL AND target_name_key IS NOT NULL)
        OR (decision = 'new_player' AND target_league_id IS NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_overrides_scope
    ON identity_overrides (provider, league_id, season_id, team_code, source_name_key, COALESCE(jersey_number, ''));

-- Single schema version marker. Fresh databases are created from this file;
-- there is no in-place migration path for pre-v2 databases (rebuild instead).
CREATE TABLE IF NOT EXISTS arc_schema_version (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    version INTEGER NOT NULL,
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
INSERT OR IGNORE INTO arc_schema_version (singleton, version) VALUES (1, 2);

CREATE TABLE IF NOT EXISTS games (
    game_id TEXT PRIMARY KEY,
    league_id INTEGER NOT NULL,
    season_id INTEGER NOT NULL,
    game_date TEXT,
    home_team_id INTEGER,
    away_team_id INTEGER,
    venue TEXT,
    attendance INTEGER,
    home_score INTEGER,
    away_score INTEGER,
    status TEXT,
    competition_type TEXT, -- e.g., Regular Season, Playoffs, Cup
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (league_id) REFERENCES leagues(league_id),
    FOREIGN KEY (season_id) REFERENCES seasons(season_id),
    FOREIGN KEY (home_team_id) REFERENCES teams(team_id),
    FOREIGN KEY (away_team_id) REFERENCES teams(team_id)
);

CREATE TABLE IF NOT EXISTS team_games (
    team_game_id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    team_id INTEGER NOT NULL,
    opponent_team_id INTEGER,
    is_home INTEGER,
    points INTEGER,
    period_1_points INTEGER,
    period_2_points INTEGER,
    period_3_points INTEGER,
    period_4_points INTEGER,
    overtime_points INTEGER,
    field_goals_made INTEGER,
    field_goals_attempted INTEGER,
    three_pointers_made INTEGER,
    three_pointers_attempted INTEGER,
    free_throws_made INTEGER,
    free_throws_attempted INTEGER,
    off_reb INTEGER,
    def_reb INTEGER,
    tot_reb INTEGER,
    team_rebounds INTEGER,
    team_off_reb INTEGER,
    team_def_reb INTEGER,
    assists INTEGER,
    steals INTEGER,
    blocks INTEGER,
    blocks_received INTEGER,
    turnovers INTEGER,
    team_turnovers INTEGER,
    personal_fouls INTEGER,
    fouls_drawn INTEGER,
    team_fouls INTEGER,
    total_fouls INTEGER,
    points_fast_break INTEGER,
    points_from_turnovers INTEGER,
    points_in_paint INTEGER,
    points_second_chance INTEGER,
    bench_points INTEGER,
    biggest_lead INTEGER,
    biggest_scoring_run INTEGER,
    lead_changes INTEGER,
    times_scores_level INTEGER,
    provider_team_id TEXT, -- Original ID from the data provider
    source_team_occurrence_id INTEGER REFERENCES source_team_occurrences(team_occurrence_id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (team_id) REFERENCES teams(team_id),
    FOREIGN KEY (opponent_team_id) REFERENCES teams(team_id),
    UNIQUE (game_id, team_id)
);

CREATE TABLE IF NOT EXISTS player_games (
    player_game_id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    player_id INTEGER, -- ARC persistent player identity
    team_id INTEGER,   -- ARC persistent team identity
    provider_player_id TEXT, -- Original player ID from provider
    provider_team_id TEXT,   -- Original team ID from provider
    player_name TEXT NOT NULL,
    team_name TEXT NOT NULL,
    shirt_number TEXT,
    position TEXT,
    minutes TEXT,
    points INTEGER,
    points_fast_break INTEGER,
    points_in_paint INTEGER,
    points_second_chance INTEGER,
    off_reb INTEGER,
    def_reb INTEGER,
    tot_reb INTEGER,
    assists INTEGER,
    steals INTEGER,
    blocks INTEGER,
    blocks_received INTEGER,
    personal_fouls INTEGER,
    fouls_drawn INTEGER,
    turnovers INTEGER,
    fgm INTEGER,
    fga INTEGER,
    tpm INTEGER,
    tpa INTEGER,
    ftm INTEGER,
    fta INTEGER,
    plus_minus INTEGER,
    starter INTEGER,
    captain INTEGER CHECK (captain IS NULL OR captain IN (0, 1)),
    source TEXT NOT NULL DEFAULT 'fiba_livestats',
    source_player_occurrence_id INTEGER REFERENCES source_player_occurrences(player_occurrence_id),
    identity_decision_id INTEGER REFERENCES identity_decisions(identity_decision_id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id),
    FOREIGN KEY (team_id) REFERENCES teams(team_id),
    UNIQUE (game_id, player_name, team_name, shirt_number)
);

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    action_number INTEGER,
    period INTEGER,
    period_type TEXT, -- LiveStats periodType (REGULAR/OVERTIME); OT restarts period at 1
    clock TEXT,
    team_id INTEGER,
    player_id INTEGER,
    event_secondary_player_id INTEGER,
    event_type TEXT,
    event_result TEXT,
    shot_type TEXT,
    shot_move TEXT,
    points INTEGER,
    x REAL,
    y REAL,
    coordinate_system TEXT,
    possession_team_id_after INTEGER,
    shot_clock REAL,
    contested INTEGER,
    distance REAL,
    metadata_json TEXT,
    source_event_occurrence_id INTEGER REFERENCES source_event_occurrences(event_occurrence_id),
    primary_source_player_occurrence_id INTEGER REFERENCES source_player_occurrences(player_occurrence_id),
    secondary_source_player_occurrence_id INTEGER REFERENCES source_player_occurrences(player_occurrence_id),
    primary_identity_decision_id INTEGER REFERENCES identity_decisions(identity_decision_id),
    secondary_identity_decision_id INTEGER REFERENCES identity_decisions(identity_decision_id),
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (team_id) REFERENCES teams(team_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id),
    FOREIGN KEY (event_secondary_player_id) REFERENCES players(player_id),
    FOREIGN KEY (possession_team_id_after) REFERENCES teams(team_id),
    UNIQUE (game_id, action_number)
);

CREATE TABLE IF NOT EXISTS lineups (
    lineup_id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id INTEGER NOT NULL,
    player_1 INTEGER NOT NULL,
    player_2 INTEGER NOT NULL,
    player_3 INTEGER NOT NULL,
    player_4 INTEGER NOT NULL,
    player_5 INTEGER NOT NULL,
    lineup_hash TEXT NOT NULL,
    FOREIGN KEY (team_id) REFERENCES teams(team_id),
    FOREIGN KEY (player_1) REFERENCES players(player_id),
    FOREIGN KEY (player_2) REFERENCES players(player_id),
    FOREIGN KEY (player_3) REFERENCES players(player_id),
    FOREIGN KEY (player_4) REFERENCES players(player_id),
    FOREIGN KEY (player_5) REFERENCES players(player_id),
    UNIQUE (team_id, lineup_hash)
);

CREATE TABLE IF NOT EXISTS lineup_segments (
    lineup_segment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    lineup_id INTEGER NOT NULL,
    team_id INTEGER NOT NULL,
    period INTEGER,
    start_action_number INTEGER,
    end_action_number INTEGER,
    start_clock TEXT,
    end_clock TEXT,
    duration_seconds INTEGER,
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (lineup_id) REFERENCES lineups(lineup_id),
    FOREIGN KEY (team_id) REFERENCES teams(team_id)
);

CREATE TABLE IF NOT EXISTS source_livestats_games (
    game_id TEXT PRIMARY KEY,
    league_id INTEGER NOT NULL,
    season_id INTEGER NOT NULL,
    provider_game_id TEXT NOT NULL,
    match_id TEXT NOT NULL,
    json_url TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (league_id) REFERENCES leagues(league_id),
    FOREIGN KEY (season_id) REFERENCES seasons(season_id),
    UNIQUE (match_id)
);

-- Immutable provider captures and their versioned ARC interpretations.
CREATE TABLE IF NOT EXISTS source_import_runs (
    import_run_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    capture_kind TEXT NOT NULL CHECK (capture_kind IN ('initial_import', 'reused_snapshot', 'explicit_recapture', 'historical_recapture')),
    status TEXT NOT NULL CHECK (status IN ('capturing', 'captured', 'imported', 'failed')),
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TEXT,
    importer_version TEXT,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS source_game_snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    provider_game_id TEXT,
    source_url TEXT,
    capture_kind TEXT NOT NULL CHECK (capture_kind IN ('initial_import', 'explicit_recapture', 'historical_recapture')),
    captured_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    content_type TEXT,
    content_encoding TEXT,
    payload_gzip BLOB NOT NULL,
    captured_body_sha256 TEXT NOT NULL CHECK (length(captured_body_sha256) = 64),
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    UNIQUE (game_id, provider, captured_body_sha256),
    UNIQUE (snapshot_id, game_id)
);

CREATE TABLE IF NOT EXISTS source_import_run_snapshots (
    import_run_id TEXT NOT NULL,
    snapshot_id INTEGER NOT NULL,
    PRIMARY KEY (import_run_id, snapshot_id),
    FOREIGN KEY (import_run_id) REFERENCES source_import_runs(import_run_id),
    FOREIGN KEY (snapshot_id) REFERENCES source_game_snapshots(snapshot_id)
);

-- A single serialized per-import projection keeps candidates separate from
-- the existing analytical tables until reconstruction and promotion commit.
CREATE TABLE IF NOT EXISTS source_import_analytical_candidates (
    candidate_id INTEGER PRIMARY KEY AUTOINCREMENT,
    import_run_id TEXT NOT NULL UNIQUE,
    game_id TEXT NOT NULL,
    snapshot_id INTEGER NOT NULL,
    normalization_id INTEGER NOT NULL,
    decision_set_id INTEGER,
    status TEXT NOT NULL CHECK (status IN (
        'candidate_importing', 'ready_for_reconstruction', 'ready_for_promotion', 'review_required',
        'reconstruction_failed', 'promotion_failed', 'promoted', 'import_failed'
    )),
    candidate_json TEXT NOT NULL,
    error_message TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (import_run_id, snapshot_id)
        REFERENCES source_import_run_snapshots(import_run_id, snapshot_id),
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (snapshot_id, game_id)
        REFERENCES source_game_snapshots(snapshot_id, game_id),
    FOREIGN KEY (normalization_id, snapshot_id, game_id)
        REFERENCES source_snapshot_normalizations(normalization_id, snapshot_id, game_id),
    FOREIGN KEY (decision_set_id, normalization_id)
        REFERENCES identity_decision_sets(decision_set_id, normalization_id)
);

CREATE INDEX IF NOT EXISTS idx_source_candidates_game_status
    ON source_import_analytical_candidates(game_id, status, candidate_id);

CREATE TRIGGER IF NOT EXISTS trg_source_candidates_payload_immutable
BEFORE UPDATE OF import_run_id, game_id, snapshot_id, normalization_id, candidate_json
ON source_import_analytical_candidates
WHEN NOT (
    NEW.import_run_id IS OLD.import_run_id AND NEW.game_id IS OLD.game_id
    AND NEW.snapshot_id IS OLD.snapshot_id AND NEW.normalization_id IS OLD.normalization_id
    AND OLD.status = 'promoted' AND NEW.status = 'promoted'
    AND json_extract(NEW.candidate_json, '$.compacted') = 1
)
BEGIN
    SELECT RAISE(ABORT, 'candidate payload and source links are immutable');
END;

CREATE TABLE IF NOT EXISTS source_snapshot_normalizations (
    normalization_id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    normalizer_version TEXT NOT NULL,
    normalized_json_gzip BLOB NOT NULL,
    normalized_sha256 TEXT NOT NULL CHECK (length(normalized_sha256) = 64),
    status TEXT NOT NULL CHECK (status IN ('complete', 'partial_backfill')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (snapshot_id, game_id) REFERENCES source_game_snapshots(snapshot_id, game_id),
    UNIQUE (snapshot_id, normalizer_version),
    UNIQUE (normalization_id, snapshot_id),
    UNIQUE (normalization_id, game_id),
    UNIQUE (normalization_id, snapshot_id, game_id)
);

CREATE TABLE IF NOT EXISTS source_team_occurrences (
    team_occurrence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    normalization_id INTEGER NOT NULL,
    source_ordinal INTEGER NOT NULL CHECK (source_ordinal >= 0),
    source_team_key TEXT,
    provider_team_id TEXT,
    team_name TEXT,
    home_away TEXT CHECK (home_away IS NULL OR home_away IN ('home', 'away')),
    FOREIGN KEY (normalization_id) REFERENCES source_snapshot_normalizations(normalization_id),
    UNIQUE (normalization_id, source_ordinal),
    UNIQUE (team_occurrence_id, normalization_id)
);

CREATE TABLE IF NOT EXISTS source_player_occurrences (
    player_occurrence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    normalization_id INTEGER NOT NULL,
    team_occurrence_id INTEGER NOT NULL,
    identity_occurrence_key TEXT NOT NULL,
    source_ordinal INTEGER NOT NULL CHECK (source_ordinal >= 0),
    roster_entry_key TEXT,
    provider_player_id TEXT,
    pno TEXT,
    original_name TEXT,
    display_name TEXT,
    first_name TEXT,
    last_name TEXT,
    jersey_number TEXT,
    position TEXT,
    starter INTEGER CHECK (starter IS NULL OR starter IN (0, 1)),
    FOREIGN KEY (team_occurrence_id, normalization_id)
        REFERENCES source_team_occurrences(team_occurrence_id, normalization_id),
    UNIQUE (team_occurrence_id, source_ordinal),
    UNIQUE (normalization_id, identity_occurrence_key),
    UNIQUE (player_occurrence_id, normalization_id)
);

CREATE TABLE IF NOT EXISTS source_event_occurrences (
    event_occurrence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    normalization_id INTEGER NOT NULL,
    source_ordinal INTEGER NOT NULL CHECK (source_ordinal >= 0),
    source_event_id TEXT,
    provider_action_number INTEGER,
    period INTEGER,
    clock TEXT,
    team_occurrence_id INTEGER,
    action_type TEXT,
    subtype TEXT,
    success INTEGER CHECK (success IS NULL OR success IN (0, 1)),
    primary_player_occurrence_id INTEGER,
    secondary_player_occurrence_id INTEGER,
    primary_original_name TEXT,
    primary_provider_player_id TEXT,
    primary_pno TEXT,
    primary_jersey_number TEXT,
    secondary_original_name TEXT,
    secondary_provider_player_id TEXT,
    secondary_pno TEXT,
    secondary_jersey_number TEXT,
    primary_identity_status TEXT CHECK (primary_identity_status IS NULL OR primary_identity_status IN ('resolved', 'ambiguous', 'conflict', 'unresolved', 'review', 'not_applicable')),
    secondary_identity_status TEXT CHECK (secondary_identity_status IS NULL OR secondary_identity_status IN ('resolved', 'ambiguous', 'conflict', 'unresolved', 'review', 'not_applicable')),
    previous_action_number TEXT,
    provider_shot_previous_action TEXT,
    provider_shot_result INTEGER CHECK (provider_shot_result IS NULL OR provider_shot_result IN (0, 1)),
    provider_shot_x REAL,
    provider_shot_y REAL,
    provider_shot_player_ref TEXT,
    FOREIGN KEY (normalization_id) REFERENCES source_snapshot_normalizations(normalization_id),
    FOREIGN KEY (team_occurrence_id, normalization_id)
        REFERENCES source_team_occurrences(team_occurrence_id, normalization_id),
    FOREIGN KEY (primary_player_occurrence_id, normalization_id)
        REFERENCES source_player_occurrences(player_occurrence_id, normalization_id),
    FOREIGN KEY (secondary_player_occurrence_id, normalization_id)
        REFERENCES source_player_occurrences(player_occurrence_id, normalization_id),
    UNIQUE (normalization_id, source_ordinal),
    UNIQUE (event_occurrence_id, normalization_id)
);

-- Provider event links are directed from the action carrying the link to the
-- referenced source action. Keeping a relation table allows multiple links per
-- event and retains the provider field/value even when its target is missing.
CREATE TABLE IF NOT EXISTS event_relationships (
    event_relationship_id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    from_event_id INTEGER NOT NULL,
    to_event_id INTEGER,
    from_source_event_occurrence_id INTEGER NOT NULL,
    to_source_event_occurrence_id INTEGER,
    relationship_type TEXT NOT NULL,
    source_field TEXT NOT NULL,
    source_value TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (from_event_id) REFERENCES events(event_id),
    FOREIGN KEY (to_event_id) REFERENCES events(event_id),
    FOREIGN KEY (from_source_event_occurrence_id) REFERENCES source_event_occurrences(event_occurrence_id),
    FOREIGN KEY (to_source_event_occurrence_id) REFERENCES source_event_occurrences(event_occurrence_id),
    UNIQUE (game_id, from_event_id, source_field, source_value)
);
CREATE INDEX IF NOT EXISTS idx_event_relationships_to_event
    ON event_relationships(game_id, to_event_id);

CREATE TABLE IF NOT EXISTS identity_decision_sets (
    decision_set_id INTEGER PRIMARY KEY AUTOINCREMENT,
    normalization_id INTEGER NOT NULL,
    decision_set_version INTEGER NOT NULL CHECK (decision_set_version > 0),
    resolver_version TEXT NOT NULL,
    decision_set_sha256 TEXT NOT NULL CHECK (length(decision_set_sha256) = 64),
    status TEXT NOT NULL CHECK (status IN ('complete', 'contains_review', 'incomplete')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (normalization_id) REFERENCES source_snapshot_normalizations(normalization_id),
    UNIQUE (normalization_id, decision_set_version),
    UNIQUE (decision_set_id, normalization_id)
);

CREATE TABLE IF NOT EXISTS identity_decisions (
    identity_decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_set_id INTEGER NOT NULL,
    normalization_id INTEGER NOT NULL,
    player_occurrence_id INTEGER NOT NULL,
    arc_player_id INTEGER,
    status TEXT NOT NULL CHECK (status IN ('resolved', 'ambiguous', 'conflict', 'unresolved', 'review')),
    decision_source TEXT NOT NULL CHECK (decision_source IN ('resolver', 'manual')),
    evidence_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (decision_set_id, normalization_id)
        REFERENCES identity_decision_sets(decision_set_id, normalization_id),
    FOREIGN KEY (player_occurrence_id, normalization_id)
        REFERENCES source_player_occurrences(player_occurrence_id, normalization_id),
    FOREIGN KEY (arc_player_id) REFERENCES players(player_id),
    UNIQUE (decision_set_id, player_occurrence_id),
    UNIQUE (identity_decision_id, normalization_id),
    CHECK ((status = 'resolved' AND arc_player_id IS NOT NULL)
        OR (status <> 'resolved' AND arc_player_id IS NULL))
);

CREATE TABLE IF NOT EXISTS active_game_source_snapshots (
    game_id TEXT PRIMARY KEY,
    snapshot_id INTEGER NOT NULL UNIQUE,
    normalization_id INTEGER NOT NULL,
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (snapshot_id, game_id) REFERENCES source_game_snapshots(snapshot_id, game_id),
    FOREIGN KEY (normalization_id, snapshot_id, game_id)
        REFERENCES source_snapshot_normalizations(normalization_id, snapshot_id, game_id),
    UNIQUE (game_id, normalization_id)
);

CREATE TABLE IF NOT EXISTS active_identity_decision_sets (
    game_id TEXT PRIMARY KEY,
    normalization_id INTEGER NOT NULL,
    decision_set_id INTEGER NOT NULL,
    FOREIGN KEY (game_id, normalization_id)
        REFERENCES active_game_source_snapshots(game_id, normalization_id),
    FOREIGN KEY (decision_set_id, normalization_id)
        REFERENCES identity_decision_sets(decision_set_id, normalization_id)
);

CREATE TABLE IF NOT EXISTS reconstruction_runs (
    reconstruction_run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    snapshot_id INTEGER NOT NULL,
    normalization_id INTEGER NOT NULL,
    decision_set_id INTEGER NOT NULL,
    algorithm_version TEXT NOT NULL,
    input_sha256 TEXT NOT NULL CHECK (length(input_sha256) = 64),
    output_sha256 TEXT,
    status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed')),
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TEXT,
    error_message TEXT,
    FOREIGN KEY (normalization_id, snapshot_id, game_id)
        REFERENCES source_snapshot_normalizations(normalization_id, snapshot_id, game_id),
    FOREIGN KEY (decision_set_id, normalization_id)
        REFERENCES identity_decision_sets(decision_set_id, normalization_id),
    UNIQUE (reconstruction_run_id, game_id)
);

CREATE TABLE IF NOT EXISTS reconstruction_run_segments (
    reconstruction_run_segment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    reconstruction_run_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    lineup_id INTEGER NOT NULL,
    team_id INTEGER NOT NULL,
    period INTEGER,
    start_action_number INTEGER,
    end_action_number INTEGER,
    start_clock TEXT,
    end_clock TEXT,
    duration_seconds INTEGER,
    FOREIGN KEY (reconstruction_run_id, game_id)
        REFERENCES reconstruction_runs(reconstruction_run_id, game_id),
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (lineup_id) REFERENCES lineups(lineup_id),
    FOREIGN KEY (team_id) REFERENCES teams(team_id)
);

CREATE TABLE IF NOT EXISTS active_reconstructions (
    game_id TEXT PRIMARY KEY,
    reconstruction_run_id INTEGER NOT NULL UNIQUE,
    activated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (reconstruction_run_id, game_id)
        REFERENCES reconstruction_runs(reconstruction_run_id, game_id)
);

CREATE TRIGGER IF NOT EXISTS trg_source_game_snapshots_no_update
BEFORE UPDATE ON source_game_snapshots BEGIN
    SELECT RAISE(ABORT, 'source snapshots are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_source_game_snapshots_no_delete
BEFORE DELETE ON source_game_snapshots BEGIN
    SELECT RAISE(ABORT, 'source snapshots are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_source_normalizations_no_update
BEFORE UPDATE ON source_snapshot_normalizations BEGIN
    SELECT RAISE(ABORT, 'source normalizations are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_source_normalizations_no_delete
BEFORE DELETE ON source_snapshot_normalizations BEGIN
    SELECT RAISE(ABORT, 'source normalizations are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_source_team_occurrences_no_update
BEFORE UPDATE ON source_team_occurrences BEGIN
    SELECT RAISE(ABORT, 'source occurrences are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_source_team_occurrences_no_delete
BEFORE DELETE ON source_team_occurrences BEGIN
    SELECT RAISE(ABORT, 'source occurrences are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_source_player_occurrences_no_update
BEFORE UPDATE ON source_player_occurrences BEGIN
    SELECT RAISE(ABORT, 'source occurrences are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_source_player_occurrences_no_delete
BEFORE DELETE ON source_player_occurrences BEGIN
    SELECT RAISE(ABORT, 'source occurrences are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_source_event_occurrences_no_update
BEFORE UPDATE ON source_event_occurrences BEGIN
    SELECT RAISE(ABORT, 'source occurrences are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_source_event_occurrences_no_delete
BEFORE DELETE ON source_event_occurrences BEGIN
    SELECT RAISE(ABORT, 'source occurrences are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_identity_decision_sets_no_update
BEFORE UPDATE ON identity_decision_sets BEGIN
    SELECT RAISE(ABORT, 'identity decision sets are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_identity_decision_sets_no_delete
BEFORE DELETE ON identity_decision_sets BEGIN
    SELECT RAISE(ABORT, 'identity decision sets are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_identity_decisions_no_update
BEFORE UPDATE ON identity_decisions BEGIN
    SELECT RAISE(ABORT, 'identity decisions are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_identity_decisions_no_delete
BEFORE DELETE ON identity_decisions BEGIN
    SELECT RAISE(ABORT, 'identity decisions are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_run_segments_no_update
BEFORE UPDATE ON reconstruction_run_segments BEGIN
    SELECT RAISE(ABORT, 'reconstruction run outputs are immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_run_segments_no_delete
BEFORE DELETE ON reconstruction_run_segments BEGIN
    SELECT RAISE(ABORT, 'reconstruction run outputs are immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_team_games_source_game_insert
BEFORE INSERT ON team_games
WHEN NEW.source_team_occurrence_id IS NOT NULL AND
     (SELECT n.game_id FROM source_team_occurrences o
      JOIN source_snapshot_normalizations n USING (normalization_id)
      WHERE o.team_occurrence_id = NEW.source_team_occurrence_id) IS NOT NEW.game_id
BEGIN
    SELECT RAISE(ABORT, 'team source occurrence belongs to another game');
END;
CREATE TRIGGER IF NOT EXISTS trg_team_games_source_game_update
BEFORE UPDATE OF source_team_occurrence_id, game_id ON team_games
WHEN NEW.source_team_occurrence_id IS NOT NULL AND
     (SELECT n.game_id FROM source_team_occurrences o
      JOIN source_snapshot_normalizations n USING (normalization_id)
      WHERE o.team_occurrence_id = NEW.source_team_occurrence_id) IS NOT NEW.game_id
BEGIN
    SELECT RAISE(ABORT, 'team source occurrence belongs to another game');
END;

CREATE TRIGGER IF NOT EXISTS trg_player_games_source_identity_insert
BEFORE INSERT ON player_games
WHEN (NEW.source_player_occurrence_id IS NOT NULL AND
      (SELECT n.game_id FROM source_player_occurrences o
       JOIN source_snapshot_normalizations n USING (normalization_id)
       WHERE o.player_occurrence_id = NEW.source_player_occurrence_id) IS NOT NEW.game_id)
  OR (NEW.identity_decision_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM identity_decisions d
      JOIN source_player_occurrences o ON o.player_occurrence_id = d.player_occurrence_id
      JOIN source_snapshot_normalizations n ON n.normalization_id = o.normalization_id
      WHERE d.identity_decision_id = NEW.identity_decision_id
        AND d.player_occurrence_id = NEW.source_player_occurrence_id
        AND n.game_id = NEW.game_id))
BEGIN
    SELECT RAISE(ABORT, 'player-game source identity belongs to another occurrence or game');
END;
CREATE TRIGGER IF NOT EXISTS trg_player_games_source_identity_update
BEFORE UPDATE OF source_player_occurrence_id, identity_decision_id, game_id ON player_games
WHEN (NEW.source_player_occurrence_id IS NOT NULL AND
      (SELECT n.game_id FROM source_player_occurrences o
       JOIN source_snapshot_normalizations n USING (normalization_id)
       WHERE o.player_occurrence_id = NEW.source_player_occurrence_id) IS NOT NEW.game_id)
  OR (NEW.identity_decision_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM identity_decisions d
      JOIN source_player_occurrences o ON o.player_occurrence_id = d.player_occurrence_id
      JOIN source_snapshot_normalizations n ON n.normalization_id = o.normalization_id
      WHERE d.identity_decision_id = NEW.identity_decision_id
        AND d.player_occurrence_id = NEW.source_player_occurrence_id
        AND n.game_id = NEW.game_id))
BEGIN
    SELECT RAISE(ABORT, 'player-game source identity belongs to another occurrence or game');
END;

CREATE TRIGGER IF NOT EXISTS trg_events_source_identity_insert
BEFORE INSERT ON events
WHEN (NEW.source_event_occurrence_id IS NOT NULL AND
      (SELECT n.game_id FROM source_event_occurrences e
       JOIN source_snapshot_normalizations n USING (normalization_id)
       WHERE e.event_occurrence_id = NEW.source_event_occurrence_id) IS NOT NEW.game_id)
  OR (NEW.primary_source_player_occurrence_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM source_event_occurrences e
      JOIN source_snapshot_normalizations n ON n.normalization_id = e.normalization_id
      WHERE e.event_occurrence_id = NEW.source_event_occurrence_id
        AND e.primary_player_occurrence_id = NEW.primary_source_player_occurrence_id
        AND n.game_id = NEW.game_id))
  OR (NEW.secondary_source_player_occurrence_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM source_event_occurrences e
      JOIN source_snapshot_normalizations n ON n.normalization_id = e.normalization_id
      WHERE e.event_occurrence_id = NEW.source_event_occurrence_id
        AND e.secondary_player_occurrence_id = NEW.secondary_source_player_occurrence_id
        AND n.game_id = NEW.game_id))
  OR (NEW.primary_identity_decision_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM identity_decisions d JOIN source_snapshot_normalizations n USING (normalization_id)
      WHERE d.identity_decision_id = NEW.primary_identity_decision_id
        AND d.player_occurrence_id = NEW.primary_source_player_occurrence_id
        AND n.game_id = NEW.game_id))
  OR (NEW.secondary_identity_decision_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM identity_decisions d JOIN source_snapshot_normalizations n USING (normalization_id)
      WHERE d.identity_decision_id = NEW.secondary_identity_decision_id
        AND d.player_occurrence_id = NEW.secondary_source_player_occurrence_id
        AND n.game_id = NEW.game_id))
BEGIN
    SELECT RAISE(ABORT, 'event source identity belongs to another occurrence or game');
END;
CREATE TRIGGER IF NOT EXISTS trg_events_source_identity_update
BEFORE UPDATE OF source_event_occurrence_id, primary_source_player_occurrence_id,
                 secondary_source_player_occurrence_id, primary_identity_decision_id,
                 secondary_identity_decision_id, game_id ON events
WHEN (NEW.source_event_occurrence_id IS NOT NULL AND
      (SELECT n.game_id FROM source_event_occurrences e
       JOIN source_snapshot_normalizations n USING (normalization_id)
       WHERE e.event_occurrence_id = NEW.source_event_occurrence_id) IS NOT NEW.game_id)
  OR (NEW.primary_source_player_occurrence_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM source_event_occurrences e
      JOIN source_snapshot_normalizations n ON n.normalization_id = e.normalization_id
      WHERE e.event_occurrence_id = NEW.source_event_occurrence_id
        AND e.primary_player_occurrence_id = NEW.primary_source_player_occurrence_id
        AND n.game_id = NEW.game_id))
  OR (NEW.secondary_source_player_occurrence_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM source_event_occurrences e
      JOIN source_snapshot_normalizations n ON n.normalization_id = e.normalization_id
      WHERE e.event_occurrence_id = NEW.source_event_occurrence_id
        AND e.secondary_player_occurrence_id = NEW.secondary_source_player_occurrence_id
        AND n.game_id = NEW.game_id))
  OR (NEW.primary_identity_decision_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM identity_decisions d JOIN source_snapshot_normalizations n USING (normalization_id)
      WHERE d.identity_decision_id = NEW.primary_identity_decision_id
        AND d.player_occurrence_id = NEW.primary_source_player_occurrence_id
        AND n.game_id = NEW.game_id))
  OR (NEW.secondary_identity_decision_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM identity_decisions d JOIN source_snapshot_normalizations n USING (normalization_id)
      WHERE d.identity_decision_id = NEW.secondary_identity_decision_id
        AND d.player_occurrence_id = NEW.secondary_source_player_occurrence_id
        AND n.game_id = NEW.game_id))
BEGIN
    SELECT RAISE(ABORT, 'event source identity belongs to another occurrence or game');
END;


CREATE INDEX IF NOT EXISTS idx_games_league_season
    ON games (league_id, season_id);

CREATE INDEX IF NOT EXISTS idx_player_games_game
    ON player_games (game_id);

CREATE INDEX IF NOT EXISTS idx_player_games_player
    ON player_games (player_id);

-- One real person appears at most once per game.
CREATE UNIQUE INDEX IF NOT EXISTS idx_player_games_one_person_per_game
    ON player_games (game_id, player_id) WHERE player_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_player_games_source_occurrence
    ON player_games (source_player_occurrence_id) WHERE source_player_occurrence_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_source_snapshots_game_provider
    ON source_game_snapshots (game_id, provider, captured_at);
CREATE INDEX IF NOT EXISTS idx_source_snapshots_provider_game
    ON source_game_snapshots (provider, provider_game_id);
CREATE INDEX IF NOT EXISTS idx_source_normalizations_snapshot
    ON source_snapshot_normalizations (snapshot_id, status);
CREATE INDEX IF NOT EXISTS idx_source_team_occurrences_norm
    ON source_team_occurrences (normalization_id, source_ordinal);
CREATE INDEX IF NOT EXISTS idx_source_player_occurrences_team
    ON source_player_occurrences (team_occurrence_id, source_ordinal);
CREATE INDEX IF NOT EXISTS idx_source_event_occurrences_order
    ON source_event_occurrences (normalization_id, source_ordinal);
CREATE INDEX IF NOT EXISTS idx_identity_decisions_occurrence
    ON identity_decisions (player_occurrence_id, decision_set_id);
CREATE INDEX IF NOT EXISTS idx_reconstruction_runs_game
    ON reconstruction_runs (game_id, started_at);
CREATE INDEX IF NOT EXISTS idx_reconstruction_run_segments_order
    ON reconstruction_run_segments (reconstruction_run_id, team_id, period, start_action_number);

-- A team may hold several IDs per provider (e.g. one LiveStats code per
-- competition, stored as "<league_id>:<code>"); each ID belongs to one team.
CREATE TABLE IF NOT EXISTS team_external_ids (
    team_id          INTEGER NOT NULL,
    provider         TEXT    NOT NULL,
    external_team_id TEXT    NOT NULL,
    created_at       TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (team_id) REFERENCES teams(team_id),
    PRIMARY KEY (team_id, provider, external_team_id),
    UNIQUE (provider, external_team_id)
);

CREATE TABLE IF NOT EXISTS season_external_ids (
    season_id          INTEGER NOT NULL,
    provider           TEXT    NOT NULL,
    external_season_id TEXT    NOT NULL,
    created_at         TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (season_id) REFERENCES seasons(season_id),
    PRIMARY KEY (season_id, provider),
    UNIQUE (provider, external_season_id)
);

CREATE TABLE IF NOT EXISTS league_external_ids (
    league_id          INTEGER NOT NULL,
    provider           TEXT    NOT NULL,
    external_league_id TEXT    NOT NULL,
    created_at         TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (league_id) REFERENCES leagues(league_id),
    PRIMARY KEY (league_id, provider),
    UNIQUE (provider, external_league_id)
);

CREATE INDEX IF NOT EXISTS idx_team_external_ids_provider
    ON team_external_ids (provider, team_id);

CREATE INDEX IF NOT EXISTS idx_season_external_ids_provider
    ON season_external_ids (provider, season_id);

CREATE INDEX IF NOT EXISTS idx_league_external_ids_provider
    ON league_external_ids (provider, league_id);

CREATE INDEX IF NOT EXISTS idx_players_canonical_name
    ON players (canonical_name);

CREATE INDEX IF NOT EXISTS idx_players_last_first_name
    ON players (last_name, first_name);

CREATE INDEX IF NOT EXISTS idx_player_aliases_alias_name
    ON player_aliases (alias_name);

CREATE INDEX IF NOT EXISTS idx_players_identity_status
    ON players (identity_status);

-- (game_id) and (game_id, action_number) lookups use the UNIQUE (game_id,
-- action_number) constraint index; a player's events across games use this one.
CREATE INDEX IF NOT EXISTS idx_events_player_game
    ON events (player_id, game_id);

CREATE INDEX IF NOT EXISTS idx_events_team
    ON events (game_id, team_id);

CREATE INDEX IF NOT EXISTS idx_events_type
    ON events (game_id, event_type);

CREATE INDEX IF NOT EXISTS idx_lineups_team
    ON lineups (team_id);

CREATE INDEX IF NOT EXISTS idx_lineups_hash
    ON lineups (team_id, lineup_hash);

CREATE INDEX IF NOT EXISTS idx_lineup_segments_game_team
    ON lineup_segments (game_id, team_id);

CREATE INDEX IF NOT EXISTS idx_lineup_segments_game_lineup
    ON lineup_segments (game_id, lineup_id);

CREATE INDEX IF NOT EXISTS idx_lineup_segments_lineup
    ON lineup_segments (lineup_id);

CREATE TABLE IF NOT EXISTS failed_imports (
    failed_import_id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    league_id INTEGER NOT NULL,
    season_id INTEGER NOT NULL,
    provider TEXT NOT NULL,
    match_id TEXT NOT NULL,
    provider_game_id TEXT,
    entity_type TEXT,
    entity_key TEXT,
    error_type TEXT NOT NULL,
    error_message TEXT NOT NULL,
    context_json TEXT,
    failed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_error_at TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (league_id) REFERENCES leagues(league_id),
    FOREIGN KEY (season_id) REFERENCES seasons(season_id),
    UNIQUE (game_id, match_id)
);

CREATE INDEX IF NOT EXISTS idx_failed_imports_status
    ON failed_imports (status);

CREATE INDEX IF NOT EXISTS idx_failed_imports_failed_at
    ON failed_imports (failed_at);

CREATE INDEX IF NOT EXISTS idx_failed_imports_retry_count
    ON failed_imports (retry_count);

-- ---------------------------------------------------------------------------
-- Analytics layer: possessions (derived; rebuilt by scripts/analytics/build_possessions.py)
-- ---------------------------------------------------------------------------

-- One row per offensive possession. A possession ends when the other team
-- gains the ball: made field goal (after an and-one free throw), last made
-- free throw of a trip, defensive rebound, turnover, or end of period.
-- An offensive rebound continues the same possession.
CREATE TABLE IF NOT EXISTS possessions (
    possession_id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    period INTEGER NOT NULL,                 -- logical period: 1-4, OT1 = 5, OT2 = 6, ...
    possession_number INTEGER NOT NULL,      -- 1..n within the game
    offense_team_id INTEGER NOT NULL,
    defense_team_id INTEGER NOT NULL,
    start_action_number INTEGER,             -- event that gave the offense the ball
    end_action_number INTEGER,               -- last event of the possession
    start_clock TEXT,
    end_clock TEXT,
    duration_seconds REAL,
    start_type TEXT NOT NULL,                -- period_start, opp_made_fg, opp_made_ft, def_rebound, steal, dead_ball_turnover, jumpball, other
    end_type TEXT NOT NULL,                  -- made_fg, made_ft, def_rebound, turnover, period_end
    points INTEGER NOT NULL DEFAULT 0,       -- scored by the offense
    defense_points INTEGER NOT NULL DEFAULT 0, -- scored by the defense during it (technical free throws)
    fga INTEGER NOT NULL DEFAULT 0,
    fg3a INTEGER NOT NULL DEFAULT 0,
    fta INTEGER NOT NULL DEFAULT 0,
    oreb INTEGER NOT NULL DEFAULT 0,
    turnovers INTEGER NOT NULL DEFAULT 0,
    offense_score_start INTEGER NOT NULL,
    defense_score_start INTEGER NOT NULL,
    is_garbage_time INTEGER NOT NULL DEFAULT 0, -- last 2:00 of the final period with a margin of 25+ at the start
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (offense_team_id) REFERENCES teams(team_id),
    FOREIGN KEY (defense_team_id) REFERENCES teams(team_id),
    UNIQUE (game_id, possession_number)
);

-- A possession split wherever either team's five changes (usually between free
-- throws). Points are credited to the fives on the floor when they were scored;
-- the possession itself is counted once, for the fives on the floor at its end
-- (ends_possession = 1).
CREATE TABLE IF NOT EXISTS possession_segments (
    possession_segment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    possession_id INTEGER NOT NULL,
    segment_number INTEGER NOT NULL,
    offense_lineup_id INTEGER,
    defense_lineup_id INTEGER,
    start_action_number INTEGER,
    end_action_number INTEGER,
    points INTEGER NOT NULL DEFAULT 0,
    defense_points INTEGER NOT NULL DEFAULT 0,
    ends_possession INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (possession_id) REFERENCES possessions(possession_id) ON DELETE CASCADE,
    FOREIGN KEY (offense_lineup_id) REFERENCES lineups(lineup_id),
    FOREIGN KEY (defense_lineup_id) REFERENCES lineups(lineup_id),
    UNIQUE (possession_id, segment_number)
);

CREATE INDEX IF NOT EXISTS idx_possessions_game
    ON possessions (game_id);

CREATE INDEX IF NOT EXISTS idx_possessions_offense
    ON possessions (offense_team_id, game_id);

CREATE INDEX IF NOT EXISTS idx_possessions_defense
    ON possessions (defense_team_id, game_id);

CREATE INDEX IF NOT EXISTS idx_possession_segments_possession
    ON possession_segments (possession_id);

CREATE INDEX IF NOT EXISTS idx_possession_segments_offense_lineup
    ON possession_segments (offense_lineup_id);

CREATE INDEX IF NOT EXISTS idx_possession_segments_defense_lineup
    ON possession_segments (defense_lineup_id);

-- Field-goal attempts with location and context (scripts/analytics/build_shot_tags.py)
CREATE TABLE IF NOT EXISTS shot_tags (
    event_id INTEGER PRIMARY KEY,
    game_id TEXT NOT NULL,
    action_number INTEGER NOT NULL,
    possession_id INTEGER,
    team_id INTEGER NOT NULL,
    player_id INTEGER,
    period INTEGER NOT NULL,                  -- logical period (OT1 = 5)
    clock TEXT,
    shot_type TEXT NOT NULL,                  -- 2pt / 3pt (official)
    shot_subtype TEXT,                        -- LiveStats move: layup, jumpshot, ...
    made INTEGER NOT NULL,
    points INTEGER NOT NULL,
    distance_m REAL,                          -- to the nearest basket, 28 x 15 m court
    zone TEXT,                                -- rim, paint, midrange, corner3, above_break3
    seconds_into_possession REAL,
    is_transition INTEGER NOT NULL DEFAULT 0, -- live-ball start (def. rebound / steal) and shot within 8 s
    is_second_chance INTEGER NOT NULL DEFAULT 0,
    is_putback INTEGER NOT NULL DEFAULT 0,    -- own offensive rebound within 3 s before the shot
    is_assisted INTEGER NOT NULL DEFAULT 0,
    assist_player_id INTEGER,
    is_blocked INTEGER NOT NULL DEFAULT 0,
    block_player_id INTEGER,
    is_clutch INTEGER NOT NULL DEFAULT 0,     -- last 5:00 of 4th/OT, margin <= 5 before the shot
    is_garbage_time INTEGER NOT NULL DEFAULT 0,
    margin_before INTEGER,                    -- shooter's team minus opponent, before the shot
    ls_fastbreak INTEGER NOT NULL DEFAULT 0,  -- LiveStats qualifier, for comparison
    ls_second_chance INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (event_id) REFERENCES events(event_id),
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (possession_id) REFERENCES possessions(possession_id),
    FOREIGN KEY (team_id) REFERENCES teams(team_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id),
    FOREIGN KEY (assist_player_id) REFERENCES players(player_id),
    FOREIGN KEY (block_player_id) REFERENCES players(player_id)
);

CREATE INDEX IF NOT EXISTS idx_shot_tags_player ON shot_tags (player_id, game_id);
CREATE INDEX IF NOT EXISTS idx_shot_tags_team ON shot_tags (team_id, game_id);
CREATE INDEX IF NOT EXISTS idx_shot_tags_possession ON shot_tags (possession_id);


-- Base stats engine (scripts/analytics/build_player_stats.py)
-- One row per player per game: box score, time and possessions on the floor, and
-- team/opponent events while on the floor (denominators of the rate stats).
CREATE TABLE IF NOT EXISTS player_game_stats (
    game_id TEXT NOT NULL,
    player_id INTEGER NOT NULL,
    team_id INTEGER NOT NULL,
    opponent_team_id INTEGER,
    league_id INTEGER NOT NULL,
    season_id INTEGER NOT NULL,
    starter INTEGER,
    seconds_box INTEGER,                      -- minutes from the box score
    seconds_on INTEGER NOT NULL DEFAULT 0,    -- from lineup_segments
    pts INTEGER NOT NULL DEFAULT 0,
    fgm INTEGER NOT NULL DEFAULT 0,
    fga INTEGER NOT NULL DEFAULT 0,
    fg3m INTEGER NOT NULL DEFAULT 0,
    fg3a INTEGER NOT NULL DEFAULT 0,
    ftm INTEGER NOT NULL DEFAULT 0,
    fta INTEGER NOT NULL DEFAULT 0,
    oreb INTEGER NOT NULL DEFAULT 0,
    dreb INTEGER NOT NULL DEFAULT 0,
    ast INTEGER NOT NULL DEFAULT 0,
    stl INTEGER NOT NULL DEFAULT 0,
    blk INTEGER NOT NULL DEFAULT 0,
    tov INTEGER NOT NULL DEFAULT 0,
    pf INTEGER NOT NULL DEFAULT 0,
    pfd INTEGER NOT NULL DEFAULT 0,
    blka INTEGER NOT NULL DEFAULT 0,
    off_poss INTEGER NOT NULL DEFAULT 0,
    def_poss INTEGER NOT NULL DEFAULT 0,
    garbage_off_poss INTEGER NOT NULL DEFAULT 0,
    garbage_def_poss INTEGER NOT NULL DEFAULT 0,
    team_pts_on INTEGER NOT NULL DEFAULT 0,
    opp_pts_on INTEGER NOT NULL DEFAULT 0,
    team_fgm_on INTEGER NOT NULL DEFAULT 0,
    team_fga_on INTEGER NOT NULL DEFAULT 0,
    team_fg3a_on INTEGER NOT NULL DEFAULT 0,
    team_fta_on INTEGER NOT NULL DEFAULT 0,
    team_tov_on INTEGER NOT NULL DEFAULT 0,
    team_oreb_on INTEGER NOT NULL DEFAULT 0,
    team_dreb_on INTEGER NOT NULL DEFAULT 0,
    opp_fgm_on INTEGER NOT NULL DEFAULT 0,
    opp_fga_on INTEGER NOT NULL DEFAULT 0,
    opp_fg2a_on INTEGER NOT NULL DEFAULT 0,
    opp_fg3a_on INTEGER NOT NULL DEFAULT 0,
    opp_fta_on INTEGER NOT NULL DEFAULT 0,
    opp_tov_on INTEGER NOT NULL DEFAULT 0,
    opp_oreb_on INTEGER NOT NULL DEFAULT 0,
    opp_dreb_on INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (game_id, player_id),
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id),
    FOREIGN KEY (team_id) REFERENCES teams(team_id)
);

CREATE INDEX IF NOT EXISTS idx_player_game_stats_player ON player_game_stats (player_id, season_id);
CREATE INDEX IF NOT EXISTS idx_player_game_stats_team ON player_game_stats (team_id, season_id);

-- One row per team per game from play-by-play (team rebounds and team turnovers included).
CREATE TABLE IF NOT EXISTS team_game_stats (
    game_id TEXT NOT NULL,
    team_id INTEGER NOT NULL,
    opponent_team_id INTEGER NOT NULL,
    league_id INTEGER NOT NULL,
    season_id INTEGER NOT NULL,
    is_home INTEGER NOT NULL,
    poss INTEGER NOT NULL,
    garbage_poss INTEGER NOT NULL DEFAULT 0,
    pts INTEGER NOT NULL DEFAULT 0,
    fgm INTEGER NOT NULL DEFAULT 0,
    fga INTEGER NOT NULL DEFAULT 0,
    fg3m INTEGER NOT NULL DEFAULT 0,
    fg3a INTEGER NOT NULL DEFAULT 0,
    ftm INTEGER NOT NULL DEFAULT 0,
    fta INTEGER NOT NULL DEFAULT 0,
    oreb INTEGER NOT NULL DEFAULT 0,
    dreb INTEGER NOT NULL DEFAULT 0,
    ast INTEGER NOT NULL DEFAULT 0,
    stl INTEGER NOT NULL DEFAULT 0,
    blk INTEGER NOT NULL DEFAULT 0,
    tov INTEGER NOT NULL DEFAULT 0,
    pf INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (game_id, team_id),
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (team_id) REFERENCES teams(team_id)
);

CREATE INDEX IF NOT EXISTS idx_team_game_stats_team ON team_game_stats (team_id, season_id);

-- Season totals per player and team (a player who changed clubs has one row per club).
CREATE VIEW IF NOT EXISTS v_player_team_season AS
SELECT
    player_id, team_id, league_id, season_id,
    COUNT(*) AS games,
    SUM(COALESCE(starter, 0)) AS starts,
    SUM(seconds_on) / 60.0 AS minutes,
    SUM(pts) AS pts,
    SUM(fgm) AS fgm,
    SUM(fga) AS fga,
    SUM(fg3m) AS fg3m,
    SUM(fg3a) AS fg3a,
    SUM(ftm) AS ftm,
    SUM(fta) AS fta,
    SUM(oreb) AS oreb,
    SUM(dreb) AS dreb,
    SUM(ast) AS ast,
    SUM(stl) AS stl,
    SUM(blk) AS blk,
    SUM(tov) AS tov,
    SUM(pf) AS pf,
    SUM(pfd) AS pfd,
    SUM(blka) AS blka,
    SUM(off_poss) AS off_poss,
    SUM(def_poss) AS def_poss,
    SUM(garbage_off_poss) AS garbage_off_poss,
    SUM(garbage_def_poss) AS garbage_def_poss,
    SUM(team_pts_on) AS team_pts_on,
    SUM(opp_pts_on) AS opp_pts_on,
    SUM(team_fgm_on) AS team_fgm_on,
    SUM(team_fga_on) AS team_fga_on,
    SUM(team_fg3a_on) AS team_fg3a_on,
    SUM(team_fta_on) AS team_fta_on,
    SUM(team_tov_on) AS team_tov_on,
    SUM(team_oreb_on) AS team_oreb_on,
    SUM(team_dreb_on) AS team_dreb_on,
    SUM(opp_fgm_on) AS opp_fgm_on,
    SUM(opp_fga_on) AS opp_fga_on,
    SUM(opp_fg2a_on) AS opp_fg2a_on,
    SUM(opp_fg3a_on) AS opp_fg3a_on,
    SUM(opp_fta_on) AS opp_fta_on,
    SUM(opp_tov_on) AS opp_tov_on,
    SUM(opp_oreb_on) AS opp_oreb_on,
    SUM(opp_dreb_on) AS opp_dreb_on
FROM player_game_stats
GROUP BY player_id, team_id, league_id, season_id;

-- Season totals per player over all clubs.
CREATE VIEW IF NOT EXISTS v_player_season AS
SELECT
    player_id, league_id, season_id,
    GROUP_CONCAT(DISTINCT team_id) AS team_ids,
    COUNT(*) AS games,
    SUM(COALESCE(starter, 0)) AS starts,
    SUM(seconds_on) / 60.0 AS minutes,
    SUM(pts) AS pts,
    SUM(fgm) AS fgm,
    SUM(fga) AS fga,
    SUM(fg3m) AS fg3m,
    SUM(fg3a) AS fg3a,
    SUM(ftm) AS ftm,
    SUM(fta) AS fta,
    SUM(oreb) AS oreb,
    SUM(dreb) AS dreb,
    SUM(ast) AS ast,
    SUM(stl) AS stl,
    SUM(blk) AS blk,
    SUM(tov) AS tov,
    SUM(pf) AS pf,
    SUM(pfd) AS pfd,
    SUM(blka) AS blka,
    SUM(off_poss) AS off_poss,
    SUM(def_poss) AS def_poss,
    SUM(garbage_off_poss) AS garbage_off_poss,
    SUM(garbage_def_poss) AS garbage_def_poss,
    SUM(team_pts_on) AS team_pts_on,
    SUM(opp_pts_on) AS opp_pts_on,
    SUM(team_fgm_on) AS team_fgm_on,
    SUM(team_fga_on) AS team_fga_on,
    SUM(team_fg3a_on) AS team_fg3a_on,
    SUM(team_fta_on) AS team_fta_on,
    SUM(team_tov_on) AS team_tov_on,
    SUM(team_oreb_on) AS team_oreb_on,
    SUM(team_dreb_on) AS team_dreb_on,
    SUM(opp_fgm_on) AS opp_fgm_on,
    SUM(opp_fga_on) AS opp_fga_on,
    SUM(opp_fg2a_on) AS opp_fg2a_on,
    SUM(opp_fg3a_on) AS opp_fg3a_on,
    SUM(opp_fta_on) AS opp_fta_on,
    SUM(opp_tov_on) AS opp_tov_on,
    SUM(opp_oreb_on) AS opp_oreb_on,
    SUM(opp_dreb_on) AS opp_dreb_on
FROM player_game_stats
GROUP BY player_id, league_id, season_id;

-- Rate stats per player season (raw, not yet shrunk; read with the sample size columns).
CREATE VIEW IF NOT EXISTS v_player_season_rates AS
SELECT
    s.player_id, p.canonical_name AS player, s.league_id, s.season_id, s.team_ids,
    s.games, s.starts, s.minutes, s.off_poss, s.def_poss, s.fga, s.fta,
    s.minutes / NULLIF(s.games, 0) AS mpg,
    (s.off_poss + s.def_poss) / 2.0 AS poss,
    100.0 * s.pts / NULLIF((s.off_poss + s.def_poss) / 2.0, 0) AS pts_per100,
    100.0 * (s.oreb + s.dreb) / NULLIF((s.off_poss + s.def_poss) / 2.0, 0) AS reb_per100,
    100.0 * s.ast / NULLIF((s.off_poss + s.def_poss) / 2.0, 0) AS ast_per100,
    100.0 * s.stl / NULLIF((s.off_poss + s.def_poss) / 2.0, 0) AS stl_per100,
    100.0 * s.blk / NULLIF((s.off_poss + s.def_poss) / 2.0, 0) AS blk_per100,
    100.0 * s.tov / NULLIF((s.off_poss + s.def_poss) / 2.0, 0) AS tov_per100,
    100.0 * s.pf / NULLIF((s.off_poss + s.def_poss) / 2.0, 0) AS pf_per100,
    100.0 * s.pfd / NULLIF((s.off_poss + s.def_poss) / 2.0, 0) AS pfd_per100,
    s.pts / NULLIF(2.0 * (s.fga + 0.44 * s.fta), 0) AS ts_pct,
    (s.fgm + 0.5 * s.fg3m) / NULLIF(1.0 * s.fga, 0) AS efg_pct,
    1.0 * s.fgm / NULLIF(s.fga, 0) AS fg_pct,
    1.0 * (s.fgm - s.fg3m) / NULLIF(s.fga - s.fg3a, 0) AS fg2_pct,
    1.0 * s.fg3m / NULLIF(s.fg3a, 0) AS fg3_pct,
    1.0 * s.ftm / NULLIF(s.fta, 0) AS ft_pct,
    1.0 * s.fg3a / NULLIF(s.fga, 0) AS fg3a_rate,
    1.0 * s.fta / NULLIF(s.fga, 0) AS fta_rate,
    (s.fga + 0.44 * s.fta + s.tov) / NULLIF(s.team_fga_on + 0.44 * s.team_fta_on + s.team_tov_on, 0) AS usg_pct,
    1.0 * s.ast / NULLIF(s.team_fgm_on - s.fgm, 0) AS ast_pct,
    s.tov / NULLIF(s.fga + 0.44 * s.fta + s.tov, 0) AS tov_pct,
    1.0 * s.ast / NULLIF(s.tov, 0) AS ast_to,
    1.0 * s.oreb / NULLIF(s.team_oreb_on + s.opp_dreb_on, 0) AS orb_pct,
    1.0 * s.dreb / NULLIF(s.team_dreb_on + s.opp_oreb_on, 0) AS drb_pct,
    1.0 * (s.oreb + s.dreb) / NULLIF(s.team_oreb_on + s.opp_dreb_on + s.team_dreb_on + s.opp_oreb_on, 0) AS trb_pct,
    1.0 * s.stl / NULLIF(s.def_poss, 0) AS stl_pct,
    1.0 * s.blk / NULLIF(s.opp_fg2a_on, 0) AS blk_pct,
    1.0 * s.blka / NULLIF(s.fga, 0) AS blocked_pct,
    100.0 * s.team_pts_on / NULLIF(s.off_poss, 0) AS on_ortg,
    100.0 * s.opp_pts_on / NULLIF(s.def_poss, 0) AS on_drtg,
    100.0 * s.team_pts_on / NULLIF(s.off_poss, 0) - 100.0 * s.opp_pts_on / NULLIF(s.def_poss, 0) AS on_net
FROM v_player_season s
JOIN players p ON p.player_id = s.player_id;

-- On/off per player and club: team ratings with the player on and off the floor.
CREATE VIEW IF NOT EXISTS v_player_on_off AS
WITH team_season AS (
    SELECT t.team_id, t.league_id, t.season_id,
           SUM(t.poss) AS off_poss, SUM(o.poss) AS def_poss,
           SUM(t.pts) AS pts, SUM(o.pts) AS opp_pts
    FROM team_game_stats t
    JOIN team_game_stats o ON o.game_id = t.game_id AND o.team_id = t.opponent_team_id
    GROUP BY t.team_id, t.league_id, t.season_id
)
SELECT
    s.player_id, p.canonical_name AS player, s.team_id, s.league_id, s.season_id, s.games, s.minutes,
    s.off_poss AS on_off_poss, s.def_poss AS on_def_poss,
    ts.off_poss - s.off_poss AS off_off_poss, ts.def_poss - s.def_poss AS off_def_poss,
    100.0 * s.team_pts_on / NULLIF(s.off_poss, 0) AS on_ortg,
    100.0 * s.opp_pts_on / NULLIF(s.def_poss, 0) AS on_drtg,
    100.0 * (ts.pts - s.team_pts_on) / NULLIF(ts.off_poss - s.off_poss, 0) AS off_ortg,
    100.0 * (ts.opp_pts - s.opp_pts_on) / NULLIF(ts.def_poss - s.def_poss, 0) AS off_drtg,
    (100.0 * s.team_pts_on / NULLIF(s.off_poss, 0) - 100.0 * s.opp_pts_on / NULLIF(s.def_poss, 0))
      - (100.0 * (ts.pts - s.team_pts_on) / NULLIF(ts.off_poss - s.off_poss, 0)
         - 100.0 * (ts.opp_pts - s.opp_pts_on) / NULLIF(ts.def_poss - s.def_poss, 0)) AS on_off_net
FROM v_player_team_season s
JOIN team_season ts ON ts.team_id = s.team_id AND ts.league_id = s.league_id AND ts.season_id = s.season_id
JOIN players p ON p.player_id = s.player_id;

-- Team season: ratings, pace and the four factors (offense and defense).
CREATE VIEW IF NOT EXISTS v_team_season AS
SELECT
    t.team_id, tm.canonical_name AS team, t.league_id, t.season_id,
    COUNT(*) AS games,
    SUM(CASE WHEN t.pts > o.pts THEN 1 ELSE 0 END) AS wins,
    SUM(t.poss) AS poss,
    1.0 * SUM(t.poss) / COUNT(*) AS poss_per_game,
    100.0 * SUM(t.pts) / SUM(t.poss) AS ortg,
    100.0 * SUM(o.pts) / SUM(o.poss) AS drtg,
    100.0 * SUM(t.pts) / SUM(t.poss) - 100.0 * SUM(o.pts) / SUM(o.poss) AS net_rtg,
    (SUM(t.fgm) + 0.5 * SUM(t.fg3m)) / SUM(t.fga) AS efg_pct,
    1.0 * SUM(t.tov) / SUM(t.poss) AS tov_pct,
    1.0 * SUM(t.oreb) / (SUM(t.oreb) + SUM(o.dreb)) AS orb_pct,
    1.0 * SUM(t.ftm) / SUM(t.fga) AS ft_rate,
    (SUM(o.fgm) + 0.5 * SUM(o.fg3m)) / SUM(o.fga) AS opp_efg_pct,
    1.0 * SUM(o.tov) / SUM(o.poss) AS opp_tov_pct,
    1.0 * SUM(t.dreb) / (SUM(t.dreb) + SUM(o.oreb)) AS drb_pct,
    1.0 * SUM(o.ftm) / SUM(o.fga) AS opp_ft_rate,
    1.0 * SUM(t.fg3a) / SUM(t.fga) AS fg3a_rate,
    1.0 * SUM(t.ast) / SUM(t.fgm) AS ast_rate
FROM team_game_stats t
JOIN team_game_stats o ON o.game_id = t.game_id AND o.team_id = t.opponent_team_id
JOIN teams tm ON tm.team_id = t.team_id
GROUP BY t.team_id, t.league_id, t.season_id;

-- Shot profile per player season (from shot_tags).
CREATE VIEW IF NOT EXISTS v_player_season_shooting AS
SELECT
    s.player_id, p.canonical_name AS player, g.league_id, g.season_id,
    COUNT(*) AS fga,
    AVG(s.distance_m) AS avg_distance_m,
    1.0 * SUM(s.zone = 'rim') / COUNT(*) AS rim_rate,
    1.0 * SUM(s.zone = 'paint') / COUNT(*) AS paint_rate,
    1.0 * SUM(s.zone = 'midrange') / COUNT(*) AS midrange_rate,
    1.0 * SUM(s.zone = 'corner3') / COUNT(*) AS corner3_rate,
    1.0 * SUM(s.zone = 'above_break3') / COUNT(*) AS above_break3_rate,
    1.0 * SUM(s.made * (s.zone = 'rim')) / NULLIF(SUM(s.zone = 'rim'), 0) AS rim_fg_pct,
    1.0 * SUM(s.made * (s.zone = 'paint')) / NULLIF(SUM(s.zone = 'paint'), 0) AS paint_fg_pct,
    1.0 * SUM(s.made * (s.zone = 'midrange')) / NULLIF(SUM(s.zone = 'midrange'), 0) AS midrange_fg_pct,
    1.0 * SUM(s.made * (s.zone = 'corner3')) / NULLIF(SUM(s.zone = 'corner3'), 0) AS corner3_fg_pct,
    1.0 * SUM(s.made * (s.zone = 'above_break3')) / NULLIF(SUM(s.zone = 'above_break3'), 0) AS above_break3_fg_pct,
    1.0 * SUM(s.made * s.is_assisted * (s.shot_type = '2pt')) / NULLIF(SUM(s.made * (s.shot_type = '2pt')), 0) AS assisted_fg2_pct,
    1.0 * SUM(s.made * s.is_assisted * (s.shot_type = '3pt')) / NULLIF(SUM(s.made * (s.shot_type = '3pt')), 0) AS assisted_fg3_pct,
    1.0 * SUM(s.is_transition) / COUNT(*) AS transition_rate,
    1.0 * SUM(s.is_putback) / COUNT(*) AS putback_rate,
    1.0 * SUM(s.is_blocked) / COUNT(*) AS blocked_rate,
    SUM(s.is_clutch) AS clutch_fga,
    1.0 * SUM(s.made * s.is_clutch) / NULLIF(SUM(s.is_clutch), 0) AS clutch_fg_pct
FROM shot_tags s
JOIN games g ON g.game_id = s.game_id
JOIN players p ON p.player_id = s.player_id
GROUP BY s.player_id, g.league_id, g.season_id;

-- Regularized adjusted plus-minus (scripts/analytics/build_rapm.py).
-- Points per 100 possessions relative to a league-average player; positive = good on both ends.
CREATE TABLE IF NOT EXISTS player_rapm (
    player_id INTEGER NOT NULL,
    scope TEXT NOT NULL,                 -- season | multi (all seasons, older ones down-weighted)
    league_id INTEGER NOT NULL,
    season_id INTEGER NOT NULL,          -- the season, or the latest season of a multi-season model
    lambda REAL NOT NULL,                -- ridge penalty chosen by game-level cross-validation
    bootstrap_samples INTEGER NOT NULL,
    off_poss REAL NOT NULL,              -- possessions in the model (weighted, garbage time excluded)
    def_poss REAL NOT NULL,
    orapm REAL NOT NULL,
    drapm REAL NOT NULL,
    rapm REAL NOT NULL,
    orapm_se REAL,                       -- bootstrap standard deviation (whole games resampled)
    drapm_se REAL,
    rapm_se REAL,
    rapm_ci_low REAL,                    -- rapm -/+ 1.645 * rapm_se (90 % interval)
    rapm_ci_high REAL,
    PRIMARY KEY (player_id, scope, league_id, season_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id)
);

-- Split-half reliability of rate stats (scripts/analytics/validate_analytics.py).
-- k_stabilization: sample size (in `denominator` units) at which a stat is half signal, half noise.
-- Shrink an observed rate x with sample n towards league_mean: (n * x + k * league_mean) / (n + k).
CREATE TABLE IF NOT EXISTS stat_stabilization (
    league_id INTEGER NOT NULL,
    stat TEXT NOT NULL,
    denominator TEXT NOT NULL,
    k_stabilization REAL,                -- NULL when the stat showed no reliable signal
    r_half REAL NOT NULL,                -- mean split-half correlation
    r_half_sd REAL NOT NULL,             -- spread over the random splits
    n_half_mean REAL NOT NULL,
    players INTEGER NOT NULL,
    league_mean REAL,
    PRIMARY KEY (league_id, stat)
);

-- Rate stats shrunk towards the league mean with the stabilization constants:
--   stat = (numerator + k * league_mean) / (denominator + k)
--   stat_reliability = denominator / (denominator + k): share of the estimate that is the player's own data
-- *_raw is the unshrunk value. Use these for ranking and comparing players.
CREATE VIEW IF NOT EXISTS v_player_season_shrunk AS
SELECT
    s.player_id, p.canonical_name AS player, s.league_id, s.season_id, s.team_ids, s.games, s.minutes,
    (1.0 * (s.pts / 2.0)) / NULLIF(s.fga + 0.44 * s.fta, 0) AS ts_pct_raw,
    (1.0 * (s.pts / 2.0) + COALESCE(k0.k_stabilization, 0) * k0.league_mean) / NULLIF(1.0 * (s.fga + 0.44 * s.fta) + COALESCE(k0.k_stabilization, 0), 0) AS ts_pct,
    (1.0 * (s.fga + 0.44 * s.fta)) / NULLIF(1.0 * (s.fga + 0.44 * s.fta) + COALESCE(k0.k_stabilization, 0), 0) AS ts_pct_reliability,
    (1.0 * (s.fgm + 0.5 * s.fg3m)) / NULLIF(s.fga, 0) AS efg_pct_raw,
    (1.0 * (s.fgm + 0.5 * s.fg3m) + COALESCE(k1.k_stabilization, 0) * k1.league_mean) / NULLIF(1.0 * (s.fga) + COALESCE(k1.k_stabilization, 0), 0) AS efg_pct,
    (1.0 * (s.fga)) / NULLIF(1.0 * (s.fga) + COALESCE(k1.k_stabilization, 0), 0) AS efg_pct_reliability,
    (1.0 * (s.fgm - s.fg3m)) / NULLIF(s.fga - s.fg3a, 0) AS fg2_pct_raw,
    (1.0 * (s.fgm - s.fg3m) + COALESCE(k2.k_stabilization, 0) * k2.league_mean) / NULLIF(1.0 * (s.fga - s.fg3a) + COALESCE(k2.k_stabilization, 0), 0) AS fg2_pct,
    (1.0 * (s.fga - s.fg3a)) / NULLIF(1.0 * (s.fga - s.fg3a) + COALESCE(k2.k_stabilization, 0), 0) AS fg2_pct_reliability,
    (1.0 * (s.fg3m)) / NULLIF(s.fg3a, 0) AS fg3_pct_raw,
    (1.0 * (s.fg3m) + COALESCE(k3.k_stabilization, 0) * k3.league_mean) / NULLIF(1.0 * (s.fg3a) + COALESCE(k3.k_stabilization, 0), 0) AS fg3_pct,
    (1.0 * (s.fg3a)) / NULLIF(1.0 * (s.fg3a) + COALESCE(k3.k_stabilization, 0), 0) AS fg3_pct_reliability,
    (1.0 * (s.ftm)) / NULLIF(s.fta, 0) AS ft_pct_raw,
    (1.0 * (s.ftm) + COALESCE(k4.k_stabilization, 0) * k4.league_mean) / NULLIF(1.0 * (s.fta) + COALESCE(k4.k_stabilization, 0), 0) AS ft_pct,
    (1.0 * (s.fta)) / NULLIF(1.0 * (s.fta) + COALESCE(k4.k_stabilization, 0), 0) AS ft_pct_reliability,
    (1.0 * (s.fta)) / NULLIF(s.fga, 0) AS fta_rate_raw,
    (1.0 * (s.fta) + COALESCE(k5.k_stabilization, 0) * k5.league_mean) / NULLIF(1.0 * (s.fga) + COALESCE(k5.k_stabilization, 0), 0) AS fta_rate,
    (1.0 * (s.fga)) / NULLIF(1.0 * (s.fga) + COALESCE(k5.k_stabilization, 0), 0) AS fta_rate_reliability,
    (1.0 * (s.fga + 0.44 * s.fta + s.tov)) / NULLIF(s.team_fga_on + 0.44 * s.team_fta_on + s.team_tov_on, 0) AS usg_pct_raw,
    (1.0 * (s.fga + 0.44 * s.fta + s.tov) + COALESCE(k6.k_stabilization, 0) * k6.league_mean) / NULLIF(1.0 * (s.team_fga_on + 0.44 * s.team_fta_on + s.team_tov_on) + COALESCE(k6.k_stabilization, 0), 0) AS usg_pct,
    (1.0 * (s.team_fga_on + 0.44 * s.team_fta_on + s.team_tov_on)) / NULLIF(1.0 * (s.team_fga_on + 0.44 * s.team_fta_on + s.team_tov_on) + COALESCE(k6.k_stabilization, 0), 0) AS usg_pct_reliability,
    (1.0 * (s.ast)) / NULLIF(s.team_fgm_on - s.fgm, 0) AS ast_pct_raw,
    (1.0 * (s.ast) + COALESCE(k7.k_stabilization, 0) * k7.league_mean) / NULLIF(1.0 * (s.team_fgm_on - s.fgm) + COALESCE(k7.k_stabilization, 0), 0) AS ast_pct,
    (1.0 * (s.team_fgm_on - s.fgm)) / NULLIF(1.0 * (s.team_fgm_on - s.fgm) + COALESCE(k7.k_stabilization, 0), 0) AS ast_pct_reliability,
    (1.0 * (s.tov)) / NULLIF(s.fga + 0.44 * s.fta + s.tov, 0) AS tov_pct_raw,
    (1.0 * (s.tov) + COALESCE(k8.k_stabilization, 0) * k8.league_mean) / NULLIF(1.0 * (s.fga + 0.44 * s.fta + s.tov) + COALESCE(k8.k_stabilization, 0), 0) AS tov_pct,
    (1.0 * (s.fga + 0.44 * s.fta + s.tov)) / NULLIF(1.0 * (s.fga + 0.44 * s.fta + s.tov) + COALESCE(k8.k_stabilization, 0), 0) AS tov_pct_reliability,
    (1.0 * (s.oreb)) / NULLIF(s.team_oreb_on + s.opp_dreb_on, 0) AS orb_pct_raw,
    (1.0 * (s.oreb) + COALESCE(k9.k_stabilization, 0) * k9.league_mean) / NULLIF(1.0 * (s.team_oreb_on + s.opp_dreb_on) + COALESCE(k9.k_stabilization, 0), 0) AS orb_pct,
    (1.0 * (s.team_oreb_on + s.opp_dreb_on)) / NULLIF(1.0 * (s.team_oreb_on + s.opp_dreb_on) + COALESCE(k9.k_stabilization, 0), 0) AS orb_pct_reliability,
    (1.0 * (s.dreb)) / NULLIF(s.team_dreb_on + s.opp_oreb_on, 0) AS drb_pct_raw,
    (1.0 * (s.dreb) + COALESCE(k10.k_stabilization, 0) * k10.league_mean) / NULLIF(1.0 * (s.team_dreb_on + s.opp_oreb_on) + COALESCE(k10.k_stabilization, 0), 0) AS drb_pct,
    (1.0 * (s.team_dreb_on + s.opp_oreb_on)) / NULLIF(1.0 * (s.team_dreb_on + s.opp_oreb_on) + COALESCE(k10.k_stabilization, 0), 0) AS drb_pct_reliability,
    (1.0 * (s.stl)) / NULLIF(s.def_poss, 0) AS stl_pct_raw,
    (1.0 * (s.stl) + COALESCE(k11.k_stabilization, 0) * k11.league_mean) / NULLIF(1.0 * (s.def_poss) + COALESCE(k11.k_stabilization, 0), 0) AS stl_pct,
    (1.0 * (s.def_poss)) / NULLIF(1.0 * (s.def_poss) + COALESCE(k11.k_stabilization, 0), 0) AS stl_pct_reliability,
    (1.0 * (s.blk)) / NULLIF(s.opp_fg2a_on, 0) AS blk_pct_raw,
    (1.0 * (s.blk) + COALESCE(k12.k_stabilization, 0) * k12.league_mean) / NULLIF(1.0 * (s.opp_fg2a_on) + COALESCE(k12.k_stabilization, 0), 0) AS blk_pct,
    (1.0 * (s.opp_fg2a_on)) / NULLIF(1.0 * (s.opp_fg2a_on) + COALESCE(k12.k_stabilization, 0), 0) AS blk_pct_reliability
FROM v_player_season s
JOIN players p ON p.player_id = s.player_id
LEFT JOIN stat_stabilization k0 ON k0.league_id = s.league_id AND k0.stat = 'ts_pct'
LEFT JOIN stat_stabilization k1 ON k1.league_id = s.league_id AND k1.stat = 'efg_pct'
LEFT JOIN stat_stabilization k2 ON k2.league_id = s.league_id AND k2.stat = 'fg2_pct'
LEFT JOIN stat_stabilization k3 ON k3.league_id = s.league_id AND k3.stat = 'fg3_pct'
LEFT JOIN stat_stabilization k4 ON k4.league_id = s.league_id AND k4.stat = 'ft_pct'
LEFT JOIN stat_stabilization k5 ON k5.league_id = s.league_id AND k5.stat = 'fta_rate'
LEFT JOIN stat_stabilization k6 ON k6.league_id = s.league_id AND k6.stat = 'usg_pct'
LEFT JOIN stat_stabilization k7 ON k7.league_id = s.league_id AND k7.stat = 'ast_pct'
LEFT JOIN stat_stabilization k8 ON k8.league_id = s.league_id AND k8.stat = 'tov_pct'
LEFT JOIN stat_stabilization k9 ON k9.league_id = s.league_id AND k9.stat = 'orb_pct'
LEFT JOIN stat_stabilization k10 ON k10.league_id = s.league_id AND k10.stat = 'drb_pct'
LEFT JOIN stat_stabilization k11 ON k11.league_id = s.league_id AND k11.stat = 'stl_pct'
LEFT JOIN stat_stabilization k12 ON k12.league_id = s.league_id AND k12.stat = 'blk_pct';

-- Who assisted whom (scripts/analytics/build_assists.py). One row per assist, linked to the basket
-- through the assist's previousAction. kind = 'fg' or 'ft' (shooter fouled, made free throws);
-- points = the basket's points, or the made free throws of the trip (and-ones not included).
CREATE TABLE IF NOT EXISTS assist_links (
    assist_event_id INTEGER PRIMARY KEY,
    game_id TEXT NOT NULL,
    league_id INTEGER NOT NULL,
    season_id INTEGER NOT NULL,
    team_id INTEGER NOT NULL,
    possession_id INTEGER,
    passer_id INTEGER NOT NULL,
    scorer_id INTEGER NOT NULL,
    target_event_id INTEGER NOT NULL,         -- the made shot or the first made free throw
    kind TEXT NOT NULL,                       -- fg / ft
    shot_type TEXT NOT NULL,                  -- 2pt / 3pt / ft
    zone TEXT,                                -- shot_tags zone, or 'ft'
    shot_subtype TEXT,
    points INTEGER NOT NULL,
    is_transition INTEGER NOT NULL DEFAULT 0,
    seconds_into_possession REAL,
    is_garbage_time INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (assist_event_id) REFERENCES events(event_id),
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (passer_id) REFERENCES players(player_id),
    FOREIGN KEY (scorer_id) REFERENCES players(player_id)
);

CREATE INDEX IF NOT EXISTS idx_assist_links_passer ON assist_links (passer_id, season_id);
CREATE INDEX IF NOT EXISTS idx_assist_links_scorer ON assist_links (scorer_id, season_id);
CREATE INDEX IF NOT EXISTS idx_assist_links_game ON assist_links (game_id);

-- Per player and game: assists given by type and zone, assist points, assists received.
-- pts and off_poss are copied from player_game_stats (every player-game is present).
CREATE TABLE IF NOT EXISTS player_game_playmaking (
    game_id TEXT NOT NULL,
    player_id INTEGER NOT NULL,
    team_id INTEGER NOT NULL,
    league_id INTEGER NOT NULL,
    season_id INTEGER NOT NULL,
    pts INTEGER NOT NULL DEFAULT 0,
    off_poss INTEGER NOT NULL DEFAULT 0,
    ast INTEGER NOT NULL DEFAULT 0,
    ast_fg INTEGER NOT NULL DEFAULT 0,
    ast_ft INTEGER NOT NULL DEFAULT 0,
    ast_pts INTEGER NOT NULL DEFAULT 0,       -- points scored from his assists
    ast_3pt INTEGER NOT NULL DEFAULT 0,
    ast_rim INTEGER NOT NULL DEFAULT 0,
    ast_paint INTEGER NOT NULL DEFAULT 0,
    ast_midrange INTEGER NOT NULL DEFAULT 0,
    ast_corner3 INTEGER NOT NULL DEFAULT 0,
    ast_above_break3 INTEGER NOT NULL DEFAULT 0,
    ast_transition INTEGER NOT NULL DEFAULT 0,
    ast_received INTEGER NOT NULL DEFAULT 0,  -- his baskets / free-throw trips that were assisted
    ast_pts_received INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (game_id, player_id),
    FOREIGN KEY (game_id) REFERENCES games(game_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id)
);

CREATE INDEX IF NOT EXISTS idx_player_game_playmaking_player ON player_game_playmaking (player_id, season_id);

-- Passer -> scorer per team-season. expected_assists = shared_off_poss * exp(passer + scorer effect)
-- (Poisson model fitted per team-season); chemistry = (assists + s) / (expected + s), shrunk towards 1
-- by the league's over-dispersion; chemistry_raw = assists / expected. 1.2 = 20 % more than expected.
CREATE TABLE IF NOT EXISTS assist_pairs (
    league_id INTEGER NOT NULL,
    season_id INTEGER NOT NULL,
    team_id INTEGER NOT NULL,
    passer_id INTEGER NOT NULL,
    scorer_id INTEGER NOT NULL,
    shared_off_poss INTEGER NOT NULL,
    assists INTEGER NOT NULL,
    ast_pts INTEGER NOT NULL,
    ast_3pt INTEGER NOT NULL,
    ast_rim INTEGER NOT NULL,
    expected_assists REAL NOT NULL,
    chemistry REAL NOT NULL,
    chemistry_raw REAL,
    PRIMARY KEY (league_id, season_id, team_id, passer_id, scorer_id),
    FOREIGN KEY (passer_id) REFERENCES players(player_id),
    FOREIGN KEY (scorer_id) REFERENCES players(player_id)
);

-- Playmaking per player-season, rates per 100 offensive possessions; shrunk with stat_stabilization
-- like v_player_season_shrunk (*_raw unshrunk, *_reliability = n / (n + k)).
-- points_created = own points + assist points (an assisted basket counts for both players).
CREATE VIEW IF NOT EXISTS v_player_season_playmaking AS
WITH s AS (
    SELECT player_id, league_id, season_id, GROUP_CONCAT(DISTINCT team_id) AS team_ids, COUNT(*) AS games,
           SUM(pts) AS pts, SUM(off_poss) AS off_poss, SUM(ast) AS ast, SUM(ast_fg) AS ast_fg, SUM(ast_ft) AS ast_ft,
           SUM(ast_pts) AS ast_pts, SUM(ast_3pt) AS ast_3pt, SUM(ast_rim) AS ast_rim, SUM(ast_paint) AS ast_paint,
           SUM(ast_midrange) AS ast_midrange, SUM(ast_corner3) AS ast_corner3,
           SUM(ast_above_break3) AS ast_above_break3, SUM(ast_transition) AS ast_transition,
           SUM(ast_received) AS ast_received, SUM(ast_pts_received) AS ast_pts_received
    FROM player_game_playmaking GROUP BY player_id, league_id, season_id
), targets AS (
    SELECT passer_id, league_id, season_id, COUNT(*) AS teammates_assisted,
           1.0 * MAX(assists) / NULLIF(SUM(assists), 0) AS top_target_share
    FROM assist_pairs WHERE assists > 0 GROUP BY passer_id, league_id, season_id
)
SELECT
    s.player_id, p.canonical_name AS player, s.league_id, s.season_id, s.team_ids, s.games, s.off_poss,
    s.pts, s.ast, s.ast_fg, s.ast_ft, s.ast_pts, s.pts + s.ast_pts AS points_created,
    1.0 * s.ast_pts / NULLIF(s.ast, 0) AS pts_per_ast,
    100.0 * s.ast / NULLIF(s.off_poss, 0) AS ast_per100,
    100.0 * s.ast_pts / NULLIF(s.off_poss, 0) AS ast_pts_per100_raw,
    100.0 * (s.ast_pts + COALESCE(k0.k_stabilization, 0) * k0.league_mean) / NULLIF(s.off_poss + COALESCE(k0.k_stabilization, 0), 0) AS ast_pts_per100,
    1.0 * s.off_poss / NULLIF(s.off_poss + COALESCE(k0.k_stabilization, 0), 0) AS ast_pts_per100_reliability,
    100.0 * (s.pts + s.ast_pts) / NULLIF(s.off_poss, 0) AS points_created_per100_raw,
    100.0 * (s.pts + s.ast_pts + COALESCE(k1.k_stabilization, 0) * k1.league_mean) / NULLIF(s.off_poss + COALESCE(k1.k_stabilization, 0), 0) AS points_created_per100,
    1.0 * s.off_poss / NULLIF(s.off_poss + COALESCE(k1.k_stabilization, 0), 0) AS points_created_per100_reliability,
    1.0 * s.ast_3pt / NULLIF(s.ast_fg, 0) AS ast_3pt_share_raw,
    (s.ast_3pt + COALESCE(k2.k_stabilization, 0) * k2.league_mean) / NULLIF(s.ast_fg + COALESCE(k2.k_stabilization, 0), 0) AS ast_3pt_share,
    1.0 * s.ast_fg / NULLIF(s.ast_fg + COALESCE(k2.k_stabilization, 0), 0) AS ast_3pt_share_reliability,
    1.0 * s.ast_rim / NULLIF(s.ast_fg, 0) AS ast_rim_share_raw,
    (s.ast_rim + COALESCE(k3.k_stabilization, 0) * k3.league_mean) / NULLIF(s.ast_fg + COALESCE(k3.k_stabilization, 0), 0) AS ast_rim_share,
    1.0 * s.ast_fg / NULLIF(s.ast_fg + COALESCE(k3.k_stabilization, 0), 0) AS ast_rim_share_reliability,
    1.0 * s.ast_corner3 / NULLIF(s.ast_fg, 0) AS ast_corner3_share,
    1.0 * s.ast_ft / NULLIF(s.ast, 0) AS ast_ft_share,
    1.0 * s.ast_transition / NULLIF(s.ast_fg, 0) AS ast_transition_share,
    1.0 * s.ast_pts_received / NULLIF(s.pts, 0) AS assisted_pts_share_raw,
    (s.ast_pts_received + COALESCE(k4.k_stabilization, 0) * k4.league_mean) / NULLIF(s.pts + COALESCE(k4.k_stabilization, 0), 0) AS assisted_pts_share,
    1.0 * s.pts / NULLIF(s.pts + COALESCE(k4.k_stabilization, 0), 0) AS assisted_pts_share_reliability,
    t.teammates_assisted, t.top_target_share
FROM s
JOIN players p ON p.player_id = s.player_id
LEFT JOIN targets t ON t.passer_id = s.player_id AND t.league_id = s.league_id AND t.season_id = s.season_id
LEFT JOIN stat_stabilization k0 ON k0.league_id = s.league_id AND k0.stat = 'ast_pts_per_poss'
LEFT JOIN stat_stabilization k1 ON k1.league_id = s.league_id AND k1.stat = 'points_created_per_poss'
LEFT JOIN stat_stabilization k2 ON k2.league_id = s.league_id AND k2.stat = 'ast_3pt_share'
LEFT JOIN stat_stabilization k3 ON k3.league_id = s.league_id AND k3.stat = 'ast_rim_share'
LEFT JOIN stat_stabilization k4 ON k4.league_id = s.league_id AND k4.stat = 'assisted_pts_share';

-- Player archetypes (scripts/analytics/build_archetypes.py).
-- scope = 'profile': pooled over all seasons up to as_of_season_id (older seasons down-weighted);
-- scope = 'season': that season alone. position_group is the functional position (guard / wing / big).
CREATE TABLE IF NOT EXISTS player_archetypes (
    player_id INTEGER NOT NULL,
    as_of_season_id INTEGER NOT NULL,
    scope TEXT NOT NULL,
    position_group TEXT NOT NULL,
    primary_archetype TEXT NOT NULL,
    secondary_archetype TEXT,
    minutes REAL NOT NULL,                -- weighted minutes behind the profile
    tallest_two_share REAL,               -- share of minutes as one of the two tallest on the floor
    fg3_quality REAL,                     -- P(true 3P% > league mean)
    features_json TEXT NOT NULL,          -- every shrunk rate and z-score used by the rules
    PRIMARY KEY (player_id, as_of_season_id, scope),
    FOREIGN KEY (player_id) REFERENCES players(player_id)
);

-- Current archetype of every player: latest profile.
CREATE VIEW IF NOT EXISTS v_player_archetype_current AS
SELECT a.player_id, p.canonical_name AS player, p.height_cm, a.as_of_season_id, a.position_group,
       a.primary_archetype, a.secondary_archetype, a.minutes, a.tallest_two_share, a.fg3_quality
FROM player_archetypes a
JOIN players p ON p.player_id = a.player_id
WHERE a.scope = 'profile'
  AND a.as_of_season_id = (SELECT MAX(b.as_of_season_id) FROM player_archetypes b
                           WHERE b.player_id = a.player_id AND b.scope = 'profile');

-- Archetype synergy (scripts/analytics/analyze_synergy.py). Effects are points per 100 possessions
-- beyond the players' individual RAPM; positive = better for the lineup (def_effect: fewer points allowed).
-- Intervals: estimate -/+ 1.645 * game-bootstrap SE (90 %).
CREATE TABLE IF NOT EXISTS synergy_pairs (
    archetype_a TEXT NOT NULL,
    archetype_b TEXT NOT NULL,
    off_effect REAL NOT NULL,
    def_effect REAL NOT NULL,
    net_effect REAL NOT NULL,
    off_se REAL,
    def_se REAL,
    net_se REAL,
    net_ci_low REAL,
    net_ci_high REAL,
    off_possessions REAL NOT NULL,
    def_possessions REAL NOT NULL,
    PRIMARY KEY (archetype_a, archetype_b)
);

-- A player's deviation from his archetype when sharing the floor with a teammate of partner_archetype
-- (side 'off' or 'def'), shrunk towards 0 = behaves like his archetype.
CREATE TABLE IF NOT EXISTS synergy_player_partners (
    player_id INTEGER NOT NULL,
    partner_archetype TEXT NOT NULL,
    side TEXT NOT NULL,
    deviation REAL NOT NULL,
    se REAL,
    possessions REAL NOT NULL,
    PRIMARY KEY (player_id, partner_archetype, side),
    FOREIGN KEY (player_id) REFERENCES players(player_id)
);

-- Synergy by part of the game (scripts/analytics/analyze_synergy_parts.py). part: points, fga, fg3a,
-- rim, fta, tov, oreb, ast (assisted made FG), per 100 possessions. side 'off' = the pair's own
-- offense; side 'def' = the opponent's offense against the pair (positive = opponent gets MORE).
-- effect = what the archetype pair adds beyond the players' own values; 90 % CI from a grouped jackknife.
CREATE TABLE IF NOT EXISTS synergy_pair_parts (
    archetype_a TEXT NOT NULL,
    archetype_b TEXT NOT NULL,
    part TEXT NOT NULL,
    side TEXT NOT NULL,
    effect REAL NOT NULL,
    se REAL,
    ci_low REAL,
    ci_high REAL,
    possessions REAL NOT NULL,
    PRIMARY KEY (archetype_a, archetype_b, part, side)
);

-- A player's record next to a partner archetype, per part: lineup result beyond the ten players'
-- own values with vs without such a teammate (raw), the type average (own x partner archetype)
-- and the estimate = type_average + weight * (raw - type_average). Same sign convention as above.
CREATE TABLE IF NOT EXISTS synergy_player_partner_parts (
    player_id INTEGER NOT NULL,
    partner_archetype TEXT NOT NULL,
    part TEXT NOT NULL,
    side TEXT NOT NULL,
    raw REAL NOT NULL,
    raw_se REAL,
    type_average REAL,
    estimate REAL NOT NULL,
    weight REAL NOT NULL,
    possessions_with REAL NOT NULL,
    possessions_without REAL NOT NULL,
    PRIMARY KEY (player_id, partner_archetype, part, side),
    FOREIGN KEY (player_id) REFERENCES players(player_id)
);

-- Archetype fit (scripts/analytics/analyze_archetype_fit.py): a player of own_archetype with at least one
-- teammate of partner_archetype on the floor vs without one. net/off/def: lineup result beyond the ten
-- players' RAPM, per 100 possessions (def = points prevented); fga/fg3a/rim/ast: the player's own counts
-- per 100 offensive possessions. *_se: game-bootstrap standard error. model_net: synergy_pairs net effect.
CREATE TABLE IF NOT EXISTS archetype_fit (
    own_archetype TEXT NOT NULL,
    partner_archetype TEXT NOT NULL,
    possessions_with REAL NOT NULL,
    possessions_without REAL NOT NULL,
    net_diff REAL,
    net_se REAL,
    off_diff REAL,
    off_se REAL,
    def_diff REAL,
    def_se REAL,
    fga_diff REAL,
    fga_se REAL,
    fg3a_diff REAL,
    fg3a_se REAL,
    rim_diff REAL,
    rim_se REAL,
    ast_diff REAL,
    ast_se REAL,
    model_net REAL,
    PRIMARY KEY (own_archetype, partner_archetype)
);

-- Which archetype labels an analytics output was built from (common.record_labels_used). A script that
-- combines two outputs compares fingerprints, so a stale table is reported instead of silently mixed in.
CREATE TABLE IF NOT EXISTS analytics_inputs (
    output_table TEXT PRIMARY KEY,
    archetype_labels_sha256 TEXT,
    written_at TEXT NOT NULL
);

-- Foreign-key child indexes. Re-importing a game deletes its old events,
-- occurrences and identity decisions; with foreign keys on, SQLite checks every
-- referencing table per deleted row, and without these indexes each check is a
-- full scan of a multi-million-row table (minutes per game instead of seconds).
-- Partial (IS NOT NULL) where the column is mostly empty; "col = ?" lookups use them.
CREATE INDEX IF NOT EXISTS idx_events_primary_decision ON events (primary_identity_decision_id) WHERE primary_identity_decision_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_secondary_decision ON events (secondary_identity_decision_id) WHERE secondary_identity_decision_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_primary_occurrence ON events (primary_source_player_occurrence_id) WHERE primary_source_player_occurrence_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_secondary_occurrence ON events (secondary_source_player_occurrence_id) WHERE secondary_source_player_occurrence_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_source_event ON events (source_event_occurrence_id) WHERE source_event_occurrence_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_source_events_primary_player ON source_event_occurrences (primary_player_occurrence_id) WHERE primary_player_occurrence_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_source_events_secondary_player ON source_event_occurrences (secondary_player_occurrence_id) WHERE secondary_player_occurrence_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_source_events_team ON source_event_occurrences (team_occurrence_id);
CREATE INDEX IF NOT EXISTS idx_event_relationships_from_event ON event_relationships (from_event_id) WHERE from_event_id IS NOT NULL;
-- Own name: idx_event_relationships_to_event already exists as (game_id, to_event_id), so under that
-- name this index was never created and every event delete scanned the table (foreign-key check).
CREATE INDEX IF NOT EXISTS idx_event_relationships_to_event_id ON event_relationships (to_event_id);
CREATE INDEX IF NOT EXISTS idx_event_relationships_from_source ON event_relationships (from_source_event_occurrence_id) WHERE from_source_event_occurrence_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_event_relationships_to_source ON event_relationships (to_source_event_occurrence_id) WHERE to_source_event_occurrence_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_shot_tags_event ON shot_tags (event_id);
CREATE INDEX IF NOT EXISTS idx_shot_tags_game ON shot_tags (game_id);
CREATE INDEX IF NOT EXISTS idx_player_games_decision ON player_games (identity_decision_id) WHERE identity_decision_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_identity_decisions_normalization ON identity_decisions (normalization_id);
CREATE INDEX IF NOT EXISTS idx_reconstruction_run_segments_game ON reconstruction_run_segments (game_id);
CREATE INDEX IF NOT EXISTS idx_reconstruction_run_segments_lineup ON reconstruction_run_segments (lineup_id);
