#!/usr/bin/env sh
# Run ruff and pyright from the repository root.
# Python: AIONSHOME_PYTHON override, then <repo>/.venv, then python3/python.
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
repo_root=$(CDPATH= cd -- "$script_dir/.." && pwd)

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
    echo "lint.sh: Python interpreter not found: $python" >&2
    echo "         Set AIONSHOME_PYTHON or create <repo>/.venv." >&2
    exit 2
fi

if ! "$python" -c 'import importlib.util as u, sys; sys.exit(0 if u.find_spec("ruff") and u.find_spec("pyright") else 1)'; then
    echo "lint.sh: ruff and pyright are required (see aion-chat/requirements-lint.txt)." >&2
    exit 2
fi

cd "$repo_root"

echo "==> Ruff"
"$python" -m ruff check .

echo "==> Pyright"
"$python" -m pyright

exit 0
