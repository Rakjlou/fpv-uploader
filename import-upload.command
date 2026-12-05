#!/bin/bash
# Import the flight, then wait for Enter before editing and uploading to YouTube.
# Options apply to the upload. For example, ./import-upload.command --unlisted
trap 'status=$?; read -r -p "Press Enter to close this window "; exit "$status"' EXIT
cd "$(dirname "$0")" || exit
# Finder may not inherit the PATH entries for uv and Homebrew from the shell configuration.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

uv run fpv-uploader import
status=$?
if [ "$status" -ne 0 ]; then
    printf '\n\033[31mImport failed: nothing will be uploaded.\033[0m\n'
    exit "$status"
fi

printf '\n\033[32mImport done. You can unplug the drone and remove the SD card.\033[0m\n'
read -r -p "Press Enter to start the edit and the YouTube upload (Ctrl+C to stop here) " || exit

uv run fpv-uploader run "$@"
