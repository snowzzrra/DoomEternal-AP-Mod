#!/bin/bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
RELEASE_ROOT="$(realpath -m "$REPO_ROOT/build/release")"
BUILD_DIR="$(realpath -m "${1:-$RELEASE_ROOT/build/client}")"
SOURCE_DIR="${DOOMEAP_WINDOWS_CLIENT_DIR:-$RELEASE_ROOT/build/client}"
case "$BUILD_DIR/" in "$RELEASE_ROOT/"*) ;; *) echo "Native output outside release root" >&2; exit 1;; esac
helpers=(save_death_probe.exe APSessionOwner.exe)
for name in "${helpers[@]}"; do
    if [[ ! -f "$SOURCE_DIR/$name" || ! -s "$SOURCE_DIR/$name" ]]; then
        echo "Missing $name. Set DOOMEAP_WINDOWS_CLIENT_DIR to shared/client from the Windows build." >&2
        exit 1
    fi
done
mkdir -p "$BUILD_DIR"
for name in "${helpers[@]}"; do
    if [[ "$(realpath "$SOURCE_DIR/$name")" != "$(realpath -m "$BUILD_DIR/$name")" ]]; then
        cp "$SOURCE_DIR/$name" "$BUILD_DIR/$name"
    fi
done
echo "SAVE_HELPERS windows-msvc output=$BUILD_DIR"
