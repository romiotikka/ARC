-- Reusable human-confirmed identity decisions across LiveStats games/seasons.
BEGIN;

CREATE TABLE IF NOT EXISTS manual_identity_resolutions (
    manual_resolution_id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    source_identity_key TEXT NOT NULL UNIQUE,
    canonical_source_name TEXT NOT NULL,
    first_name TEXT,
    last_name TEXT,
    arc_player_id INTEGER NOT NULL,
    evidence_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (arc_player_id) REFERENCES players(player_id)
);

CREATE INDEX IF NOT EXISTS idx_manual_identity_resolutions_player
    ON manual_identity_resolutions (arc_player_id);

COMMIT;
