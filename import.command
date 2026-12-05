#!/bin/bash
# Import blackbox logs over USB and the SD card video into videos/flight_<timestamp>.
# Examples  ./import.command          (import, then delete the SD card video and erase the drone's blackbox flash)
#           ./import.command --keep   (preserve both originals)
trap 'status=$?; read -r -p "Press Enter to close this window "; exit "$status"' EXIT
cd "$(dirname "$0")" || exit
# Finder may not inherit the PATH entries for uv and Homebrew from the shell configuration.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

uv run fpv-uploader import "$@"
