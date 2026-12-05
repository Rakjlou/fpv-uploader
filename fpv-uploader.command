#!/bin/bash
# Open the fpv-uploader interactive menu.
trap 'status=$?; if [ "$status" -ne 0 ]; then read -r -p "Press Enter to close this window "; fi; exit "$status"' EXIT
cd "$(dirname "$0")" || exit
# Finder may not inherit the PATH entries for uv and Homebrew from the shell configuration.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

uv run fpv-uploader tui "$@"
