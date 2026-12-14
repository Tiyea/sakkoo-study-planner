#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if ! uv sync --quiet 2>/dev/null; then
  echo "uv sync failed on default index — retrying runflare mirror…" >&2
  UV_INDEX_URL=https://mirror-pypi.runflare.com/simple/ uv sync --quiet
fi
exec uv run python -m app.main
