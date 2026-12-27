#!/usr/bin/env bash
set -euo pipefail

echo "=== Discord Agents Gateway Setup ==="

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 not found. Please install Python 3.11+." >&2
  exit 1
fi

for agent in agy codex; do
  if ! command -v "$agent" >/dev/null 2>&1; then
    echo "Install and sign in to '$agent' if you want to run its gateway."
  fi
done

if [ ! -d ".venv" ]; then
  echo "Creating virtual environment (.venv)..."
  python3 -m venv .venv
fi

echo "Installing Python dependencies..."
./.venv/bin/pip install --upgrade pip >/dev/null
./.venv/bin/pip install -r requirements.txt

echo ""
echo "Dependencies installed. Choose one gateway or set up both with separate Discord bots."
for agent in agy codex; do
  echo ""
  echo "$agent (.env.$agent)"
  echo "  ./.venv/bin/python gateway.py --agent $agent setup"
  echo "  ./.venv/bin/python gateway.py --agent $agent start"
  echo "  ./.venv/bin/python gateway.py --agent $agent service  # optional systemd unit"
done
