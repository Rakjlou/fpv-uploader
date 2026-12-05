#!/bin/bash
# Run fpv-uploader on the videos in videos/.
# Examples  ./upload.command            (upload publicly)
#           ./upload.command --dry-run  (render locally)
#           ./upload.command --unlisted
trap 'status=$?; read -r -p "Press Enter to close this window "; exit "$status"' EXIT
cd "$(dirname "$0")" || exit
# Finder may not inherit the PATH entries for uv and Homebrew from the shell configuration.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

uv run fpv-uploader run "$@"
