#!/usr/bin/env python3
"""ARC manual identity review UI with reusable cross-game decisions.

Run from ARC root:
    py arc_identity_review_tool/identity_review_app.py --database data/arc2.db

Low-score local candidate reviews are grouped by provider + full source name.
A decision is persisted in manual_identity_resolutions and consumed by the
LiveStats identity bridge on later imports. If a full source name is absent,
the decision is safely limited to the exact game occurrence.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import tkinter as tk
import unicodedata
from collections import OrderedDict
from pathlib import Path
from tkinter import messagebox, ttk
from datetime import datetime, timezone

LOW_SCORE_MARKER = "below the auto-match threshold and above the creation floor"
CASCADE_MARKER = "Player creation was withheld because another occurrence in this decision set requires review"


def normalize_full_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(ch for ch in normalized if unicodedata.category(ch)[0] in {"L", "N"})


def source_identity_key(provider: str, canonical_name: str | None, game_id: str, occurrence_key: str) -> tuple[str, bool]:
    provider_key = provider.strip().casefold()
    normalized_name = normalize_full_name(canonical_name or "")
    name_parts = [part.strip(" .,-") for part in (canonical_name or "").split() if part.strip(" .,-")]
    if len(normalized_name) >= 4 and len(name_parts) >= 2 and len(name_parts[0]) > 1 and len(name_parts[-1]) > 1:
        raw = f"{provider_key}\x1fname\x1f{normalized_name}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest(), True
    raw = f"{provider_key}\x1foccurrence\x1f{game_id}\x1f{occurrence_key}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest(), False


def open_db(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise FileNotFoundError(f"Andmebaasi ei leitud: {path}")
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def ensure_tables(con: sqlite3.Connection) -> None:
    con.executescript("""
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
    CREATE TABLE IF NOT EXISTS arc_manual_identity_reviews (
        review_id INTEGER PRIMARY KEY AUTOINCREMENT,
        game_id TEXT NOT NULL,
        occurrence_key TEXT NOT NULL,
        raw_name TEXT NOT NULL,
        team_id INTEGER,
        candidate_player_id INTEGER,
        action TEXT NOT NULL CHECK(action IN ('matched_existing', 'created_new')),
        selected_player_id INTEGER NOT NULL,
        evidence_json TEXT,
        decided_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(game_id, occurrence_key)
    );
    """)
    con.commit()


def source_full_name(con: sqlite3.Connection, game_id: str, occurrence_key: str, review: dict) -> tuple[str | None, str | None, str | None]:
    first = str(review.get("first_name") or "").strip()
    last = str(review.get("last_name") or "").strip()
    hint = str(review.get("canonical_name_hint") or "").strip()
    if not first or not last:
        try:
            row = con.execute("""
                SELECT po.first_name, po.last_name, po.display_name
                FROM source_player_occurrences po
                JOIN source_snapshot_normalizations n USING (normalization_id)
                WHERE n.game_id = ? AND po.identity_occurrence_key = ?
                ORDER BY po.player_occurrence_id DESC LIMIT 1
            """, (game_id, occurrence_key)).fetchone()
        except sqlite3.Error:
            row = None
        if row:
            first = first or str(row["first_name"] or "").strip()
            last = last or str(row["last_name"] or "").strip()
            hint = hint or str(row["display_name"] or "").strip()
    canonical = f"{first} {last}".strip() if first and last else hint or None
    if canonical:
        parts = [part.strip(" .,-") for part in canonical.split() if part.strip(" .,-")]
        if len(parts) < 2 or len(parts[0]) <= 1 or len(parts[-1]) <= 1:
            canonical = None
    return canonical, first or None, last or None


def load_queue(con: sqlite3.Connection) -> list[dict]:
    rows = con.execute("""
        SELECT failed_import_id, game_id, match_id, context_json
        FROM failed_imports
        WHERE error_type = 'identity_review'
        ORDER BY game_id, failed_import_id
    """).fetchall()
    groups: OrderedDict[str, dict] = OrderedDict()
    for row in rows:
        try:
            payload = json.loads(row["context_json"] or "{}")
        except json.JSONDecodeError:
            continue
        for review in payload.get("identity_reviews", []):
            reason = str(review.get("reason") or "")
            if LOW_SCORE_MARKER not in reason or CASCADE_MARKER in reason:
                continue
            candidates = list(review.get("candidate_players") or [])
            game_id = str(review.get("game_id") or row["game_id"] or "")
            occurrence_key = str(review.get("key") or "")
            if not game_id or not occurrence_key:
                continue
            provider = str(review.get("provider") or "fiba_livestats")
            canonical, first, last = source_full_name(con, game_id, occurrence_key, review)
            # A player may already exist in ARC even when the resolver did not
            # return them as a scored candidate (for example, a profile created
            # by an earlier review-tool version). Surface exact canonical-name
            # matches as explicit human-confirmable candidates. Never auto-match.
            if canonical:
                exact_rows = con.execute("""
                    SELECT player_id, canonical_name, identity_status
                    FROM players
                    WHERE lower(trim(canonical_name)) = lower(trim(?))
                    ORDER BY player_id
                """, (canonical,)).fetchall()
                known_ids = {int(c["player_id"]) for c in candidates}
                for exact in exact_rows:
                    pid = int(exact["player_id"])
                    if pid not in known_ids:
                        candidates.append({
                            "player_id": pid,
                            "canonical_name": exact["canonical_name"],
                            "confidence": 1.0,
                            "identity_status": exact["identity_status"],
                            "match_basis": "exact_canonical_name",
                        })
                        known_ids.add(pid)
            if not candidates:
                continue
            identity_key, reusable = source_identity_key(provider, canonical, game_id, occurrence_key)
            if con.execute("SELECT 1 FROM manual_identity_resolutions WHERE source_identity_key=?", (identity_key,)).fetchone():
                continue
            if identity_key not in groups:
                groups[identity_key] = {
                    "identity_key": identity_key, "reusable": reusable,
                    "canonical_name": canonical or str(review.get("raw_name") or ""),
                    "first_name": first, "last_name": last,
                    "provider": provider, "raw_name": str(review.get("raw_name") or ""),
                    "reason": reason, "occurrences": [], "candidates": OrderedDict(),
                }
            group = groups[identity_key]
            group["occurrences"].append({
                "game_id": game_id, "match_id": str(row["match_id"]),
                "key": occurrence_key, "raw_name": str(review.get("raw_name") or ""),
                "team_id": review.get("team_id"), "jersey": review.get("jersey_number"),
                "position": review.get("position"), "failed_import_id": row["failed_import_id"],
                "reason": reason,
            })
            for candidate in candidates:
                pid = int(candidate["player_id"])
                current = group["candidates"].get(pid)
                if current is None or float(candidate.get("confidence") or 0) > float(current.get("confidence") or 0):
                    group["candidates"][pid] = candidate
    result = []
    for group in groups.values():
        group["candidates"] = sorted(group["candidates"].values(), key=lambda c: (-float(c.get("confidence") or 0), int(c["player_id"])))
        group["occurrences"] = sorted(group["occurrences"], key=lambda x: (x["game_id"], x["key"]))
        result.append(group)
    return result


def player_details(con: sqlite3.Connection, player_id: int) -> dict:
    row = con.execute("SELECT player_id, canonical_name, first_name, last_name, position, identity_status FROM players WHERE player_id=?", (player_id,)).fetchone()
    return dict(row) if row else {"player_id": player_id, "canonical_name": "(mängijat ei leitud)"}


def team_name(con: sqlite3.Connection, team_id) -> str:
    if team_id is None: return "—"
    row = con.execute("SELECT canonical_name FROM teams WHERE team_id=?", (team_id,)).fetchone()
    return row[0] if row else f"team_id={team_id}"


class ReviewApp:
    def __init__(self, root: tk.Tk, db_path: Path):
        self.root, self.db_path = root, db_path
        self.root.title("ARC – püsiv mängijaidentiteetide ülevaatus")
        self.root.geometry("1000x760")
        self.con = open_db(db_path)
        ensure_tables(self.con)
        self.queue = load_queue(self.con)
        self.index = 0
        self._build(); self._show_current()

    def _build(self):
        outer = ttk.Frame(self.root, padding=18); outer.pack(fill="both", expand=True)
        self.progress = ttk.Label(outer, font=("Segoe UI", 10, "bold")); self.progress.pack(anchor="w")
        ttk.Separator(outer).pack(fill="x", pady=9)
        self.name = ttk.Label(outer, font=("Segoe UI", 22, "bold")); self.name.pack(anchor="w", pady=(4, 4))
        self.meta = ttk.Label(outer, font=("Segoe UI", 10), justify="left"); self.meta.pack(anchor="w")
        self.scope = ttk.Label(outer, font=("Segoe UI", 10, "bold"), foreground="#155a8a"); self.scope.pack(anchor="w", pady=(8, 8))
        self.reason = ttk.Label(outer, wraplength=940, justify="left", foreground="#555"); self.reason.pack(anchor="w", pady=(0, 12))
        frame = ttk.LabelFrame(outer, text="Võimalikud ARC-i vasted (vali üks)", padding=10); frame.pack(fill="both", expand=True)
        self.candidate_list = tk.Listbox(frame, height=8, font=("Segoe UI", 11), exportselection=False); self.candidate_list.pack(fill="both", expand=True)
        ttk.Label(outer, text="Kui tegemist on uue mängijaga, sisesta tema täisnimi:").pack(anchor="w", pady=(14, 4))
        self.new_name = tk.StringVar(); self.new_entry = ttk.Entry(outer, textvariable=self.new_name, font=("Segoe UI", 11)); self.new_entry.pack(fill="x")
        actions = ttk.Frame(outer); actions.pack(fill="x", pady=16)
        self.match_btn = ttk.Button(actions, text="Kinnita valitud olemasolev mängija", command=self._match); self.match_btn.pack(side="left", expand=True, fill="x", padx=(0, 6), ipady=8)
        self.new_btn = ttk.Button(actions, text="Loo uus mängija ja seo identiteet", command=self._create_new); self.new_btn.pack(side="left", expand=True, fill="x", padx=(6, 0), ipady=8)
        self.status = ttk.Label(outer, text=f"Andmebaas: {self.db_path}", foreground="#555"); self.status.pack(anchor="w", side="bottom")

    def _show_current(self):
        if self.index >= len(self.queue):
            self.name.config(text="Ülevaatus lõpetatud")
            self.meta.config(text=f"Salvestatud {len(self.queue)} identiteediotsust.")
            self.scope.config(text="Järgmine samm: käivita all kuvatud mängude import uuesti.")
            self.reason.config(text=self._retry_commands())
            self.candidate_list.delete(0, "end"); self.match_btn.config(state="disabled"); self.new_btn.config(state="disabled"); self.new_entry.config(state="disabled")
            self.progress.config(text="Valmis"); return
        item = self.queue[self.index]
        self.progress.config(text=f"Identiteet {self.index + 1}/{len(self.queue)} · sama täisnimega esinemisi: {len(item['occurrences'])}")
        self.name.config(text=item["canonical_name"])
        games = sorted({o["game_id"] for o in item["occurrences"]})
        teams = sorted({team_name(self.con, o["team_id"]) for o in item["occurrences"]})
        jerseys = sorted({str(o["jersey"] or "—") for o in item["occurrences"]})
        self.meta.config(text=f"Allikas: {item['provider']}  |  Võistkonnad: {', '.join(teams)}  |  Särginumbrid: {', '.join(jerseys)}\nMängud: {len(games)}  |  Esinemisi: {len(item['occurrences'])}")
        self.scope.config(text=("PÜSIV OTSUS: rakendub sama allika täisnimele ka teistes mängudes ja hooaegadel." if item["reusable"] else "PIIRATUD OTSUS: täisnimi puudub; otsus kehtib ainult selle konkreetse mängu esinemisele."))
        self.reason.config(text=f"Näidisülevaatus: {item['raw_name']} · {item['reason']}")
        self.candidate_list.delete(0, "end")
        for candidate in item["candidates"]:
            basis = "täpne canonical_name" if candidate.get("match_basis") == "exact_canonical_name" else "resolver"
            self.candidate_list.insert("end", f"{candidate.get('canonical_name')}  |  ARC ID {candidate['player_id']}  |  skoor {candidate.get('confidence', '—')}  |  {basis}  |  staatus {candidate.get('identity_status', '—')}")
        if item["candidates"]: self.candidate_list.selection_set(0)
        self.new_name.set(item["canonical_name"] if item["reusable"] else "")
        self.match_btn.config(state="normal" if item["candidates"] else "disabled"); self.new_btn.config(state="normal"); self.new_entry.config(state="normal")

    def _selected_candidate(self):
        selected = self.candidate_list.curselection()
        return self.queue[self.index]["candidates"][selected[0]] if selected else None

    def _alias_status(self, player_id: int, raw_name: str) -> str:
        owners = [int(r[0]) for r in self.con.execute("SELECT player_id FROM player_aliases WHERE lower(trim(alias_name))=lower(trim(?))", (raw_name,)).fetchall()]
        if owners and any(owner != player_id for owner in owners):
            return f"Lühialias {raw_name} jäi muutmata; see on juba teise mängijaga seotud."
        self.con.execute("INSERT OR IGNORE INTO player_aliases (player_id, alias_name, source) VALUES (?, ?, 'manual_identity_review')", (player_id, raw_name))
        return f"Alias {raw_name} lisati või oli juba sama mängijaga seotud."

    def _save_decision(self, player_id: int | None, action: str, candidate_id: int | None, new_canonical: str | None = None):
        item = self.queue[self.index]
        evidence = {"source_name": item["canonical_name"], "reusable_across_games": item["reusable"], "occurrence_count": len(item["occurrences"]), "candidate_ids": [int(c["player_id"]) for c in item["candidates"]], "decision": action}
        self.con.execute("BEGIN")
        try:
            if new_canonical is not None:
                parts = new_canonical.split()
                first = item["first_name"] or (parts[0] if len(parts) >= 2 else None)
                last = item["last_name"] or (" ".join(parts[1:]) if len(parts) >= 2 else None)
                cur = self.con.execute("INSERT INTO players (first_name,last_name,canonical_name,identity_status) VALUES (?,?,?,'verified')", (first, last, new_canonical))
                player_id = int(cur.lastrowid)
            if player_id is None:
                raise ValueError("Manual identity decision has no ARC player_id")
            self.con.execute("""
                INSERT INTO manual_identity_resolutions
                    (provider, source_identity_key, canonical_source_name, first_name, last_name, arc_player_id, evidence_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_identity_key) DO UPDATE SET arc_player_id=excluded.arc_player_id,
                    canonical_source_name=excluded.canonical_source_name, first_name=excluded.first_name,
                    last_name=excluded.last_name, evidence_json=excluded.evidence_json, updated_at=CURRENT_TIMESTAMP
            """, (item["provider"], item["identity_key"], item["canonical_name"], item["first_name"], item["last_name"], player_id, json.dumps(evidence, ensure_ascii=False)))
            self.con.execute("UPDATE players SET identity_status='verified', updated_at=CURRENT_TIMESTAMP WHERE player_id=? AND identity_status='unverified'", (player_id,))
            alias_messages = set()
            for occurrence in item["occurrences"]:
                self.con.execute("""
                    INSERT INTO arc_manual_identity_reviews
                        (game_id, occurrence_key, raw_name, team_id, candidate_player_id, action, selected_player_id, evidence_json, decided_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(game_id, occurrence_key) DO UPDATE SET candidate_player_id=excluded.candidate_player_id,
                        action=excluded.action, selected_player_id=excluded.selected_player_id,
                        evidence_json=excluded.evidence_json, decided_at=excluded.decided_at
                """, (occurrence["game_id"], occurrence["key"], occurrence["raw_name"], occurrence["team_id"], candidate_id, action, player_id, json.dumps(evidence, ensure_ascii=False), datetime.now(timezone.utc).isoformat()))
                alias_messages.add(self._alias_status(player_id, occurrence["raw_name"]))
            self.con.commit()
        except Exception:
            self.con.rollback()
            raise
        self.status.config(text=f"Salvestatud ARC player_id={player_id}. " + " ".join(sorted(alias_messages)))
        self.index += 1
        self._show_current()

    def _match(self):
        candidate = self._selected_candidate()
        if candidate is None:
            messagebox.showwarning("Valik puudub", "Vali nimekirjast ARC-i mängija.")
            return
        details = player_details(self.con, int(candidate["player_id"]))
        if not messagebox.askyesno("Kinnita identiteet", f"Kas {self.queue[self.index]['canonical_name']} on sama mängija mis {details['canonical_name']} (ARC ID {details['player_id']})? Otsus rakendub kõigile sama täisnimega esinemistele."):
            return
        self._save_decision(int(candidate["player_id"]), "matched_existing", int(candidate["player_id"]))

    def _create_new(self):
        item = self.queue[self.index]
        canonical = self.new_name.get().strip()
        if not canonical:
            messagebox.showwarning("Täisnimi vajalik", "Sisesta uue mängija täisnimi.")
            return
        existing = self.con.execute("SELECT player_id FROM players WHERE lower(trim(canonical_name))=lower(trim(?))", (canonical,)).fetchall()
        if existing:
            messagebox.showwarning("Mängija on juba olemas", "Sama täisnimega ARC mängija on juba andmebaasis. Vali kandidaat, et vältida duplikaadi loomist.")
            return
        if not messagebox.askyesno("Kinnita uue mängija loomine", f"Loon uue ARC mängija '{canonical}'. Otsus seotakse sama allika täisnimega ka järgmistes mängudes. Jätkan?"):
            return
        self._save_decision(None, "created_new", None, new_canonical=canonical)

    def _retry_commands(self) -> str:
        matches = sorted({o["match_id"] for group in self.queue for o in group["occurrences"]})
        if not matches: return "Kõik selle järjekorra otsused on juba salvestatud."
        return "Käivita ARC põhikaustas iga mängu jaoks:\n\n" + "\n".join(f'node scripts/import/import_livestats_games.mjs --match-id "{match}"' for match in matches)

    def close(self): self.con.close(); self.root.destroy()


def main():
    parser = argparse.ArgumentParser(); parser.add_argument("--database", default="data/arc2.db"); args = parser.parse_args()
    db_path = Path(args.database).resolve(); root = tk.Tk()
    try: app = ReviewApp(root, db_path)
    except Exception as exc:
        messagebox.showerror("ARC identity review", str(exc)); root.destroy(); raise
    root.protocol("WM_DELETE_WINDOW", app.close); root.mainloop()


if __name__ == "__main__": main()
