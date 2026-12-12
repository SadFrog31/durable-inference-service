#!/usr/bin/env bash
set -euo pipefail
export UV_OFFLINE=1
uv sync --locked
export PATH="$PWD/.venv/bin:$PATH"
ruff format --check
ruff check
pytest -q
python scripts/demo.py
