#!/usr/bin/env bash
set -euo pipefail
PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="$PROJECT_ROOT/work"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/desktop.log"

export PME_PROJECT_ROOT="$PROJECT_ROOT"
export PYTHONNOUSERSITE=1

if [[ ! -x "$PROJECT_ROOT/work/venv/bin/python" ]]; then
  python3 "$PROJECT_ROOT/scripts/bootstrap.py" --setup-only >>"$LOG_FILE" 2>&1 || {
    msg="首次初始化失败，请查看日志：$LOG_FILE"
    echo "$msg" >&2
    command -v zenity >/dev/null 2>&1 && zenity --error --title="分子精准编辑工作台" --text="$msg" || true
    exit 1
  }
fi

if [[ ! -f "$PROJECT_ROOT/configs/downloads.json" && -f "$PROJECT_ROOT/configs/downloads.template.json" ]]; then
  cp "$PROJECT_ROOT/configs/downloads.template.json" "$PROJECT_ROOT/configs/downloads.json"
fi

export PYTHONPATH="$PROJECT_ROOT/src"
exec "$PROJECT_ROOT/work/venv/bin/python" -P -m precision_molecular_editing --config "$PROJECT_ROOT/configs/downloads.json" desktop "$@" >>"$LOG_FILE" 2>&1
