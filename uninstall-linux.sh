#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if ! command -v python3 >/dev/null 2>&1; then
    echo "[ERROR] python3 is required to uninstall Anycubic OrcaSlicer Plugin." >&2
    exit 1
fi

exec python3 "$SCRIPT_DIR/install_linux.py" --uninstall "$@"
