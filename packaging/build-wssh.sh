#!/usr/bin/env bash
set -euo pipefail

output=$1
mkdir -p "$output"
output=$(realpath "$output")
cd "$(dirname "$0")/../cli"

case "$(uname -m)" in
    x86_64) native=x64 ;;
    aarch64) native=arm64 ;;
    *) echo 'Unsupported architecture for the wssh workspace.' >&2; exit 1 ;;
esac

bun install --frozen-lockfile --ignore-scripts
bun build --compile --define 'process.env.OPENTUI_LIBC="glibc"' ./workspaces.ts --outfile "$output/wssh-ui"
mkdir -p "$output/licenses"
cp node_modules/@opentui/core-linux-"$native"/{LICENSE*,FFMPEG-SOURCE.md,AUTHORS-LIBWEBP,PATENTS-LIBWEBP} "$output/licenses/"
cp LICENSE-BUN.md "$output/licenses/"
