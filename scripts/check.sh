#!/usr/bin/env sh
# Run the default AionsHome test suite, then the smoke suite.
# Usage: scripts/check.sh [extra pytest args...]
# Python: AIONSHOME_PYTHON override, then <repo>/.venv, then python3/python.
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
repo_root=$(CDPATH= cd -- "$script_dir/.." && pwd)
app_dir="$repo_root/aion-chat"
default_selection='not requires_cli and not requires_network and not requires_playwright and not slow and not smoke'

timeout_seconds=${AIONSHOME_TEST_TIMEOUT_SECONDS:-1800}
case "$timeout_seconds" in
    ''|*[!0-9]*)
        echo "check.sh: AIONSHOME_TEST_TIMEOUT_SECONDS must be a positive integer." >&2
        exit 2
        ;;
esac
# Same contract as check.ps1: zero is not a usable timeout.
if [ "$timeout_seconds" -le 0 ]; then
    echo "check.sh: AIONSHOME_TEST_TIMEOUT_SECONDS must be a positive integer." >&2
    exit 2
fi

# Soft wall-clock budget for the default suite. Exceeding it prints a warning
# with the slowest durations; it does not fail the gate (slower machines).
budget_seconds=${AIONSHOME_TEST_BUDGET_SECONDS:-600}
case "$budget_seconds" in
    ''|*[!0-9]*)
        echo "check.sh: AIONSHOME_TEST_BUDGET_SECONDS must be a positive integer." >&2
        exit 2
        ;;
esac
if [ "$budget_seconds" -le 0 ]; then
    echo "check.sh: AIONSHOME_TEST_BUDGET_SECONDS must be a positive integer." >&2
    exit 2
fi

python=${AIONSHOME_PYTHON:-}
if [ -z "$python" ]; then
    if [ -x "$repo_root/.venv/Scripts/python.exe" ]; then
        python="$repo_root/.venv/Scripts/python.exe"
    elif command -v python3 >/dev/null 2>&1; then
        python=python3
    else
        python=python
    fi
fi

if ! command -v "$python" >/dev/null 2>&1 && [ ! -x "$python" ]; then
    echo "check.sh: Python interpreter not found: $python" >&2
    echo "          Set AIONSHOME_PYTHON or create <repo>/.venv." >&2
    exit 2
fi

if ! "$python" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)'; then
    found=$("$python" --version 2>&1 || true)
    echo "check.sh: Python >= 3.12 is required (found: ${found:-unknown})." >&2
    echo "          Python 3.11 cannot parse routes/playground.py; rerun with AIONSHOME_PYTHON." >&2
    exit 2
fi

if ! "$python" -c 'import pytest, pytest_timeout' >/dev/null 2>&1; then
    echo "check.sh: pytest and pytest-timeout are required (see aion-chat/requirements-dev.txt)." >&2
    exit 2
fi

if ! "$python" -c 'import importlib.util as u, sys; sys.exit(0 if u.find_spec("ruff") and u.find_spec("pyright") else 1)' >/dev/null 2>&1; then
    echo "check.sh: ruff and pyright are required (see aion-chat/requirements-lint.txt)." >&2
    exit 2
fi

echo "==> Ruff"
(cd "$repo_root" && "$python" -m ruff check .)

echo "==> Pyright"
(cd "$repo_root" && "$python" -m pyright)

# OS-level watchdog: pytest-timeout's thread mode cannot interrupt a hung
# subprocess child (for example `node -e`), so run pytest with a hard limit.
run_with_timeout() {
    "$python" - "$timeout_seconds" "$@" <<'PY'
import os
import signal
import subprocess
import sys

timeout = float(sys.argv[1])
command = sys.argv[2:]

if sys.platform == "win32":
    process = subprocess.Popen(command, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        process.wait()
        print(f"check.sh: pytest timed out after {timeout:g}s; process tree killed.", file=sys.stderr)
        sys.exit(124)
else:
    process = subprocess.Popen(command, start_new_session=True)
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        process.wait()
        print(f"check.sh: pytest timed out after {timeout:g}s; process group killed.", file=sys.stderr)
        sys.exit(124)
sys.exit(code)
PY
}

cd "$app_dir"

echo "==> Default test suite"
default_start=$(date +%s)
set +e
run_with_timeout "$python" -m pytest -m "$default_selection" -q -p no:cacheprovider --durations=25 "$@"
default_status=$?
set -e
default_elapsed=$(( $(date +%s) - default_start ))
if [ "$default_status" -ne 0 ]; then
    echo "check.sh: default test suite failed (exit $default_status)." >&2
    exit "$default_status"
fi
echo "check.sh: default suite finished in ${default_elapsed}s (budget ${budget_seconds}s)."
if [ "$default_elapsed" -gt "$budget_seconds" ]; then
    echo "check.sh: default suite exceeded its ${budget_seconds}s budget; see the slowest durations above." >&2
fi

echo "==> Smoke suite"
set +e
run_with_timeout "$python" -m pytest -m smoke -q -p no:cacheprovider "$@"
smoke_status=$?
set -e
if [ "$smoke_status" -eq 5 ]; then
    if [ "$#" -eq 0 ]; then
        echo "check.sh: smoke suite collected no tests; the smoke gate must run at least one test." >&2
        exit 5
    fi
    echo "check.sh: no smoke tests matched the extra pytest filters; skipping the smoke gate."
    smoke_status=0
fi
if [ "$smoke_status" -ne 0 ]; then
    echo "check.sh: smoke suite failed (exit $smoke_status)." >&2
    exit "$smoke_status"
fi
exit 0
