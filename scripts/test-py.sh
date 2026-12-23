#!/usr/bin/env bash
# Run the Python unit tests with whichever interpreter is available.
# Override with: PYTHON=/path/to/python scripts/test-py.sh
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  for candidate in .venv/bin/python .venv-mac/bin/python python3; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c "import fastapi, httpx" >/dev/null 2>&1; then
      PY="$candidate"
      break
    fi
  done
fi
if [ -z "$PY" ]; then
  echo "No Python interpreter with the server dependencies found. Run: pip install -r server/requirements.txt" >&2
  exit 1
fi

exec "$PY" -W ignore::DeprecationWarning -m unittest discover -s server -p 'test_*.py' -t . "$@"
