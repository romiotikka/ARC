// BNXT League public API (the backend of bnxtleague.com, run on Sportpress).
// The X-Authorization value is the public key shipped in the bnxtleague.com
// web app bundle; every visitor's browser sends it.

const API = "https://bnxt.sportpress.info/api/v1";
const HEADERS = {
  "User-Agent": "Mozilla/5.0 (ARC basketball data collector)",
  Accept: "application/json",
  "X-Authorization": process.env.BNXT_API_KEY ?? "BWSyE7sgg9QAurh2JX9cpjzjGc652BWLuNUS",
  Origin: "https://www.bnxtleague.com",
  Referer: "https://www.bnxtleague.com/",
};

// "clubs" in schedule filters are the two federations: 1 = Belgium, 2 = Netherlands.
const FEDERATIONS = "clubs[0]=1&clubs[1]=2";

// Season months, in order, for the month-by-month schedule endpoint.
const SEASON_MONTHS = [8, 9, 10, 11, 12, 1, 2, 3, 4, 5, 6];

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export async function bnxtGet(path, { fetchImpl = fetch, attempts = 3 } = {}) {
  const url = `${API}/${path}${path.includes("?") ? "&" : "?"}lang=en`;
  let lastError;
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    try {
      const response = await fetchImpl(url, { headers: HEADERS });
      if (response.ok) return (await response.json()).data;
      lastError = new Error(`BNXT API ${response.status} ${response.statusText}: ${url}`);
      if (response.status < 500 && response.status !== 429) break;
    } catch (error) {
      lastError = error;
    }
    await sleep(500 * (attempt + 1));
  }
  throw lastError;
}

/** Phases (regular season, playoffs, ...) of a BNXT season year (2027 = 2026-27). */
export async function fetchPhases(seasonYear, options) {
  const data = await bnxtGet(`phase/season/${seasonYear}`, options);
  return (data ?? []).flatMap((entry) => entry.phases ?? []);
}

/** Every game of one phase, deduplicated by Sportpress game id. */
export async function fetchPhaseSchedule(seasonYear, phaseId, options) {
  const games = new Map();
  for (const month of SEASON_MONTHS) {
    const data = await bnxtGet(
      `schedule/club/${seasonYear}?${FEDERATIONS}&phase_id=${phaseId}&monthCount=1&month=${month}`,
      options,
    );
    for (const game of data ?? []) games.set(game.id, game);
    await sleep(150);
  }
  return [...games.values()];
}

/**
 * The home page game slider: the latest and next games of a competition,
 * the only public listing that carries the LiveStats id (genius_id).
 */
export async function fetchGameSlider(competitionId, options) {
  return (await bnxtGet(`schedule/game-slider/${competitionId}`, options)) ?? [];
}

export async function fetchCompetitionTeams(competitionId, options) {
  return (await bnxtGet(`competition-team/all?competition_id=${competitionId}`, options)) ?? [];
}

export async function fetchTeamPlayers(competitionTeamId, options) {
  return (await bnxtGet(`roster/team-players/${competitionTeamId}`, options)) ?? [];
}

/** Flatten a Sportpress schedule game into what the collector needs. */
export function normalizeBnxtGame(game) {
  const side = (n) => game.competitors?.find((c) => c.side === n);
  const team = (c) => c && {
    competitionTeamId: c.competition_team?.id ?? null,
    name: c.competition_team?.name ?? null,
    code: c.competition_team?.short_name ?? null,
    score: Number.isFinite(c.finalScore) ? c.finalScore : null,
  };
  return {
    providerGameId: String(game.id),
    gameTime: game.game_time ?? null, // local (Europe/Brussels) "YYYY-MM-DD HH:MM:SS"
    gameDate: game.game_time?.slice(0, 10) ?? null,
    status: game.status ?? null, // finished | ready | ...
    geniusId: game.genius_id ? Number(game.genius_id) : null,
    phaseId: game.phase?.id ?? null,
    phaseName: game.phase?.name ?? null,
    home: team(side(1)),
    away: team(side(2)),
  };
}
