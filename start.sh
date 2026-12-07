#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RAINBOT_DIR="${RAINBOT_DIR:-$SCRIPT_DIR}"
cd "$RAINBOT_DIR"

if [ -f .env ]; then
  set -a
  source .env
  set +a
fi

RAINBOT_DIR="${RAINBOT_DIR:-$SCRIPT_DIR}"
PYTHON_BIN="${PYTHON_BIN:-$RAINBOT_DIR/pyenv/bin/python}"

cd "$RAINBOT_DIR"
exec "$PYTHON_BIN" rainbot.py
