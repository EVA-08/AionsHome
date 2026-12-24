param(
    [string]$Python = $env:AIONSHOME_PYTHON
)

$ErrorActionPreference = 'Stop'

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path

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

try {
    $Python = Resolve-Python $Python
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 2
}

& $Python -c 'import importlib.util as u; import sys; sys.exit(0 if u.find_spec("ruff") and u.find_spec("pyright") else 1)'
if ($LASTEXITCODE -ne 0) {
    Write-Host 'lint.ps1: ruff and pyright are required (see aion-chat/requirements-lint.txt).' -ForegroundColor Red
    exit 2
}

Push-Location -LiteralPath $repoRoot
try {
    Write-Host '==> Ruff'
    & $Python -m ruff check .
    if ($LASTEXITCODE -ne 0) {
        Write-Host ("lint.ps1: ruff failed (exit {0})." -f $LASTEXITCODE) -ForegroundColor Red
        exit $LASTEXITCODE
    }

    Write-Host '==> Pyright'
    & $Python -m pyright
    if ($LASTEXITCODE -ne 0) {
        Write-Host ("lint.ps1: pyright failed (exit {0})." -f $LASTEXITCODE) -ForegroundColor Red
        exit $LASTEXITCODE
    }
} finally {
    Pop-Location
}
exit 0
