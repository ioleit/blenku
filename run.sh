#!/usr/bin/env bash
# Run blenku locally.
#
# What it does: starts the web server (pages at /, JSON API at /api) against a
#   SQLite file, creating and migrating the database on first start.
# Prerequisites: uv (https://docs.astral.sh/uv/). Dependencies install on first run.
# Usage:
#   ./run.sh              # http://127.0.0.1:8765, data in ./data/blenku.db
#   ./run.sh test         # full test suite incl. phone + desktop browser tests
#   ./run.sh test-fast    # skip the browser tests
#   BLENKU_HOST=0.0.0.0 ./run.sh   # reachable from the phone on the same network
# Environment: BLENKU_DB, BLENKU_HOST, BLENKU_PORT, BLENKU_TZ (see README.md)
set -euo pipefail
cd "$(dirname "$0")"

command -v uv >/dev/null || { echo "error: uv not found; install it with 'pipx install uv' (or 'brew install uv' on a Mac)" >&2; exit 1; }

case "${1:-serve}" in
  serve)
    exec uv run python -m blenku ;;
  test)
    uv run playwright install webkit chromium >/dev/null
    exec uv run pytest -q ;;
  test-fast)
    exec uv run pytest -q -m "not ui" ;;
  *)
    echo "usage: $0 [serve|test|test-fast]" >&2; exit 2 ;;
esac
