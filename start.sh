#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

if [[ ! -x "$DIR/.venv/bin/python" ]]; then
  echo "Creating Python virtual environment..."
  python3 -m venv "$DIR/.venv"
  "$DIR/.venv/bin/pip" install --no-cache-dir -r "$DIR/requirements.txt"
fi

exec "$DIR/.venv/bin/python" "$DIR/teledrive_cli.py" serve "$@"
