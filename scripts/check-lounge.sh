#!/usr/bin/env sh
# Independent Visitor Lounge check entry.
#
# Always runs the Lounge suite with the Lounge virtual environment (never the
# root .venv), from the Lounge directory, under an OS-level total timeout.
# The root scripts/check.sh intentionally runs only the aion-chat suite.
#
# Usage: scripts/check-lounge.sh [extra pytest args...]
# Env:   AIONSHOME_LOUNGE_PYTHON       override the Lounge interpreter
#        AIONSHOME_LOUNGE_TEST_TIMEOUT_SECONDS  total wall-clock bound (default 900)
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
repo_root=$(CDPATH= cd -- "$script_dir/.." && pwd)
lounge_dir="$repo_root/AionsHome-Visitor-Lounge"

timeout_seconds=${AIONSHOME_LOUNGE_TEST_TIMEOUT_SECONDS:-900}
case "$timeout_seconds" in
    ''|*[!0-9]*)
        echo "check-lounge.sh: AIONSHOME_LOUNGE_TEST_TIMEOUT_SECONDS must be a positive integer." >&2
        exit 2
        ;;
esac
if [ "$timeout_seconds" -le 0 ]; then
    echo "check-lounge.sh: AIONSHOME_LOUNGE_TEST_TIMEOUT_SECONDS must be a positive integer." >&2
    exit 2
fi

python=${AIONSHOME_LOUNGE_PYTHON:-}
if [ -z "$python" ]; then
    if [ -x "$lounge_dir/.venv/Scripts/python.exe" ]; then
        python="$lounge_dir/.venv/Scripts/python.exe"
    elif [ -x "$lounge_dir/.venv/bin/python" ]; then
        python="$lounge_dir/.venv/bin/python"
    else
        echo "check-lounge.sh: Lounge virtual environment not found under $lounge_dir/.venv." >&2
        echo "                 Create it with: cd AionsHome-Visitor-Lounge && python -m venv .venv" >&2
        exit 2
    fi
fi

# Force a Lounge virtual environment: reject the root .venv or a bare python.
case "$python" in
    */AionsHome-Visitor-Lounge/.venv/*) ;;
    *)
        echo "check-lounge.sh: refusing interpreter '$python'; it is not inside AionsHome-Visitor-Lounge/.venv." >&2
        exit 2
        ;;
esac

if [ ! -x "$python" ] && ! command -v "$python" >/dev/null 2>&1; then
    echo "check-lounge.sh: Lounge Python interpreter not found: $python" >&2
    exit 2
fi

if ! "$python" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
    found=$("$python" --version 2>&1 || true)
    echo "check-lounge.sh: Python >= 3.11 is required (found: ${found:-unknown})." >&2
    exit 2
fi

if ! "$python" -c 'import pytest, pytest_timeout' >/dev/null 2>&1; then
    echo "check-lounge.sh: pytest and pytest-timeout are required in the Lounge venv." >&2
    echo '                 Run: AionsHome-Visitor-Lounge/.venv/bin/python -m pip install -e ".[dev]"' >&2
    exit 2
fi

# OS-level watchdog: pytest-timeout's thread mode cannot interrupt a hung
# subprocess child, so run pytest with a hard wall-clock limit as well.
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
        print(f"check-lounge.sh: pytest timed out after {timeout:g}s; process tree killed.", file=sys.stderr)
        sys.exit(124)
else:
    process = subprocess.Popen(command, start_new_session=True)
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        process.wait()
        print(f"check-lounge.sh: pytest timed out after {timeout:g}s; process group killed.", file=sys.stderr)
        sys.exit(124)
sys.exit(code)
PY
}

cd "$lounge_dir"

echo "==> Visitor Lounge test suite"
# -v makes pytest print the full node id before a test starts. pytest-timeout's
# thread method terminates the process on timeout, so this is what names the
# hung test in the output (a quiet run only prints the file path).
set +e
run_with_timeout "$python" -m pytest -v -p no:cacheprovider "$@"
status=$?
set -e
if [ "$status" -ne 0 ]; then
    echo "check-lounge.sh: Lounge test suite failed (exit $status)." >&2
    exit "$status"
fi
exit 0
