# Start the two background services the OCR pipeline needs:
#   1. The OCR sidecar (keeps the LayoutLMv3 model in RAM — port 8077)
#   2. The Celery worker (consumes tasks from Redis queue 'invoices')
#
# Both run detached, with logs in this directory. Re-run this after a
# reboot or any time the View Invoices page shows "Uploaded" forever.
#
# Usage from a PowerShell prompt in the repo root:
#     .\start-services.ps1

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot

Write-Host "Stopping any old sidecar / worker processes..."
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object {
    $_.CommandLine -match "ocr_engine\.scripts\.serve" -or
    $_.CommandLine -match "celery"
} | ForEach-Object {
    try { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } catch { }
}
Start-Sleep -Seconds 2

Write-Host "Starting OCR sidecar (port 8077)..."
Start-Process -FilePath "$Root\ocr_engine\.venv\Scripts\python.exe" `
    -ArgumentList "-m", "ocr_engine.scripts.serve", `
                  "--model", "D:\invoice_artifacts\champ-v2-resumed" `
    -WorkingDirectory $Root `
    -WindowStyle Hidden `
    -RedirectStandardOutput "$Root\ocr_engine_sidecar.log" `
    -RedirectStandardError  "$Root\ocr_engine_sidecar.err.log"

Write-Host "Waiting for sidecar to come up..."
$deadline = (Get-Date).AddSeconds(120)
while ((Get-Date) -lt $deadline) {
    try {
        $r = Invoke-RestMethod -Uri "http://127.0.0.1:8077/health" -TimeoutSec 2
        if ($r.status -eq "ok") { Write-Host "  sidecar OK"; break }
    } catch { Start-Sleep -Seconds 2 }
}

# CRITICAL: start the Celery worker AFTER the sidecar is warm. If it
# starts first, the first task in the queue takes ~85s (subprocess
# fallback loads the model from disk). With the sidecar warm, every
# task uses the in-memory model and completes in ~5–7s.
Write-Host "Starting Celery worker..."
Start-Process -FilePath "$Root\backend\venv\Scripts\python.exe" `
    -ArgumentList "-m", "celery", "-A", "app.workers.celery_app", `
                  "worker", "--loglevel=info", "--pool=solo", `
                  "-Q", "invoices,invoices.dlq" `
    -WorkingDirectory "$Root\backend" `
    -WindowStyle Hidden `
    -RedirectStandardOutput "$Root\celery_worker.log" `
    -RedirectStandardError  "$Root\celery_worker.err.log"

Write-Host "Waiting for worker to come up..."
$deadline = (Get-Date).AddSeconds(60)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 2
    if (Test-Path "$Root\celery_worker.log") {
        if (Select-String -Path "$Root\celery_worker.log" -Pattern "ready" -Quiet) {
            Write-Host "  worker OK"; break
        }
    }
}

Write-Host ""
Write-Host "All services running. Logs:"
Write-Host "  $Root\ocr_engine_sidecar.log"
Write-Host "  $Root\celery_worker.log"
