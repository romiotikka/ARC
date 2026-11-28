#!/usr/bin/env python3
"""ARC identity review: rare, scoped human decisions.

Run from the ARC root:
    py arc_identity_review_tool/identity_review_app.py --database data/arc2.db

One decision covers one player-team-season (league, season, team code,
source name). It is saved to data/identity_overrides.json (commit it) and to
the database, and it survives rebuilds. Afterwards import the waiting games:
    node scripts/import/import_livestats_games.mjs --retry-reviews

The tool never edits players, aliases or provider IDs itself; the importer
applies decisions through the normal identity pipeline.
"""
from __future__ import annotations

import argparse
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

sys.path.insert(0, str(Path(__file__).resolve().parent))

from review_logic import (  # noqa: E402
    REASON_TEXT,
    decide_new_player,
    decide_same_as,
    load_queue,
    open_db,
    retry_command,
    team_names,
)
from scripts.identity.overrides import overrides_path  # noqa: E402


def _history_text(history: list[dict]) -> str:
    if not history:
        return "ajalugu puudub"
    parts = []
    for row in history:
        season = str(row["season_id"])
        label = f"{season[:4]}-{season[6:]}" if len(season) == 8 else season
        parts.append(f"{label} {row['team'] or row['team_code']} #{row['jerseys'] or '?'} ({row['games']} m)")
    return "; ".join(parts)


