<#
  Closes the bot's open trades when you ask. Demo accounts only.
  Shows what is open and asks before closing. Your own MT5 trades are left alone.
  Usage:  powershell -ExecutionPolicy Bypass -File scripts\sell.ps1               # everything
          powershell -ExecutionPolicy Bypass -File scripts\sell.ps1 EURUSD        # one pair (or several)
          powershell -ExecutionPolicy Bypass -File scripts\sell.ps1 --list        # only show open trades
          powershell -ExecutionPolicy Bypass -File scripts\sell.ps1 --night       # bedtime: also no new trades until 06:00
          powershell -ExecutionPolicy Bypass -File scripts\sell.ps1 --night 07:30 # the same, until 07:30
          powershell -ExecutionPolicy Bypass -File scripts\sell.ps1 --resume      # end the night pause early
          powershell -ExecutionPolicy Bypass -File scripts\sell.ps1 --yes         # don't ask first
#>
$backend = Join-Path (Split-Path -Parent $PSScriptRoot) "backend"
Push-Location $backend
try {
    & ".\.venv\Scripts\python.exe" close_trades.py @args
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $code
