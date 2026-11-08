[CmdletBinding()]
param(
    [ValidateSet("Start", "Stop", "Restart", "Status", "Deploy", "Rollback", "Releases", "Install", "Uninstall", "Run")]
    [string]$Action = "Start",
    # Deploy: the commit or ref to deploy (default: this checkout's HEAD).
    [string]$Commit = "HEAD"
)
$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$logs = Join-Path $repo ".cockpit\jarvis\logs"
$taskName = "Jarvis"
# Releases run their own code from .cockpit\releases\<commit>; data and .env stay in this checkout.
$env:AI_COCKPIT_HOME = $repo
Remove-Item Env:VIRTUAL_ENV -ErrorAction SilentlyContinue

function Get-Release {
    $pointer = Join-Path $repo ".cockpit\releases\current.json"
    if (-not (Test-Path $pointer)) { return $null }
    $commit = (Get-Content $pointer -Raw | ConvertFrom-Json).commit
    return Join-Path $repo (".cockpit\releases\" + $commit.Substring(0, 12))
}

function Get-Python {
    # The host's own commands run from the current release; before the first one, from this checkout.
    $release = Get-Release
    if ($release) { return Join-Path $release "backend\.venv\Scripts\python.exe" }
    return Join-Path $repo "backend\.venv\Scripts\python.exe"
}

function Invoke-Host([string[]]$arguments) {
    $release = Get-Release
    $backend = if ($release) { Join-Path $release "backend" } else { Join-Path $repo "backend" }
    Push-Location $backend
    try { & (Get-Python) -m app.jarvis_tasks.personal_host @arguments } finally { Pop-Location }
}

function Get-HostStatus { return (Invoke-Host @("status") | Out-String | ConvertFrom-Json) }

function Wait-Ready {
    $deadline = [DateTime]::UtcNow.AddSeconds(180)
    do {
        Start-Sleep -Milliseconds 700
        $current = Get-HostStatus
        if ($current.status -eq "Needs attention") { throw "Needs attention: $($current.message) Inspect $logs" }
    } while ($current.status -ne "Ready" -and [DateTime]::UtcNow -lt $deadline)
    if ($current.status -ne "Ready") { throw "Needs attention: startup did not reach Ready. Inspect $logs" }
    Write-Host "Ready - $($current.transport.public_url)/settings (release $($current.release.Substring(0, 12)))"
    Write-Host "Logs: $logs"
}

function Start-Jarvis {
    if (-not (Get-Release)) {
        Write-Host "No release yet; building one from $Commit."
        Invoke-Host @("deploy", $Commit)
        if ($LASTEXITCODE -ne 0) { throw "The first release could not be built. Inspect $logs" }
    }
    $current = Get-HostStatus
    if ($current.status -eq "Stopped") {
        if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
            # Under the logon task the host outlives this shell and any session that started it.
            Start-ScheduledTask -TaskName $taskName
        } else {
            Invoke-Host @("check") | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "Needs attention: Tailscale setup check failed." }
            Start-Serve -Wait:$false
        }
    }
    Wait-Ready
}

function Start-Serve([switch]$Wait) {
    New-Item -ItemType Directory -Path $logs -Force | Out-Null
    $backend = Join-Path (Get-Release) "backend"
    Start-Process -FilePath (Get-Python) -ArgumentList @("-m", "app.jarvis_tasks.personal_host", "serve") -WorkingDirectory $backend -WindowStyle Hidden -Wait:$Wait -RedirectStandardOutput (Join-Path $logs "personal-host.out.log") -RedirectStandardError (Join-Path $logs "personal-host.err.log") | Out-Null
}

switch ($Action) {
    "Start" { Start-Jarvis }
    "Stop" {
        Invoke-Host @("stop")
        if ($LASTEXITCODE -ne 0) { throw "Shutdown was not confirmed." }
    }
    "Restart" {
        # Also how the supervisor itself picks up a newer release's code.
        Invoke-Host @("stop")
        if ($LASTEXITCODE -ne 0) { throw "Shutdown was not confirmed." }
        Start-Jarvis
    }
    "Status" { Invoke-Host @("status") }
    "Deploy" {
        Invoke-Host @("deploy", $Commit)
        if ($LASTEXITCODE -ne 0) { throw "The deploy did not go through; see the outcome above and $logs" }
    }
    "Rollback" {
        Invoke-Host @("rollback")
        if ($LASTEXITCODE -ne 0) { throw "The rollback did not go through; see the outcome above and $logs" }
    }
    "Releases" { Invoke-Host @("releases") }
    "Run" {
        # The logon task's action: wait for Tailscale, then run the host in the foreground.
        # Each step is logged: at logon nobody sees this window, and a silent failure leaves Jarvis down.
        New-Item -ItemType Directory -Path $logs -Force | Out-Null
        $runLog = Join-Path $logs "jarvis-run.log"
        function Write-Run([string]$text) { Add-Content -Path $runLog -Value "$([DateTime]::Now.ToString('s')) $text" }
        try {
            Write-Run "Run started (release $(Get-Release))"
            $deadline = [DateTime]::UtcNow.AddMinutes(5)
            do {
                Invoke-Host @("check") *> $null
                if ($LASTEXITCODE -eq 0) { break }
                Start-Sleep -Seconds 10
            } while ([DateTime]::UtcNow -lt $deadline)
            Write-Run "Tailscale check exit $LASTEXITCODE; starting the host"
            Start-Serve -Wait
            Write-Run "Host exited (see personal-host.err.log)"
        } catch {
            Write-Run "Run failed: $($_.Exception.Message)"
            throw
        }
    }
    "Install" {
        $script = Join-Path $PSScriptRoot "jarvis.ps1"
        $taskAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`" Run" -WorkingDirectory $repo
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
        $taskSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
        $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $taskName -Action $taskAction -Trigger $trigger -Settings $taskSettings -Principal $principal -Description "Starts the Jarvis supervisor at logon." -Force | Out-Null
        Write-Host "Jarvis now starts at logon (scheduled task '$taskName'). Remove it with scripts/jarvis.ps1 Uninstall."
    }
    "Uninstall" {
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
        Write-Host "Jarvis no longer starts at logon."
    }
}