class ReviewApp:
    def __init__(self, root: tk.Tk, db_path: Path):
        self.root, self.db_path = root, db_path
        self.root.title("ARC – mängijaidentiteedi ülevaatus")
        self.root.geometry("1100x760")
        self.con = open_db(db_path)
        self.queue = load_queue(self.con)
        self.index = 0
        self.saved = 0
        self._build()
        self._show_current()

    def _build(self) -> None:
        outer = ttk.Frame(self.root, padding=18)
        outer.pack(fill="both", expand=True)
        self.progress = ttk.Label(outer, font=("Segoe UI", 10, "bold"))
        self.progress.pack(anchor="w")
        ttk.Separator(outer).pack(fill="x", pady=9)
        self.name = ttk.Label(outer, font=("Segoe UI", 22, "bold"))
        self.name.pack(anchor="w", pady=(4, 4))
        self.meta = ttk.Label(outer, font=("Segoe UI", 10), justify="left")
        self.meta.pack(anchor="w")
        self.reason = ttk.Label(outer, wraplength=1040, justify="left", foreground="#155a8a")
        self.reason.pack(anchor="w", pady=(8, 10))
        frame = ttk.LabelFrame(outer, text="ARC kandidaadid (vali üks, kui see on sama inimene)", padding=10)
        frame.pack(fill="both", expand=True)
        self.candidate_list = tk.Listbox(frame, height=9, font=("Segoe UI", 11), exportselection=False)
        self.candidate_list.pack(fill="both", expand=True)
        self.provider_info = ttk.Label(outer, wraplength=1040, justify="left", foreground="#555")
        self.provider_info.pack(anchor="w", pady=(8, 0))
        ttk.Label(outer, text="Märkus (valikuline):").pack(anchor="w", pady=(10, 2))
        self.note = tk.StringVar()
        ttk.Entry(outer, textvariable=self.note, font=("Segoe UI", 11)).pack(fill="x")
        actions = ttk.Frame(outer)
        actions.pack(fill="x", pady=14)
        self.match_btn = ttk.Button(actions, text="Sama inimene kui valitud kandidaat", command=self._match)
        self.match_btn.pack(side="left", expand=True, fill="x", padx=(0, 6), ipady=8)
        self.new_btn = ttk.Button(actions, text="Uus mängija (keegi neist ei ole)", command=self._new)
        self.new_btn.pack(side="left", expand=True, fill="x", padx=6, ipady=8)
        self.skip_btn = ttk.Button(actions, text="Jäta vahele", command=self._skip)
        self.skip_btn.pack(side="left", fill="x", padx=(6, 0), ipady=8)
        self.status = ttk.Label(outer, text=f"Andmebaas: {self.db_path}   ·   Otsused: {overrides_path(self.db_path)}", foreground="#555")
        self.status.pack(anchor="w", side="bottom")

    def _show_current(self) -> None:
        if self.index >= len(self.queue):
            self.name.config(text="Ülevaatus lõpetatud")
            self.meta.config(text=f"Salvestatud otsuseid: {self.saved}.")
            self.reason.config(text="Järgmine samm ARC kaustas:\n\n" + retry_command(self.db_path))
            self.candidate_list.delete(0, "end")
            self.provider_info.config(text="")
            for button in (self.match_btn, self.new_btn, self.skip_btn):
                button.config(state="disabled")
            self.progress.config(text="Valmis")
            return
        group = self.queue[self.index]
        scope = group.scope
        season = str(scope.season_id)
        self.progress.config(text=f"Otsus {self.index + 1}/{len(self.queue)} · mänge ootel: {len(group.games)}")
        self.name.config(text=group.display_name)
        teams = ", ".join(team_names(self.con, group.team_ids)) or scope.team_code
        jerseys = ", ".join(sorted(group.jerseys)) or "—"
        self.meta.config(text=(
            f"LiveStats nimi: {group.raw_name}   |   Tiim: {teams} ({scope.team_code})   |   "
            f"Hooaeg: {season[:4]}-{season[6:]}   |   Särk: {jerseys}\n"
            f"Otsus kehtib ainult selle tiimi ja hooaja kohta."
        ))
        self.reason.config(text=REASON_TEXT.get(group.reason_code, group.reason))
        self.candidate_list.delete(0, "end")
        for player_id, candidate in group.candidates.items():
            self.candidate_list.insert(
                "end",
                f"{candidate.get('canonical_name')}  ·  ARC {player_id}  ·  {_history_text(candidate.get('history', []))}",
            )
        # Never pre-select: a human must choose explicitly.
        self.candidate_list.selection_clear(0, "end")
        providers = [
            f"{info.get('provider')}: {info.get('canonical_name')} #{info.get('jersey_number') or '?'} (id {info.get('external_player_id')})"
            for info in group.provider_candidates
        ]
        self.provider_info.config(text=("Provideri andmed: " + "; ".join(providers)) if providers else "")
        self.note.set("")
        self.match_btn.config(state="normal" if group.candidates else "disabled")
        self.new_btn.config(state="normal")
        self.skip_btn.config(state="normal")

    def _selected_player(self) -> int | None:
        selected = self.candidate_list.curselection()
        if not selected:
            return None
        return list(self.queue[self.index].candidates)[selected[0]]

    def _match(self) -> None:
        player_id = self._selected_player()
        if player_id is None:
            messagebox.showwarning("Valik puudub", "Vali nimekirjast ARC mängija.")
            return
        group = self.queue[self.index]
        name = group.candidates[player_id].get("canonical_name")
        if not messagebox.askyesno("Kinnita", f"Kas {group.display_name} ({group.scope.team_code}) on sama inimene kui {name} (ARC {player_id})?"):
            return
        try:
            decide_same_as(self.con, self.db_path, group, player_id, self.note.get().strip() or None)
        except ValueError as error:
            messagebox.showerror("Otsust ei saa salvestada", str(error))
            return
        self._advance()

    def _new(self) -> None:
        group = self.queue[self.index]
        if group.candidates and not messagebox.askyesno(
            "Kinnita", f"Kas {group.display_name} on uus mängija, mitte keegi kandidaatidest?",
        ):
            return
        decide_new_player(self.con, self.db_path, group, self.note.get().strip() or None)
        self._advance()

    def _skip(self) -> None:
        self.index += 1
        self._show_current()

    def _advance(self) -> None:
        self.saved += 1
        self.status.config(text=f"Salvestatud: {self.queue[self.index].display_name}")
        self.index += 1
        self._show_current()

    def close(self) -> None:
        self.con.close()
        self.root.destroy()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", default="data/arc2.db")
    args = parser.parse_args()
    db_path = Path(args.database).resolve()
    root = tk.Tk()
    try:
        app = ReviewApp(root, db_path)
    except Exception as exc:
        messagebox.showerror("ARC identity review", str(exc))
        root.destroy()
        raise
    root.protocol("WM_DELETE_WINDOW", app.close)
    root.mainloop()


if __name__ == "__main__":
    main()
