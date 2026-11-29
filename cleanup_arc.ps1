# ARC puhastus. Vaikimisi ainult näitab, mida kustutaks.
# Päriselt kustutamiseks:  powershell -ExecutionPolicy Bypass -File cleanup_arc.ps1 -Apply
param([switch]$Apply)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$targets = @(
  # --- ajutised töökaustad ja jupid (vanad auditid, testide jäägid) ---
  ".tmp-2021-22-mapping-audit-20261115",
  ".tmp-arc-rebuild",
  ".tmp-import-fij4VH",
  ".tmp-phase2-extended-20261113",
  ".tmp-phase2-validation-20261112",
  ".tmp-test",
  ".tmp-audit-json.mjs",
  ".tmp-audit-known.mjs",
  ".tmp-checkids.mjs",
  ".tmp-othermatches.mjs",
  ".tmp-snippet.mjs",
  ".tmp-test-fibahtml.mjs",
  ".pytest_cache",
  "__pycache__",

  # --- ChatGPT patchid ja nende juhendid ---
  "ARC_identity_review_v3_patch.zip",
  "ARC_identity_review_v4_patch.zip",
  "ARC_reprocess_all_v5_patch.zip",
  "README_ARC_IDENTITY_REVIEW_V3.txt",
  "README_ARC_IDENTITY_REVIEW_V4.txt",
  "README_ARC_REPROCESS_ALL_V5.txt",
  "notes.docx",                      # 0 baiti
  "identity_audit.json",             # vana auditi väljund (koopia on ka Projectis)

  # --- asendatud / katkised skriptid ---
  "scripts/import/import_livestats_games.before_v5.mjs",
  "scripts/import/init_database.mjs",            # asendab rebuild_arc.mjs + config/leagues.json
  "scripts/core/init_database.py",               # sama, Pythoni duplikaat
  "scripts/utilities/reset_arc_database.py",     # asendab rebuild_arc.mjs
  "scripts/identity/repair_player_identity.py",  # kirjutas otse DB-sse, rebuild kaotaks muudatused; asendab review tool + overrides
  "scripts/identity/providers/migrate_player_identity.py",  # tühi fail
  "scripts/diagnostics/analyze_earliest_corruption.py",     # impordib olematut lineup_segment_generator'it
  "scripts/diagnostics/forensic_state_divergence.py",       # sama
  "scripts/migration",                           # tühi
  "scripts/repair",                              # tühi
  "database/migrations",                         # tühi
  "tests/test_mapping_browser_batch.mjs",        # sõltub .tmp-2021-22 kaustast (ühekordne töö, tulemus on data/estlatbl_2021_22_mapping_overrides.csv)
  "tests/test_api_sports.py",                    # pole test, vaid käsitsi API kontroll (sama on scripts/identity/manual_api_sports_status.py)

  # --- vanad andmebaasikoopiad (alles jäävad arc2.db + viimane rebuildi-eelne varukoopia) ---
  "data/arc_test.db",
  "data/arc2_1131_clean.db",
  "data/arc2_backup.db",
  "data/arc2_before_clean_import.db",
  "data/arc2_before_db_test.db",
  "data/arc2_empty.db",
  "data/arc2_identity_test.db",
  "data/arc2_pre_fresh_identity_reset_20261110_214447.db",
  "data/arc2.backup.20261118-005550.db",
  "data/arc2.before_identity_review_20261120_175049.db",
  "data/arc2.before-full-reset.20261118-005802.db",
  "data/data_backup",

  # --- vana lineup-generaatori silumisraportid ---
  "logs/deadball_batch_investigation_A_detailed.json",
  "logs/deadball_batch_investigation_A.json",
  "logs/deadball_grouping_compare.json",
  "logs/earliest_corruption_report.json",
  "logs/failed_remove_followup_audit_after_fix.json",
  "logs/failed_remove_followup_audit.json",
  "logs/forensic_state_divergence_report.json",
  "logs/player_identity_audit.json",
  "logs/remove_recovery_investigation.json",
  "logs/starter_state_audit.json",
  "logs/transition_mutation_audit_groupA.json"
)

$total = 0
foreach ($t in $targets) {
  if (-not (Test-Path -LiteralPath $t)) { continue }
  $size = (Get-ChildItem -LiteralPath $t -Recurse -Force -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum
  if ($null -eq $size) { $size = 0 }
  $total += $size
  "{0,10:N1} MB  {1}" -f ($size / 1MB), $t
  if ($Apply) {
    git rm -r -q --cached --ignore-unmatch -- $t 2>$null | Out-Null
    Remove-Item -LiteralPath $t -Recurse -Force
  }
}
""
"Kokku: {0:N2} GB" -f ($total / 1GB)
if (-not $Apply) { "Midagi ei kustutatud. Käivita uuesti -Apply lipuga." }
else { "Valmis. Vaata 'git status' ja tee commit." }
