#!/usr/bin/env bash
set -euo pipefail
PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PME_PYTHON:-$PROJECT_ROOT/work/venv/bin/python}"
if [[ ! -x "$PYTHON_BIN" ]]; then
  python3 -m venv "$PROJECT_ROOT/work/venv"
fi
"$PYTHON_BIN" -m pip install -e "$PROJECT_ROOT[downloads,cloudflare]"
if [[ ! -f "$PROJECT_ROOT/configs/downloads.json" ]]; then
  cp "$PROJECT_ROOT/configs/downloads.template.json" "$PROJECT_ROOT/configs/downloads.json"
fi
export PLAYWRIGHT_BROWSERS_PATH="$PROJECT_ROOT/work/download_browser"
"$PYTHON_BIN" -m playwright install chromium
"$PYTHON_BIN" -c 'from playwright.sync_api import sync_playwright; p=sync_playwright().start(); b=p.chromium.launch(); print("Chromium ready"); b.close(); p.stop()'
