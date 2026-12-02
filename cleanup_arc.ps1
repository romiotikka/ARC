# ARC puhastus. Vaikimisi ainult näitab, mida kustutaks.
# Päriselt kustutamiseks:  powershell -ExecutionPolicy Bypass -File cleanup_arc.ps1 -Apply
param([switch]$Apply)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$targets = @(
  # --- vanad katsetused ja ChatGPT-aegsed parandusskriptid (pole gitis) ---
  "archive",
  "docs/archive",
  ".agents",                                   # tühi
  ".cache/arc_identity_test",                  # testide jäägid
  ".pytest_cache",

  # --- asendatud tööriistad ---
  "scripts/utilities/populate_game_dates.py",  # käivitas liiga saidi koguja (Cloudflare taga); asendab collect_livestats_game_dates.mjs
  "scripts/utilities/normalize_player_names.py", # ainult lugev ülevaade; asendab scripts/diagnostics/identity_report.py
  "scripts/utilities",
  "scripts/diagnostics/audit_player_identity_conflicts.py", # asendab identity_report.py
  "data/estlatbl/estlatbl_2026_games.csv",     # kasutas ainult kustutatud init_database.mjs
  "data/estlatbl",

  # --- ühekordsed failid ---
  "data/estlatbl_page.html",                   # turvakontrolli leht
  "logs/estlatbl-update.log",
  "data/arc2.before-rebuild-20261129T181528Z.db"  # 1 GB; uus varukoopia tekib compact_arc.mjs-iga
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
Get-ChildItem -Recurse -Directory -Force -Filter "__pycache__" -ErrorAction SilentlyContinue | Where-Object { $_.FullName -notmatch "\\.git\\" } | ForEach-Object {
  "    (cache) " + $_.FullName.Substring($PSScriptRoot.Length + 1)
  if ($Apply) { Remove-Item -LiteralPath $_.FullName -Recurse -Force }
}
""
"Kokku: {0:N2} GB" -f ($total / 1GB)
if (-not $Apply) { "Midagi ei kustutatud. Käivita uuesti -Apply lipuga." }
else { "Valmis. Kustuta ka see skript: git rm cleanup_arc.ps1; siis commit." }
