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

Write-Host "Stopping the bot on AWS..." -ForegroundColor Cyan

ssh -i "$pem" "${sshUser}@${sshHost}" "sudo systemctl stop tele-monitor"

Write-Host "AWS bot stopped." -ForegroundColor Green
