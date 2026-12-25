#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

VENV=".venv"
PYTHON="$VENV/bin/python"

if [[ ! -x "$PYTHON" ]]; then
  echo "Creating virtual environment in $VENV..."
  python3 -m venv "$VENV"
  "$PYTHON" -m pip install -r requirements.txt
fi

if [[ "${1:-}" == "--update" ]]; then
  echo "Updating yt-dlp and yt-dlp-ejs..."
  "$PYTHON" -m pip install -U yt-dlp yt-dlp-ejs
  shift
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "[WARN] ffmpeg not found. Install it (e.g. brew install ffmpeg) to enable MP4 conversion."
fi

if ! command -v deno >/dev/null 2>&1 && ! command -v node >/dev/null 2>&1 && ! command -v bun >/dev/null 2>&1; then
  echo "[WARN] No JS runtime found (deno, node, or bun). YouTube downloads may fail with HTTP 403."
fi

exec "$PYTHON" web_downloader.py "$@"
