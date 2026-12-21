$rootDir = Resolve-Path "$PSScriptRoot\.."
$pem = if (Test-Path "$rootDir\tele-monitor.pem") { "$rootDir\tele-monitor.pem" } else { ".\tele-monitor.pem" }
$envFile = "$rootDir\.env"
$sshHost = $env:SSH_HOST
$sshUser = if ($env:SSH_USER) { $env:SSH_USER } else { "ubuntu" }

if ((-not $sshHost) -and (Test-Path $envFile)) {
    foreach ($line in Get-Content $envFile) {
        if ($line -match '^\s*SSH_HOST\s*=\s*(.+)$') { $sshHost = $Matches[1].Trim().Trim('"').Trim("'") }
        if ($line -match '^\s*SSH_USER\s*=\s*(.+)$') { $sshUser = $Matches[1].Trim().Trim('"').Trim("'") }
    }
}

if (-not $sshHost) {
    Write-Host "ERROR: SSH_HOST is not set in environment or .env." -ForegroundColor Red
    exit 1
}

if (-not (Test-Path $pem)) {
    Write-Host "ERROR: SSH key not found at $pem. Cannot verify AWS bot status." -ForegroundColor Red
    exit 1
}

Write-Host "Checking if the AWS bot is running..." -ForegroundColor Cyan

$rawStatus = ssh -o BatchMode=yes -o ConnectTimeout=8 -i "$pem" "${sshUser}@${sshHost}" "systemctl is-active tele-monitor" 2>&1
$status = if ($rawStatus) { ($rawStatus | Select-Object -Last 1).ToString().Trim() } else { "" }

if ($status -eq "active" -or $status -eq "activating") {
    Write-Host ""
    Write-Host "BLOCKED: The AWS bot is currently running ($status)." -ForegroundColor Red
    Write-Host "Stop it first with:" -ForegroundColor Yellow
    Write-Host "  ssh -i `"$pem`" ${sshUser}@${sshHost} `"sudo systemctl stop tele-monitor`"" -ForegroundColor Yellow
    Write-Host "Then run this script again." -ForegroundColor Yellow
    exit 1
}

if ($status -notin @("inactive", "failed")) {
    Write-Host ""
    Write-Host "BLOCKED: Could not confirm AWS bot is stopped (received: '$status')." -ForegroundColor Red
    if ($rawStatus) {
        Write-Host ($rawStatus | Out-String).Trim() -ForegroundColor Yellow
    }
    exit 1
}

Write-Host "AWS bot is stopped. Safe to run locally." -ForegroundColor Green
Write-Host ""
Set-Location "$rootDir"
python main.py
