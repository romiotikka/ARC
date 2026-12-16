// Picking a LiveStats roster player's name fields (see rosterNames).

function normalizeText(value) {
  if (value === undefined || value === null) return null;
  const text = String(value).trim();
  return text.length > 0 ? text : null;
}

export function squashName(value) {
  return (normalizeText(value) ?? "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z]/g, "");
}

// "J. Van Der Mars" -> "vandermars": the scoreboard name without initials.
function scoreboardSurname(value) {
  const tokens = (normalizeText(value) ?? "").split(/\s+/).filter((token) => token.replace(/[.\-]/g, "").length > 1 && !token.endsWith("."));
  return squashName(tokens.join(" "));
}

function bigrams(text) {
  const grams = new Set();
  for (let index = 0; index < text.length - 1; index += 1) grams.add(text.slice(index, index + 2));
  return grams;
}

// The surname (or a part of a double surname) is the scoreboard surname or a
// spelling variant of it: "Johnson-Thomas" fits "Thomas", "Kayhan" fits "Keyhan".
export function surnameFits(surname, shown) {
  const parts = [surname, ...String(surname).split(/[\s\-]+/)].map(squashName).filter((part) => part.length > 1);
  return parts.some((part) => {
    if (part.includes(shown) || shown.includes(part) || part.slice(0, 2) === shown.slice(0, 2)) return true;
    const a = bigrams(part);
    const b = bigrams(shown);
    let shared = 0;
    for (const gram of a) if (b.has(gram)) shared += 1;
    return a.size + b.size > 0 && (2 * shared) / (a.size + b.size) >= 0.5;
  });
}

// LiveStats operators sometimes reuse a roster slot for another player: the
// scoreboard shows the player who is actually on court while the international
// and/or local name fields still hold the previous occupant (BNXT: scoreboard
// "D. Styles" #3, name fields "Hugo Giaux"). The scoreboard name wins: a name
// field is used only if its surname appears in it; otherwise identity comes
// from the scoreboard name alone.
export function rosterNames(player) {
  const intlFirst = normalizeText(player.internationalFirstName);
  const intlLast = normalizeText(player.internationalFamilyName);
  const first = normalizeText(player.firstName);
  const last = normalizeText(player.familyName);
  const shown = scoreboardSurname(player.scoreboardName ?? player.name);
  const fits = (surname) => !surname || !shown || surnameFits(surname, shown);
  // Some feeds swap the fields ("Grigas" / "Saulius" for scoreboard "S. Grigas").
  for (const [f, l] of [[intlFirst ?? first, intlLast ?? last], [first, last]]) {
    if (fits(l) || (f && fits(f))) return { firstName: f, lastName: l };
  }
  return { firstName: null, lastName: null };
}
