# Independent Visitor Lounge check entry.
#
# Always runs the Lounge suite with the Lounge virtual environment (never the
# root .venv), from the Lounge directory, under an OS-level total timeout.
# The root scripts/check.ps1 intentionally runs only the aion-chat suite.
#
# Usage: scripts/check-lounge.ps1 [extra pytest args...]
# Env:   AIONSHOME_LOUNGE_PYTHON       override the Lounge interpreter
#        AIONSHOME_LOUNGE_TEST_TIMEOUT_SECONDS  total wall-clock bound (default 900)
#        AIONSHOME_LOUNGE_TEST_BUDGET_SECONDS   soft suite budget (default 600)

$ErrorActionPreference = 'Stop'
$Python = $env:AIONSHOME_LOUNGE_PYTHON

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$loungeDir = Join-Path $repoRoot 'AionsHome-Visitor-Lounge'

$timeoutSeconds = 900
if ($env:AIONSHOME_LOUNGE_TEST_TIMEOUT_SECONDS) {
    $parsed = 0
    if (-not [int]::TryParse($env:AIONSHOME_LOUNGE_TEST_TIMEOUT_SECONDS, [ref]$parsed) -or $parsed -le 0) {
        Write-Host 'AIONSHOME_LOUNGE_TEST_TIMEOUT_SECONDS must be a positive integer.' -ForegroundColor Red
        exit 2
    }
    $timeoutSeconds = $parsed
}

# Soft wall-clock budget; exceeding it prints a warning with top durations.
$budgetSeconds = 600
if ($env:AIONSHOME_LOUNGE_TEST_BUDGET_SECONDS) {
    $parsed = 0
    if (-not [int]::TryParse($env:AIONSHOME_LOUNGE_TEST_BUDGET_SECONDS, [ref]$parsed) -or $parsed -le 0) {
        Write-Host 'AIONSHOME_LOUNGE_TEST_BUDGET_SECONDS must be a positive integer.' -ForegroundColor Red
        exit 2
    }
    $budgetSeconds = $parsed
}

function Resolve-LoungePython {
    param([string]$Requested)
    if ($Requested) {
        $command = Get-Command $Requested -ErrorAction SilentlyContinue
        if ($command) { $candidate = $command.Source }
        elseif (Test-Path -LiteralPath $Requested) { $candidate = (Resolve-Path -LiteralPath $Requested).Path }
        else { throw "Lounge Python interpreter not found: $Requested" }
    } else {
        $candidate = Join-Path $loungeDir '.venv\Scripts\python.exe'
        if (-not (Test-Path -LiteralPath $candidate)) {
            throw "Lounge virtual environment not found: $candidate. Create it in AionsHome-Visitor-Lounge with: python -m venv .venv"
        }
        $candidate = (Resolve-Path -LiteralPath $candidate).Path
    }

    # Force a Lounge virtual environment: the interpreter must live in
    # <...>/AionsHome-Visitor-Lounge/.venv/. The root .venv is rejected.
    $venvDir = Split-Path -Parent (Split-Path -Parent $candidate)
    if ((Split-Path -Leaf $venvDir) -ne '.venv' -or
        (Split-Path -Leaf (Split-Path -Parent $venvDir)) -ne 'AionsHome-Visitor-Lounge') {
        throw "check-lounge.ps1: refusing interpreter '$candidate'; it is not inside AionsHome-Visitor-Lounge/.venv."
    }
    return $candidate
}

function ConvertTo-CommandLineArgument {
    param([string]$Value)
    if ($Value -notmatch '[\s"]') { return $Value }
    return '"' + ($Value -replace '(\\*)"', '$1$1\"') + '"'
}

function Invoke-LoungePytest {
    param(
        [string[]]$Arguments,
        [int]$TimeoutSeconds
    )
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = $Python
    $startInfo.WorkingDirectory = $loungeDir
    $startInfo.UseShellExecute = $false
    $startInfo.Arguments = (($Arguments | ForEach-Object { ConvertTo-CommandLineArgument $_ }) -join ' ')
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $startInfo
    try {
        if (-not $process.Start()) { throw 'Could not start pytest.' }
        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            try { $process.Kill($true) } catch { $process.Kill() }
            $process.WaitForExit()
            Write-Host ("check-lounge.ps1: pytest timed out after {0}s; killed the process tree." -f $TimeoutSeconds) -ForegroundColor Red
            return 124
        }
        return $process.ExitCode
    } finally {
        $process.Dispose()
    }
}

try {
    $Python = Resolve-LoungePython $Python
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 2
}

& $Python -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'
if ($LASTEXITCODE -ne 0) {
    $found = (& $Python --version 2>&1) -join ' '
    Write-Host ("check-lounge.ps1: Python >= 3.11 is required (found: {0})." -f $found) -ForegroundColor Red
    exit 2
}

& $Python -c 'import sys
try:
    import pytest, pytest_timeout
except Exception:
    sys.exit(1)'
if ($LASTEXITCODE -ne 0) {
    Write-Host 'check-lounge.ps1: pytest and pytest-timeout are required in the Lounge venv.' -ForegroundColor Red
    Write-Host '                  Run: AionsHome-Visitor-Lounge\.venv\Scripts\python.exe -m pip install -e ".[dev]"' -ForegroundColor Red
    exit 2
}

Write-Host '==> Visitor Lounge test suite'
# -v makes pytest print the full node id before a test starts. pytest-timeout's
# thread method terminates the process on timeout, so this is what names the
# hung test in the output (a quiet run only prints the file path).
$timer = [System.Diagnostics.Stopwatch]::StartNew()
$status = Invoke-LoungePytest -Arguments (@('-m', 'pytest', '-v', '-p', 'no:cacheprovider', '--durations=25') + $args) -TimeoutSeconds $timeoutSeconds
$timer.Stop()
if ($status -ne 0) {
    Write-Host ("check-lounge.ps1: Lounge test suite failed (exit {0})." -f $status) -ForegroundColor Red
    exit $status
}
$elapsed = [math]::Round($timer.Elapsed.TotalSeconds, 1)
Write-Host ("check-lounge.ps1: Lounge suite finished in {0}s (budget {1}s)." -f $elapsed, $budgetSeconds)
if ($elapsed -gt $budgetSeconds) {
    Write-Host ("check-lounge.ps1: Lounge suite exceeded its {0}s budget; see the slowest durations above." -f $budgetSeconds) -ForegroundColor Yellow
}
exit 0
