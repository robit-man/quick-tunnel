#!/usr/bin/env bash
set -euo pipefail

version=${1#v}
arch=$2
output=${3:-release}
mkdir -p "$output"
output=$(realpath "$output")
cd "$(dirname "$0")/.."

case "$arch" in
    amd64) machine=x86_64; elf='Advanced Micro Devices X86-64' ;;
    arm64) machine=aarch64; elf=AArch64 ;;
    *) echo "Unsupported Debian architecture: $arch" >&2; exit 1 ;;
esac
case "$(uname -m)" in
    x86_64) bun_arch=x64 ;;
    aarch64) bun_arch=aarch64 ;;
    *) echo 'Use an x86-64 or AArch64 Linux builder.' >&2; exit 1 ;;
esac

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
if ! command -v bun >/dev/null || [[ $(bun --version) != 1.4.5 ]]; then
    npm install --ignore-scripts --no-audit --no-fund --prefix "$work/bun" "@oven/bun-linux-$bun_arch@1.4.5"
    export PATH="$work/bun/node_modules/@oven/bun-linux-$bun_arch/bin:$PATH"
fi
bash packaging/fetch-cloudflared.sh "cloudflared-linux-$arch" "$work"
bash packaging/build-peer-runtime.sh "linux-$arch" "$work/tty-peer"
bash packaging/build-wssh.sh "$work/wssh" "$arch"
if [[ $(uname -m) == "$machine" ]]; then
    python3 tests/wssh-workspace-live.py "$work/wssh/wssh-ui"
    python3 tests/qtty-workspace-live.py "$work/wssh/wssh-ui"
fi
bash packaging/build-deb.sh "$version" "$arch" "$work/cloudflared-linux-$arch" "$output" "$work/wssh" "$work/tty-peer"

package="$output/quick-tunnel-$arch.deb"
test "$(dpkg-deb -f "$package" Package)" = quick-tunnel
test "$(dpkg-deb -f "$package" Version)" = "$version"
test "$(dpkg-deb -f "$package" Architecture)" = "$arch"
test "$(dpkg-deb -f "$output/quick-tunnel-linux-$arch.deb" Package)" = cloudflared-quick-tunnel-tray
dpkg-deb --extract "$package" "$work/package"
cd "$work/package"
for binary in usr/libexec/{wssh-ui,cloudflared-quick-tunnel-cloudflared,tty-peer/node}; do
    test -x "$binary"
    LC_ALL=C readelf -h "$binary" | grep -F "$elf"
done
if [[ $(uname -m) == "$machine" ]]; then
    usr/libexec/cloudflared-quick-tunnel-cloudflared --version
    usr/libexec/tty-peer/node --jitless --version
fi
test -s usr/libexec/tty-peer/tty-peer-host.mjs
test -s usr/libexec/tty-peer/tty-peer-client.mjs
cmp usr/libexec/signaling-defaults.json "$OLDPWD/src/signaling-defaults.json"
test -x usr/bin/cloudflared-quick-tunnel-indicator
test -f etc/xdg/autostart/cloudflared-quick-tunnel-indicator.desktop
for module in noise serial relay brokers text_brokers schnorr http_broker pkarr files display guac audio wayland relay_settings qr; do
    test -f "usr/libexec/cloudflared_quick_tunnel_$module.py"
done
test -x usr/libexec/cloudflared_quick_tunnel_askpass.py
test -x usr/libexec/cloudflared-quick-tunnel-update
test -f usr/lib/systemd/system/cloudflared-quick-tunnel-auto-update.timer
grep -- '--auto-package' usr/lib/systemd/system/cloudflared-quick-tunnel-auto-update.service
test -x usr/libexec/quick-tunnel-vault-key
test -f usr/libexec/cloudflared_quick_tunnel_agents.py
test -f usr/libexec/cloudflared_quick_tunnel_agent_terminal.py
test -f usr/libexec/cloudflared_quick_tunnel_agent_transcript.py
test -f usr/libexec/cloudflared_quick_tunnel_gnome_terminal.py
test -f usr/libexec/cloudflared_quick_tunnel_agent_state.py
test -f usr/libexec/cloudflared_quick_tunnel_agent_mcp.py
test -x usr/bin/qtty
if [[ $(id -u) != 0 ]]; then
    XDG_STATE_HOME="$work/inventory-state" QTTY_DIR="$work/inventory-holder" TMUX_TMPDIR="$work" usr/bin/qtty agents list --json |
        python3 -c 'import json, sys; assert "result" in json.load(sys.stdin)'
    printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}' |
        XDG_STATE_HOME="$work/inventory-state" usr/bin/qtty mcp serve --stdio |
        python3 -c 'import json, sys; assert json.load(sys.stdin)["result"]["serverInfo"]["name"] == "tty"'
fi
test -x usr/bin/wssh
python3 -m py_compile usr/bin/wssh
usr/bin/tty-desktop --help | grep -- enable-rdp
usr/bin/cloudflared-quick-tunnelctl start --help | grep -- --relay
