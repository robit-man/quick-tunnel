#!/usr/bin/env bash
set -euo pipefail

target=$1
output=$2
revision=98aef7916eb8473a0c9031b8d2ecd114dd182910
node_version=v24.23.0
case "$target" in
    linux-amd64) platform=linux-x64; extension=xz ;;
    linux-arm64) platform=linux-arm64; extension=xz ;;
    darwin-amd64) platform=darwin-x64; extension=gz ;;
    darwin-arm64) platform=darwin-arm64; extension=gz ;;
    *) echo "Unsupported TTY peer runtime target: $target" >&2; exit 1 ;;
esac

mkdir -p "$output"
output=$(cd "$output" && pwd)
cd "$(dirname "$0")/.."
packaging=$PWD/packaging
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

distribution=node-$node_version-$platform
asset=$distribution.tar.$extension
expected=$(awk -v name="$asset" '$2 == name {print $1}' packaging/node.sha256)
test -n "$expected"
curl --proto '=https' --fail --silent --show-error --location \
    --retry 3 --retry-all-errors --retry-max-time 240 --connect-timeout 15 --max-time 180 \
    "https://nodejs.org/dist/$node_version/$asset" -o "$work/$asset"
if command -v sha256sum >/dev/null; then
    printf '%s  %s\n' "$expected" "$work/$asset" | sha256sum -c -
else
    printf '%s  %s\n' "$expected" "$work/$asset" | shasum -a 256 -c -
fi
tar -xf "$work/$asset" -C "$work" "$distribution/bin/node" "$distribution/LICENSE"
install -m 755 "$work/$distribution/bin/node" "$output/node"
install -m 644 "$work/$distribution/LICENSE" "$output/NODE-LICENSE"

git init -q "$work/tty"
git -C "$work/tty" fetch --quiet --depth=1 https://github.com/robit-man/tty.git "$revision"
git -C "$work/tty" checkout --quiet --detach FETCH_HEAD
test "$(git -C "$work/tty" rev-parse HEAD)" = "$revision"
# npm treats a symlinked --prefix (such as macOS /var) as a linked package.
(cd -P "$work/tty" && npm ci --ignore-scripts --no-audit --no-fund)
node "$packaging/bundle-peer-runtime.mjs" "$work/tty" "$output"
printf 'TTY source %s\nNode.js %s\n' "$revision" "$node_version" > "$output/SOURCE.txt"

for companion in "$output/tty-peer-host.mjs" "$output/tty-peer-client.mjs"; do
    node --check "$companion"
done
node --jitless -e 'const nkn = require(process.argv[1]); if (!nkn.createNknClient || !nkn.forwardNkn) process.exit(1);' \
    "$output/nkn-stream.cjs"
