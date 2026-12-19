param(
    [Parameter(Mandatory)][string]$Target,
    [Parameter(Mandatory)][string]$RunningMarker
)

$ErrorActionPreference = 'Stop'
$Target = [IO.Path]::GetFullPath($Target)
$sessionId = [Diagnostics.Process]::GetCurrentProcess().SessionId

try {
    # The guard relaunches the tray, so retire all matching guards first.
    # Re-enumerate to catch a tray process launched just before its guard exited.
    for ($pass = 0; $pass -lt 4; $pass++) {
        $all = @(Get-CimInstance Win32_Process -Filter "Name='CampusReconnect.exe' AND SessionId=$sessionId" -OperationTimeoutSec 5)
        $unreadable = @($all | Where-Object { -not $_.ExecutablePath })
        if ($unreadable.Count -gt 0) {
            throw ('Cannot inspect CampusReconnect.exe process path (elevated or inaccessible): ' + (($unreadable | ForEach-Object { $_.ProcessId }) -join ', '))
        }
        $matchesAtTarget = @($all | Where-Object {
            [IO.Path]::GetFullPath($_.ExecutablePath).Equals($Target, [StringComparison]::OrdinalIgnoreCase)
        })
        if ($matchesAtTarget.Count -eq 0) { exit 0 }

        [IO.File]::WriteAllText($RunningMarker, 'running')
        $ordered = $matchesAtTarget | Sort-Object -Property @{
            Expression = { $_.CommandLine -match '(?:^|\s)--guard(?:\s|$)' }; Descending = $true
        }
        foreach ($entry in $ordered) {
            $process = Get-Process -Id $entry.ProcessId -ErrorAction SilentlyContinue
            if (-not $process -or $process.HasExited) { continue }
            $procPath = $null
            try {
                $procPath = $process.Path
            } catch {
                if ($process.HasExited) { continue }
                throw ('Cannot inspect CampusReconnect.exe process path for PID ' + $entry.ProcessId)
            }
            if (-not $procPath) {
                if ($process.HasExited) { continue }
                throw ('Cannot inspect CampusReconnect.exe process path for PID ' + $entry.ProcessId)
            }
            if (-not [IO.Path]::GetFullPath($procPath).Equals($Target, [StringComparison]::OrdinalIgnoreCase)) { continue }
            if ($entry.CommandLine -match '(?:^|\s)--guard(?:\s|$)') {
                [IO.File]::WriteAllText($RunningMarker + '.guard', 'running')
            }
            try {
                $process.Kill()
            } catch [InvalidOperationException] {
                if (-not $process.HasExited) { throw }
            }
            if (-not $process.WaitForExit(3000)) { throw 'Old CampusReconnect process did not exit.' }
        }
    }
    throw 'CampusReconnect continued to relaunch during the upgrade.'
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
