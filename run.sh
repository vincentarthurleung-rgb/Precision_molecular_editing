#!/usr/bin/env bash
set -euo pipefail
PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PME_PYTHON:-$PROJECT_ROOT/work/venv/bin/python}"
export PYTHONPATH="$PROJECT_ROOT/src"
export PME_PROJECT_ROOT="$PROJECT_ROOT"
export PYTHONNOUSERSITE=1
case "${1:-}" in
  doctor|install-desktop|uninstall-desktop|desktop)
    CONFIG_PATH="$PROJECT_ROOT/configs/downloads.json"
    if [ ! -f "$CONFIG_PATH" ]; then
      CONFIG_PATH="$PROJECT_ROOT/configs/downloads.template.json"
    fi
    COMMAND="$1"
    export PYTHONSAFEPATH=1
    exec "$PYTHON_BIN" -m precision_molecular_editing --config "$CONFIG_PATH" "$COMMAND" "${@:2}"
    ;;
esac
CONFIG_PATH=${1:-$PROJECT_ROOT/configs/tempo_halogenation_2021.json}
case "$CONFIG_PATH" in
  outputs/batch.json|*/outputs/batch.json) CONFIG_PATH="$PROJECT_ROOT/configs/batch.json" ;;
  outputs/pilot.json|*/outputs/pilot.json) CONFIG_PATH="$PROJECT_ROOT/configs/pilot.json" ;;
  outputs/generalization/catalog.json|*/outputs/generalization/catalog.json) CONFIG_PATH="$PROJECT_ROOT/configs/catalog.json" ;;
  outputs/generalization/local_batch/profile.json|*/outputs/generalization/local_batch/profile.json) CONFIG_PATH="$PROJECT_ROOT/configs/local_batch.json" ;;
  outputs/generalization/oxygen/profile.json|*/outputs/generalization/oxygen/profile.json) CONFIG_PATH="$PROJECT_ROOT/configs/oxygen_incremental.json" ;;
  outputs/new_literature/pilot_profile.json|*/outputs/new_literature/pilot_profile.json) CONFIG_PATH="$PROJECT_ROOT/configs/tempo_pilot.json" ;;
  outputs/new_literature/profile.json|*/outputs/new_literature/profile.json) CONFIG_PATH="$PROJECT_ROOT/configs/tempo_halogenation_2021.json" ;;
  outputs/literature_trial/config.json|*/outputs/literature_trial/config.json) CONFIG_PATH="$PROJECT_ROOT/configs/oxygen_insertion.json" ;;
  outputs/generalization/orglett/profile.json|*/outputs/generalization/orglett/profile.json) CONFIG_PATH="$PROJECT_ROOT/configs/orglett.json" ;;
  outputs/production/profile.json|*/outputs/production/profile.json) CONFIG_PATH="$PROJECT_ROOT/configs/production.json" ;;
  outputs/production/orglett/profile.json|*/outputs/production/orglett/profile.json) CONFIG_PATH="$PROJECT_ROOT/configs/production_orglett.json" ;;
  outputs/production/ammonia/profile.json|*/outputs/production/ammonia/profile.json) CONFIG_PATH="$PROJECT_ROOT/configs/production_ammonia.json" ;;
  outputs/production/jacs/profile.json|*/outputs/production/jacs/profile.json) CONFIG_PATH="$PROJECT_ROOT/configs/production_jacs.json" ;;
esac
COMMAND=${2:-workflow-dry-run}
export PYTHONSAFEPATH=1
exec "$PYTHON_BIN" -m precision_molecular_editing --config "$CONFIG_PATH" "$COMMAND" "${@:3}"
