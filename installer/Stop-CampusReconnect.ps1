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
        $matchesAtTarget = @(Get-CimInstance Win32_Process -Filter "Name='CampusReconnect.exe' AND SessionId=$sessionId" -OperationTimeoutSec 5 |
            Where-Object { $_.ExecutablePath -eq $Target })
        if ($matchesAtTarget.Count -eq 0) { exit 0 }

        [IO.File]::WriteAllText($RunningMarker, 'running')
        $ordered = $matchesAtTarget | Sort-Object -Property @{
            Expression = { $_.CommandLine -match '(?:^|\s)--guard(?:\s|$)' }; Descending = $true
        }
        foreach ($entry in $ordered) {
            $process = Get-Process -Id $entry.ProcessId -ErrorAction SilentlyContinue
            if (-not $process -or $process.HasExited -or $process.Path -ne $Target) { continue }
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
