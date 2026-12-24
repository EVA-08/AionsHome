param(
    [string]$Python = $env:AIONSHOME_PYTHON
)

$ErrorActionPreference = 'Stop'

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$appDir = Join-Path $repoRoot 'aion-chat'
$defaultSelection = 'not requires_cli and not requires_network and not requires_playwright and not slow and not smoke'

$timeoutSeconds = 1800
if ($env:AIONSHOME_TEST_TIMEOUT_SECONDS) {
    $parsed = 0
    if (-not [int]::TryParse($env:AIONSHOME_TEST_TIMEOUT_SECONDS, [ref]$parsed) -or $parsed -le 0) {
        Write-Host 'AIONSHOME_TEST_TIMEOUT_SECONDS must be a positive integer.' -ForegroundColor Red
        exit 2
    }
    $timeoutSeconds = $parsed
}

# Soft wall-clock budget for the default suite. Exceeding it prints a warning
# with the slowest durations; it does not fail the gate (slower machines).
$budgetSeconds = 600
if ($env:AIONSHOME_TEST_BUDGET_SECONDS) {
    $parsed = 0
    if (-not [int]::TryParse($env:AIONSHOME_TEST_BUDGET_SECONDS, [ref]$parsed) -or $parsed -le 0) {
        Write-Host 'AIONSHOME_TEST_BUDGET_SECONDS must be a positive integer.' -ForegroundColor Red
        exit 2
    }
    $budgetSeconds = $parsed
}

function Resolve-Python {
    param([string]$Requested)
    if ($Requested) {
        $command = Get-Command $Requested -ErrorAction SilentlyContinue
        if ($command) { return $command.Source }
        if (Test-Path -LiteralPath $Requested) { return (Resolve-Path -LiteralPath $Requested).Path }
        throw "Python interpreter not found: $Requested"
    }
    $venvPython = Join-Path $repoRoot '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $venvPython) { return $venvPython }
    $command = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    throw 'No python.exe found. Activate a Python >= 3.12 environment, pass -Python, or set AIONSHOME_PYTHON.'
}

function ConvertTo-CommandLineArgument {
    param([string]$Value)
    if ($Value -notmatch '[\s"]') { return $Value }
    return '"' + ($Value -replace '(\\*)"', '$1$1\"') + '"'
}

function Invoke-Pytest {
    param(
        [string[]]$Arguments,
        [int]$TimeoutSeconds
    )
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = $Python
    $startInfo.WorkingDirectory = $appDir
    $startInfo.UseShellExecute = $false
    $startInfo.Arguments = (($Arguments | ForEach-Object { ConvertTo-CommandLineArgument $_ }) -join ' ')
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $startInfo
    try {
        if (-not $process.Start()) { throw 'Could not start pytest.' }
        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            try { $process.Kill($true) } catch { $process.Kill() }
            $process.WaitForExit()
            Write-Host ("pytest timed out after {0}s; killed the process tree." -f $TimeoutSeconds) -ForegroundColor Red
            return 124
        }
        return $process.ExitCode
    } finally {
        $process.Dispose()
    }
}

try {
    $Python = Resolve-Python $Python
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 2
}

& $Python -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)'
if ($LASTEXITCODE -ne 0) {
    $found = (& $Python --version 2>&1) -join ' '
    Write-Host ("check.ps1: Python >= 3.12 is required (found: {0})." -f $found) -ForegroundColor Red
    Write-Host '          Python 3.11 cannot parse routes/playground.py; rerun with -Python or AIONSHOME_PYTHON.' -ForegroundColor Red
    exit 2
}

& $Python -c 'import sys
try:
    import pytest, pytest_timeout
except Exception:
    sys.exit(1)'
if ($LASTEXITCODE -ne 0) {
    Write-Host 'check.ps1: pytest and pytest-timeout are required (see aion-chat/requirements-dev.txt).' -ForegroundColor Red
    exit 2
}

& $Python -c 'import importlib.util as u, sys
sys.exit(0 if u.find_spec("ruff") and u.find_spec("pyright") else 1)'
if ($LASTEXITCODE -ne 0) {
    Write-Host 'check.ps1: ruff and pyright are required (see aion-chat/requirements-lint.txt).' -ForegroundColor Red
    exit 2
}

Write-Host '==> Ruff'
Push-Location -LiteralPath $repoRoot
try {
    & $Python -m ruff check .
    $ruffStatus = $LASTEXITCODE
    if ($ruffStatus -ne 0) {
        Write-Host ("check.ps1: ruff failed (exit {0})." -f $ruffStatus) -ForegroundColor Red
        exit $ruffStatus
    }
    Write-Host '==> Pyright'
    & $Python -m pyright
    $pyrightStatus = $LASTEXITCODE
    if ($pyrightStatus -ne 0) {
        Write-Host ("check.ps1: pyright failed (exit {0})." -f $pyrightStatus) -ForegroundColor Red
        exit $pyrightStatus
    }
} finally {
    Pop-Location
}

$pytestArgs = @($args)

Write-Host '==> Default test suite'
$defaultTimer = [System.Diagnostics.Stopwatch]::StartNew()
$defaultStatus = Invoke-Pytest -Arguments (@('-m', 'pytest', '-m', $defaultSelection, '-q', '-p', 'no:cacheprovider', '--durations=25') + $pytestArgs) -TimeoutSeconds $timeoutSeconds
$defaultTimer.Stop()
$defaultElapsed = [math]::Round($defaultTimer.Elapsed.TotalSeconds, 1)
if ($defaultStatus -ne 0) {
    Write-Host ("check.ps1: default test suite failed (exit {0})." -f $defaultStatus) -ForegroundColor Red
    exit $defaultStatus
}
Write-Host ("check.ps1: default suite finished in {0}s (budget {1}s)." -f $defaultElapsed, $budgetSeconds)
if ($defaultElapsed -gt $budgetSeconds) {
    Write-Host ("check.ps1: default suite exceeded its {0}s budget; see the slowest durations above." -f $budgetSeconds) -ForegroundColor Yellow
}

Write-Host '==> Smoke suite'
$smokeStatus = Invoke-Pytest -Arguments (@('-m', 'pytest', '-m', 'smoke', '-q', '-p', 'no:cacheprovider') + $pytestArgs) -TimeoutSeconds $timeoutSeconds
if ($smokeStatus -eq 5) {
    if ($pytestArgs.Count -eq 0) {
        Write-Host 'check.ps1: smoke suite collected no tests; the smoke gate must run at least one test.' -ForegroundColor Red
        exit 5
    }
    Write-Host 'check.ps1: no smoke tests matched the extra pytest filters; skipping the smoke gate.'
    $smokeStatus = 0
}
if ($smokeStatus -ne 0) {
    Write-Host ("check.ps1: smoke suite failed (exit {0})." -f $smokeStatus) -ForegroundColor Red
    exit $smokeStatus
}
exit 0
