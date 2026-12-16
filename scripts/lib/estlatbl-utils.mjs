import { dirname, join, resolve as resolvePath } from "node:path";
import { fileURLToPath } from "node:url";
import { existsSync, promises as fs, readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";

const __dirname = dirname(fileURLToPath(import.meta.url));
const rootDir = join(__dirname, "..", "..");
const logsDir = process.env.ARC_LOG_DIR ?? join(rootDir, "logs");
const schemaPath = join(rootDir, "database", "schema.sql");

/**
 * Logger - File-based logging for EstLat update pipeline
 * Logs to logs/ directory with timestamp and severity
 */
export class Logger {
  constructor(filename = "estlatbl-update.log") {
    this.filename = filename;
    this.filepath = join(logsDir, filename);
  }

  async ensureLogsDir() {
    try {
      await fs.mkdir(logsDir, { recursive: true });
    } catch (error) {
      // Directory may already exist
    }
  }

  formatMessage(level, message) {
    const timestamp = new Date().toISOString();
    return `[${timestamp}] ${level.padEnd(5)} ${message}`;
  }

  async write(level, message) {
    await this.ensureLogsDir();
    const formatted = this.formatMessage(level, message);
    await fs.appendFile(this.filepath, formatted + "\n", "utf8");
    console.log(formatted);
  }

  async info(message) {
    await this.write("INFO", message);
  }

  async error(message) {
    await this.write("ERROR", message);
  }

  async warn(message) {
    await this.write("WARN", message);
  }

  async debug(message) {
    await this.write("DEBUG", message);
  }
}

/**
 * DeadLetterQueue - Manages failed import tracking
 * Records failures for analysis, monitoring, and retry
 */
export class DeadLetterQueue {
  constructor(database) {
    this.database = database;
  }

  recordFailure(mapping, errorType, errorMessage, details = {}) {
    const provider = details.provider ?? "unknown";
    const entityType = details.entityType ?? null;
    const entityKey = details.entityKey ?? null;
    const contextJson = JSON.stringify(details.context ?? mapping ?? {});

    this.database
      .prepare(
        `
        INSERT INTO failed_imports (
          game_id,
          league_id,
          season_id,
          provider,
          match_id,
          provider_game_id,
          entity_type,
          entity_key,
          error_type,
          error_message,
          context_json,
          retry_count,
          status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (game_id, match_id) DO UPDATE SET
          last_error_at = CURRENT_TIMESTAMP,
          retry_count = retry_count + 1,
          provider = excluded.provider,
          entity_type = excluded.entity_type,
          entity_key = excluded.entity_key,
          error_type = excluded.error_type,
          error_message = excluded.error_message,
          context_json = excluded.context_json,
          status = 'pending',
          updated_at = CURRENT_TIMESTAMP
        `,
      )
      .run(
        mapping.game_id,
        mapping.league_id,
        mapping.season_id,
        provider,
        mapping.match_id,
        mapping.provider_game_id,
        entityType,
        entityKey,
        errorType,
        errorMessage,
        contextJson,
        0,
        "pending",
      );
  }

  markResolved(mapping, note) {
    this.database.prepare(`
      UPDATE failed_imports
      SET status = 'resolved',
          notes = COALESCE(notes || char(10), '') || ?,
          updated_at = CURRENT_TIMESTAMP
      WHERE game_id = ? AND match_id = ? AND status <> 'resolved'
    `).run(note, mapping.game_id, mapping.match_id);
  }

  getPendingFailures(limit = 10) {
    return this.database
      .prepare(
        `
        SELECT *
        FROM failed_imports
        WHERE status = 'pending'
        ORDER BY retry_count ASC, failed_at ASC
        LIMIT ?
        `,
      )
      .all(limit);
  }

  getFailureStats() {
    return this.database
      .prepare(
        `
        SELECT
          status,
          COUNT(*) as count,
          MAX(retry_count) as max_retries,
          MIN(failed_at) as oldest_failure
        FROM failed_imports
        GROUP BY status
        `,
      )
      .all();
  }
}

export const ARC_SCHEMA_VERSION = 2;

/**
 * Open an ARC database and apply database/schema.sql (idempotent).
 * schema.sql is the only schema definition. A database created before schema
 * version 2 is refused: rebuild it with scripts/import/rebuild_arc.mjs.
 */
export function initializeDatabase(databasePath) {
  const database = new DatabaseSync(databasePath);
  database.exec("PRAGMA foreign_keys = ON; PRAGMA busy_timeout = 30000;");
  try {
    const tableCount = Number(database.prepare(
      "SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'",
    ).get().n);
    if (tableCount > 0) {
      const hasVersion = database.prepare(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='arc_schema_version'",
      ).get();
      const version = hasVersion
        ? Number(database.prepare("SELECT version FROM arc_schema_version WHERE singleton=1").get()?.version ?? 0)
        : 0;
      if (version < ARC_SCHEMA_VERSION) {
        throw new Error(
          `Database ${databasePath} has ARC schema version ${version}, expected ${ARC_SCHEMA_VERSION}. `
          + "Rebuild it: node scripts/import/rebuild_arc.mjs",
        );
      }
    }
    database.exec(readFileSync(schemaPath, "utf8"));
    return database;
  } catch (error) {
    database.close();
    throw error;
  }
}

const OVERRIDE_COLUMNS = [
  "override_id", "provider", "league_id", "season_id", "team_code", "source_name_key",
  "jersey_number", "decision", "target_league_id", "target_season_id", "target_team_code",
  "target_name_key", "target_jersey_number", "note", "created_at",
];

/** The overrides file that belongs to a database (data/arc2.db -> data/identity_overrides.json). */
export function identityOverridesPath(databasePath) {
  return process.env.ARC_IDENTITY_OVERRIDES ?? join(dirname(resolvePath(databasePath)), "identity_overrides.json");
}

/**
 * Load scoped human identity decisions from the overrides file into the
 * identity_overrides table. The JSON file is the source of truth: it survives
 * rebuilds and is reviewed in git. Returns the number of overrides loaded.
 */
export function syncIdentityOverrides(database, databasePath) {
  const path = identityOverridesPath(databasePath);
  let rows = [];
  if (existsSync(path)) {
    const parsed = JSON.parse(readFileSync(path, "utf8"));
    rows = Array.isArray(parsed?.overrides) ? parsed.overrides : [];
  }
  const current = database.prepare(`SELECT ${OVERRIDE_COLUMNS.join(",")} FROM identity_overrides ORDER BY override_id`).all();
  const normalize = (row) => JSON.stringify(OVERRIDE_COLUMNS.map((column) => row[column] ?? null));
  const wanted = [...rows].sort((a, b) => String(a.override_id).localeCompare(String(b.override_id)));
  if (current.length === wanted.length && current.every((row, index) => normalize(row) === normalize(wanted[index]))) {
    return rows.length;
  }
  database.exec("BEGIN");
  try {
    database.exec("DELETE FROM identity_overrides");
    const insert = database.prepare(
      `INSERT INTO identity_overrides (${OVERRIDE_COLUMNS.join(",")}) VALUES (${OVERRIDE_COLUMNS.map(() => "?").join(",")})`,
    );
    for (const row of rows) insert.run(...OVERRIDE_COLUMNS.map((column) => row[column] ?? null));
    database.exec("COMMIT");
  } catch (error) {
    database.exec("ROLLBACK");
    throw new Error(`Invalid identity overrides file ${path}: ${error.message}`);
  }
  return rows.length;
}

/**
 * Utility to get database path consistently
 */
export function getDatabasePath() {
  return process.env.ARC_DATABASE_PATH ?? join(rootDir, "data", "arc2.db");
}
