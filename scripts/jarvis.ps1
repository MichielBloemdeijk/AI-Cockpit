[CmdletBinding()]
param(
    [ValidateSet("Start", "Stop", "Restart", "Status", "Deploy", "Rollback", "Releases", "Install", "Uninstall", "Run", "Browser")]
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
    "Browser" {
        # Jarvis's own Chrome profile, the one workers' browsers use: sign in to the sites they may use.
        # Close it before a worker needs the browser; Chrome opens one profile in one place at a time.
        $profileDir = Join-Path $repo ".cockpit\jarvis\browser-profile"
        New-Item -ItemType Directory -Force $profileDir | Out-Null
        $chrome = @("$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
                    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
                    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
        if (-not $chrome) { throw "Chrome is not installed" }
        Start-Process $chrome -ArgumentList @("--user-data-dir=$profileDir", "--no-first-run", "about:blank")
    }
    "Status" {
        Invoke-Host @("status")
        $info = Get-ScheduledTaskInfo -TaskName $taskName -ErrorAction SilentlyContinue
        if ($info) { Write-Host "Logon task: last run $($info.LastRunTime), result $($info.LastTaskResult), next $($info.NextRunTime)" }
    }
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
        function Write-Incident([string]$summary) {
            # The backend imports this file (services/incidents.py), so a failed start becomes a finding.
            $line = [ordered]@{ kind = "host_start_failed"; component = "jarvis_run"; summary = $summary; key = $summary
                severity = "critical"; evidence = @{ run_log = $runLog }; at = [DateTime]::UtcNow.ToString("o") }
            Add-Content -Path (Join-Path $repo ".cockpit\jarvis\incidents.jsonl") -Value ($line | ConvertTo-Json -Compress)
        }
        $stateFile = Join-Path $repo ".cockpit\jarvis\personal-host.json"
        if (Test-Path $stateFile) {
            # The 10-minute backstop runs this too: a host that is up needs nothing (status probes cost a check).
            $state = Get-Content $stateFile -Raw | ConvertFrom-Json
            if ($state.status -ne "Stopped" -and $state.pid -and (Get-Process -Id $state.pid -ErrorAction SilentlyContinue)) { return }
        }
        try {
            Write-Run "Run started (release $(Get-Release); user $env:USERNAME; uv $([bool](Get-Command uv -ErrorAction SilentlyContinue)); node $([bool](Get-Command node -ErrorAction SilentlyContinue)))"
            if (-not (Get-Release)) { throw "No release is selected (.cockpit\releases\current.json)." }
            if (-not (Test-Path (Get-Python))) { throw "The release's Python is missing: $(Get-Python)" }
            $deadline = [DateTime]::UtcNow.AddMinutes(5)
            do {
                Invoke-Host @("check") *> $null
                if ($LASTEXITCODE -eq 0) { break }
                Start-Sleep -Seconds 10
            } while ([DateTime]::UtcNow -lt $deadline)
            Write-Run "Tailscale check exit $LASTEXITCODE; starting the host"
            Start-Serve -Wait
            $errors = Join-Path $logs "personal-host.err.log"
            $tail = if (Test-Path $errors) { (Get-Content $errors -Tail 5) -join " " } else { "" }
            Write-Run "Host exited: $tail"
            if (-not (Test-Path (Join-Path $repo ".cockpit\jarvis\personal-host.stop"))) {
                Write-Incident "The Jarvis host exited without being asked to stop: $tail"
            }
        } catch {
            Write-Run "Run failed: $($_.Exception.Message)"
            Write-Incident "The logon start of Jarvis failed: $($_.Exception.Message)"
            throw
        }
    }
    "Install" {
        $script = Join-Path $PSScriptRoot "jarvis.ps1"
        $taskAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`" Run" -WorkingDirectory $repo
        $logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
        $logon.Delay = "PT30S"  # the network and Tailscale come up after logon
        # Backstop: every 10 minutes, start Jarvis when it isn't running (Run returns at once when it is).
        $backstop = New-ScheduledTaskTrigger -Once -At ([DateTime]::Now.Date) -RepetitionInterval (New-TimeSpan -Minutes 10)
        $trigger = @($logon, $backstop)
        $taskSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
        $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $taskName -Action $taskAction -Trigger $trigger -Settings $taskSettings -Principal $principal -Description "Starts the Jarvis supervisor at logon." -Force | Out-Null
        Write-Host "Jarvis now starts at logon and is restarted within 10 minutes when it stops (scheduled task '$taskName'). Remove it with scripts/jarvis.ps1 Uninstall."
    }
    "Uninstall" {
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
        Write-Host "Jarvis no longer starts at logon."
    }
}
