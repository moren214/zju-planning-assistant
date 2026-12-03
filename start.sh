#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"

SERVER_PY=""
if [[ -f "$APP_DIR/server.py" ]]; then
  SERVER_PY="$APP_DIR/server.py"
else
  for cand in "$APP_DIR"/*.py; do
    [[ -f "$cand" ]] || continue
    if grep -q "StudyPlannerHandler" "$cand" 2>/dev/null; then
      SERVER_PY="$cand"
      break
    fi
  done
  if [[ -z "$SERVER_PY" ]]; then
    for cand in "$APP_DIR"/*.py; do
      [[ -f "$cand" ]] || continue
      SERVER_PY="$cand"
      break
    done
  fi
fi

if [[ -z "$SERVER_PY" ]]; then
  echo "[ERROR] Server Python script (*.py) not found in $APP_DIR" >&2
  exit 1
fi

PY_BIN=""
if command -v python3 >/dev/null 2>&1; then
  PY_BIN="python3"
elif command -v python >/dev/null 2>&1; then
  PY_BIN="python"
else
  echo "[ERROR] Python 3.10+ not found in PATH." >&2
  exit 1
fi

export PYTHONUTF8=1
exec "$PY_BIN" "$SERVER_PY" "$@"
