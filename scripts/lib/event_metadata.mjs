/**
 * What of a LiveStats action is kept in events.metadata_json.
 *
 * The full action stays in the immutable source snapshot (source_game_snapshots)
 * and its normalized form in source_event_occurrences; events.metadata_json only
 * keeps fields that have no column of their own and that analytics or the
 * lineup reconstructor read (player, pno, shirtNumber, tno, qualifier, score
 * state, previousAction, ...). Name spellings are already on the player and
 * occurrence rows, and periodType / gt duplicate period_type / clock.
 */
export const EVENT_COLUMN_KEYS = new Set([
  "actionNumber", "period", "clock", "actionType", "success", "subType",
  "x", "y", "coordX", "coordY", "locX", "locY", "shotX", "shotY", "shotLocationX", "shotLocationY",
]);

export const REDUNDANT_KEYS = new Set([
  "firstName", "familyName", "firstNameInitial", "familyNameInitial",
  "internationalFirstName", "internationalFamilyName",
  "internationalFirstNameInitial", "internationalFamilyNameInitial",
  "scoreboardName", "periodType", "gt",
]);

const CLEAN_IDENTITY = new Set(["resolved", "not_applicable"]);

/** Identity status is only worth storing when something is not clean. */
export function identityStatusWorthStoring(status) {
  if (!status || typeof status !== "object") return false;
  return Object.values(status).some((value) => !CLEAN_IDENTITY.has(value));
}

export function slimEventMetadata(action, identityStatus = null) {
  const metadata = {};
  for (const [key, value] of Object.entries(action ?? {}).sort(([left], [right]) => (left < right ? -1 : left > right ? 1 : 0))) {
    if (EVENT_COLUMN_KEYS.has(key) || REDUNDANT_KEYS.has(key) || key === "arcIdentityResolution") continue;
    metadata[key] = value;
  }
  const status = identityStatus ?? action?.arcIdentityResolution ?? null;
  if (identityStatusWorthStoring(status)) metadata.arcIdentityResolution = status;
  return Object.keys(metadata).length > 0 ? JSON.stringify(metadata) : null;
}
