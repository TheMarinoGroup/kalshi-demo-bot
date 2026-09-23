# Macro LIVE pilot launcher. Dry-run unless -LiveSubmit AND MACRO_LIVE_ARMED=1.
# HUD/API: http://127.0.0.1:8082
# Data:    data/macro-live-pilot/   (not Dig6 data/ or data/live-pilot/)
# Orders:  client_order_id prefix MACRO-
# Does not start the Dig6 desk (paper :8080 / live :8081).
param(
    [switch]$LiveSubmit
)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot
Write-Host "Macro LIVE pilot  desk=macro-live"
Write-Host "HUD:  http://127.0.0.1:8082"
Write-Host "Data: data/macro-live-pilot/"
Write-Host "OID:  MACRO-"
if ($LiveSubmit) {
    Write-Host "Mode: --live-submit (also requires MACRO_LIVE_ARMED=1; otherwise the process refuses to arm)"
} else {
    Write-Host "Mode: dry-run (no order POST). Arm with -LiveSubmit and `$env:MACRO_LIVE_ARMED='1'."
}
Write-Host "Ctrl+C stops."
$cmd = @("-m", "kalshi_pbot", "macro-live")
if ($LiveSubmit) {
    $cmd += "--live-submit"
}
python @cmd
