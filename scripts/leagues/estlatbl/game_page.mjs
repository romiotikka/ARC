// Parse a basket.ee game page (https://www.basket.ee/et/ajakava-ja-tulemused?gid=<id>, Basket CMS).
// Returns the tip-off date and time as shown (local time of the venue) and the two teams with their
// final scores, home first. Returns null fields rather than guessing when the markup is not recognised.

const DATE_LINE = /(?:^|>)\s*(?:[\p{L}]{1,3}\s+)?(\d{1,2})\.(\d{1,2})\.(\d{4})\s+(\d{1,2}):(\d{2}),\s*<a\b[^>]*showPlace/gu;
// Quarter table: <tr><td>Team</td><td>q1</td>...<td style="font-weight:bolder">total</td></tr>
const SCORE_ROW = /<tr>\s*<td>([^<]+)<\/td>((?:\s*<td>\d+<\/td>)+)\s*<td\s+style="font-weight:\s*bolder;?"\s*>(\d+)<\/td>\s*<\/tr>/gi;

function decodeHtml(value) {
  return value
    .replace(/&nbsp;|&#160;/gi, " ")
    .replace(/&amp;/gi, "&")
    .replace(/&quot;/gi, '"')
    .replace(/&#39;|&apos;/gi, "'")
    .replace(/&#(\d+);/g, (_, code) => String.fromCodePoint(Number(code)))
    .replace(/\s+/g, " ")
    .trim();
}

function validDate(day, month, year, hour, minute) {
  const date = new Date(Date.UTC(year, month - 1, day));
  if (date.getUTCFullYear() !== year || date.getUTCMonth() !== month - 1 || date.getUTCDate() !== day) return false;
  return hour <= 23 && minute <= 59;
}

export function isBrowserCheck(html) {
  return /challenges\.cloudflare\.com\/turnstile|<title>\s*Turvakontroll/i.test(html);
}

export function parseBasketEeGamePage(html) {
  const issues = [];
  const dates = new Set();
  let gameDate = null;
  let time = null;
  for (const match of html.matchAll(DATE_LINE)) {
    const [day, month, year, hour, minute] = match.slice(1, 6).map(Number);
    if (!validDate(day, month, year, hour, minute)) {
      issues.push("invalid_date");
      continue;
    }
    gameDate = `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
    time = `${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}`;
    dates.add(`${gameDate} ${time}`);
  }
  if (dates.size === 0) issues.push("no_date_line");
  if (dates.size > 1) {
    issues.push("conflicting_date_lines");
    gameDate = null;
    time = null;
  }

  const rows = [...html.matchAll(SCORE_ROW)].map((match) => ({
    name: decodeHtml(match[1]),
    periods: [...match[2].matchAll(/<td>(\d+)<\/td>/g)].map((cell) => Number(cell[1])),
    total: Number(match[3]),
  }));
  let home = null;
  let away = null;
  if (rows.length >= 2) {
    [home, away] = rows;
    for (const team of [home, away]) {
      // The total must equal the sum of the periods shown (quarters plus any overtimes).
      if (team.periods.reduce((sum, value) => sum + value, 0) !== team.total) issues.push("period_sum_mismatch");
    }
  } else {
    issues.push("no_score_table");
  }

  return { gameDate, time, home, away, issues };
}
