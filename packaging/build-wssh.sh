#!/usr/bin/env bash
set -euo pipefail

output=$1
mkdir -p "$output"
output=$(realpath "$output")
cd "$(dirname "$0")/../cli"

case "${2:-$(uname -m)}" in
    amd64|x86_64) target=x64 ;;
    arm64|aarch64) target=arm64 ;;
    *) echo 'Unsupported architecture for the wssh workspace.' >&2; exit 1 ;;
esac

bun install --frozen-lockfile --ignore-scripts --os=linux --cpu="$target"
bun build --compile --target="bun-linux-$target" --define 'process.env.OPENTUI_LIBC="glibc"' ./workspaces.ts --outfile "$output/wssh-ui"
mkdir -p "$output/licenses"
cp node_modules/@opentui/core-linux-"$target"/{LICENSE*,FFMPEG-SOURCE.md,AUTHORS-LIBWEBP,PATENTS-LIBWEBP} "$output/licenses/"
cp LICENSE-BUN.md "$output/licenses/"
