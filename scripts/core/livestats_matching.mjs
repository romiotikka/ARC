import { teamNameKey } from "../lib/leagues.mjs";

// Matching official schedule games to FIBA LiveStats feeds.
//
// Schedule games and LiveStats summaries both look like
//   { home: { name, code, score }, away: {...}, ... }
// with status/gameTime on schedule games (gameTime is local "YYYY-MM-DD HH:MM:SS")
// and modified (Last-Modified, roughly the end of the game) on summaries.
//
// LiveStats team codes in BNXT feeds are the Sportpress short names (LIM, AAL),
// but names differ (sponsor prefixes: "Partena Professional Okapi Aalst" vs
// "Okapi Aalst"). A side matches on code, or on one name containing the other.
export function sameTeam(scheduleTeam, liveTeam) {
  if (!scheduleTeam || !liveTeam) return false;
  if (scheduleTeam.code && liveTeam.code && scheduleTeam.code.toUpperCase() === String(liveTeam.code).toUpperCase()) {
    return true;
  }
  const a = teamNameKey(scheduleTeam.name);
  return [liveTeam.name, liveTeam.shortName].some((name) => {
    const b = teamNameKey(name);
    return a.length >= 4 && b.length >= 4 && (a.includes(b) || b.includes(a));
  });
}

const MAX_HOURS_FROM_TIPOFF = 36;

function hoursBetween(gameTime, modified) {
  if (!gameTime || !modified) return null;
  const tipoff = Date.parse(`${gameTime.replace(" ", "T")}Z`); // local time read as UTC: ±2h is fine here
  const end = Date.parse(modified);
  if (!Number.isFinite(tipoff) || !Number.isFinite(end)) return null;
  return (end - tipoff) / 3_600_000;
}

/**
 * Why a LiveStats summary is not this schedule game ([] = it is).
 * Both teams in the same order and, for finished games, the exact final score.
 * The Last-Modified time must not precede tip-off and must be within 36h after
 * it (a feed re-edited much later is reported, not silently accepted).
 */
// Words that say nothing about which club it is.
const GENERIC_WORDS = new Set(["basket", "basketball", "club", "team", "sport", "sports", "the", "and", "kosz", "koszykowka"]);

function foldName(value) {
  return String(value ?? "")
    .replace(/[łŁ]/g, "l").replace(/[øØ]/g, "o").replace(/ß/g, "ss")
    .normalize("NFKD").replace(/[\u0300-\u036f]/g, "")
    .toLowerCase();
}

/**
 * Looser rule for sources with short names (API-Sports: "Czarni Slupsk",
 * "Gdynia" vs LiveStats "Energa Czarni Słupsk", "AMW Arka Gdynia"): the
 * names share a distinctive word of 4+ letters. Use it only together with
 * the exact score and the date (mappingIssues does both).
 */
export function looseSameTeam(scheduleTeam, liveTeam) {
  if (sameTeam(scheduleTeam, liveTeam)) return true;
  const words = (name) => new Set(foldName(name).split(/[^a-z0-9]+/).filter((w) => w.length >= 4 && !GENERIC_WORDS.has(w)));
  const a = words(scheduleTeam?.name);
  return [liveTeam?.name, liveTeam?.shortName].some((name) => [...words(name)].some((w) => a.has(w)));
}

export function mappingIssues(game, summary, { requireDate = true, teamMatch = sameTeam, allowOneTeamMismatch = false } = {}) {
  const issues = [];
  if (!teamMatch(game.home, summary.home)) issues.push("home_team_mismatch");
  if (!teamMatch(game.away, summary.away)) issues.push("away_team_mismatch");
  // One unrecognised team name is tolerated when the other team, the exact
  // score and the date agree (sources that name a club differently).
  if (allowOneTeamMismatch && issues.length === 1 && game.status === "finished") issues.length = 0;
  if (game.status === "finished") {
    if (game.home?.score !== summary.home?.score || game.away?.score !== summary.away?.score) {
      issues.push("score_mismatch");
    }
  }
  if (requireDate) {
    const hours = hoursBetween(game.gameTime, summary.modified);
    if (hours === null) issues.push("date_unknown");
    else if (hours < -3 || hours > MAX_HOURS_FROM_TIPOFF) issues.push("date_mismatch");
  }
  return issues;
}

/**
 * Pair unmapped finished schedule games with scanned LiveStats summaries.
 * A game is matched only when exactly one summary fits and that summary fits
 * no other game; everything else is returned for review.
 */
export function matchGamesToSummaries(games, summaries, options = {}) {
  const candidatesByGame = new Map();
  const gamesBySummary = new Map();
  for (const game of games) {
    const fits = summaries.filter((summary) => mappingIssues(game, summary, options).length === 0);
    candidatesByGame.set(game.providerGameId, fits);
    for (const summary of fits) {
      const list = gamesBySummary.get(summary.matchId) ?? [];
      list.push(game.providerGameId);
      gamesBySummary.set(summary.matchId, list);
    }
  }
  const matched = [];
  const ambiguous = [];
  const missing = [];
  for (const game of games) {
    const fits = candidatesByGame.get(game.providerGameId);
    if (fits.length === 0) {
      missing.push(game);
    } else if (fits.length === 1 && gamesBySummary.get(fits[0].matchId).length === 1) {
      matched.push({ game, summary: fits[0] });
    } else {
      ambiguous.push({ game, candidates: fits.map((s) => s.matchId) });
    }
  }
  return { matched, ambiguous, missing };
}
