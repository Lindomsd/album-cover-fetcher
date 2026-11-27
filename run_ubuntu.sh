#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if ! command -v python3 >/dev/null 2>&1; then
    echo "Error: python3 was not found. Install it with:" >&2
    echo "  sudo apt update && sudo apt install -y python3 python3-tk python3-venv python3-pip" >&2
    exit 1
fi

# GUI mode needs tkinter when no CLI arguments are provided.
if [[ $# -eq 0 ]] && ! python3 -c "import tkinter" >/dev/null 2>&1; then
    echo "Error: Python's Tkinter GUI library (python3-tk) is not installed." >&2
    echo "Install it on Ubuntu/Debian with:" >&2
    echo "  sudo apt update && sudo apt install -y python3-tk python3-venv python3-pip" >&2
    echo "" >&2
    echo "Or run in terminal mode without a GUI:" >&2
    echo "  ./run_ubuntu.sh --cli /path/to/your/music" >&2
    exit 1
fi

VENV_DIR="$SCRIPT_DIR/.venv"
STAMP_FILE="$VENV_DIR/.deps_installed"

if [[ -x "$VENV_DIR/bin/python" && -f "$STAMP_FILE" ]]; then
    exec "$VENV_DIR/bin/python" "$SCRIPT_DIR/app.py" "$@"
fi

# If system packages (e.g. apt python3-mutagen python3-send2trash python3-pil) are already present, run directly.
if python3 -c "import mutagen, send2trash" >/dev/null 2>&1; then
    exec python3 "$SCRIPT_DIR/app.py" "$@"
fi

if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    echo "Creating virtual environment in .venv..."
    if ! python3 -m venv --system-site-packages "$VENV_DIR"; then
        echo "" >&2
        echo "Could not create virtual environment (python3-venv may be missing)." >&2
        echo "On Ubuntu/Debian, install dependencies with either:" >&2
        echo "  sudo apt update && sudo apt install -y python3-tk python3-venv python3-pip" >&2
        echo "Or install the Ubuntu packages directly:" >&2
        echo "  sudo apt update && sudo apt install -y python3-tk python3-mutagen python3-send2trash python3-pil" >&2
        exit 1
    fi
fi

echo "Installing Python dependencies into .venv..."
"$VENV_DIR/bin/python" -m pip install --upgrade pip >/dev/null 2>&1 || true
"$VENV_DIR/bin/python" -m pip install -r "$SCRIPT_DIR/requirements.txt"
touch "$STAMP_FILE"

exec "$VENV_DIR/bin/python" "$SCRIPT_DIR/app.py" "$@"
