#!/usr/bin/env bash
set -euo pipefail

version=$1
arch=$2
cloudflared=$3
output=$4
wssh_ui=${5:-}
peer_runtime=${6:-}
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/DEBIAN" "$output"

# Use the source installer's file list and point the timer at Debian releases.
while read -r mode source destination; do
    case "$source" in
        systemd/cloudflared-quick-tunnel-update.service|revision) continue ;;
    esac
    case "$destination" in
        /usr/local/*) destination=/usr/${destination#/usr/local/} ;;
        /etc/systemd/*) destination=/usr/lib/systemd/${destination#/etc/systemd/} ;;
    esac
    mkdir -p "$stage$(dirname "$destination")"
    case "$source" in
        systemd/*) sed -e 's@/usr/local/@/usr/@g' -e 's@ --auto$@ --auto-package@' "$source" > "$stage$destination" ;;
        *) cp "$source" "$stage$destination" ;;
    esac
    chmod "$mode" "$stage$destination"
done < <(awk '/^cat > "\$manifest" <<.FILES./ { files=1; next } /^FILES$/ { files=0 } files' install.sh)
install -Dm644 packaging/debian-migrate-source.py "$stage/usr/libexec/quick-tunnel-migrate-source"
mkdir -p "$stage/usr/share/quick-tunnel"
awk '/^cat > "\$manifest" <<.FILES./ { files=1; next } /^FILES$/ { files=0 } files && $3 ~ /^\/(usr\/local|etc\/systemd)\// { print $3 }' \
    install.sh > "$stage/usr/share/quick-tunnel/source-files"
printf '%s\n' /usr/local/libexec/tty-peer >> "$stage/usr/share/quick-tunnel/source-files"

install -Dm644 xdg/cloudflared-quick-tunnel-indicator.desktop \
    "$stage/etc/xdg/autostart/cloudflared-quick-tunnel-indicator.desktop"
install -Dm755 "$cloudflared" "$stage/usr/libexec/cloudflared-quick-tunnel-cloudflared"
install -Dm644 "$(dirname "$cloudflared")/cloudflared-LICENSE" "$stage/usr/share/doc/quick-tunnel/cloudflared-LICENSE"
install -Dm644 LICENSE "$stage/usr/share/doc/quick-tunnel/copyright"
install -Dm644 README.md "$stage/usr/share/doc/quick-tunnel/README.md"
if [[ -n "$wssh_ui" ]]; then
    install -Dm755 "$wssh_ui/wssh-ui" "$stage/usr/libexec/wssh-ui"
    install -Dm644 -t "$stage/usr/share/doc/quick-tunnel/wssh" "$wssh_ui"/licenses/*
fi
if [[ -n "$peer_runtime" ]]; then
    mkdir -p "$stage/usr/libexec/tty-peer"
    cp -a "$peer_runtime/." "$stage/usr/libexec/tty-peer/"
fi
cat > "$stage/DEBIAN/control" <<CONTROL
Package: quick-tunnel
Conflicts: cloudflared-quick-tunnel-tray
Replaces: cloudflared-quick-tunnel-tray
Provides: cloudflared-quick-tunnel-tray (= $version)
Version: $version
Section: net
Priority: optional
Architecture: $arch
Maintainer: robit-man <robit-man@users.noreply.github.com>
Depends: init-system-helpers, systemd, util-linux, python3 (>= 3.10), python3-gi, python3-cryptography, python3-websockets, python3-qrcode, python3-pil, gir1.2-gtk-3.0, gir1.2-ayatanaappindicator3-0.1, gir1.2-notify-0.7, openssh-client, python3-xlib, xdotool, xclip, gir1.2-gstreamer-1.0, gstreamer1.0-plugins-base, gstreamer1.0-pipewire, libxkbcommon0, sudo, libsecp256k1-1 | libsecp256k1-2 | libsecp256k1-5 | libsecp256k1-6
Recommends: wl-clipboard, pulseaudio-utils
Suggests: openssh-server
Description: Quick Tunnel tray and encrypted terminal gateway
 Creates per-user SSH and TCP Quick Tunnels and provides a browser terminal
 protected by a Noise-encrypted channel to the local host.
CONTROL
for script in postinst prerm postrm; do
    install -m 0755 "packaging/debian-$script" "$stage/DEBIAN/$script"
done

dpkg-deb --root-owner-group --build "$stage" "$output/quick-tunnel-$arch.deb"

# Both older updater generations validate the legacy Debian package identifier.
# Give them the upgraded updater first, then it can select the renamed package.
sed -i '/^\(Conflicts\|Replaces\|Provides\):/d; s/^Package: quick-tunnel$/Package: cloudflared-quick-tunnel-tray/' "$stage/DEBIAN/control"
mv "$stage/usr/share/doc/quick-tunnel" "$stage/usr/share/doc/cloudflared-quick-tunnel-tray"
dpkg-deb --root-owner-group --build "$stage" "$output/quick-tunnel-linux-$arch.deb"
ln -f "$output/quick-tunnel-linux-$arch.deb" "$output/quick-tunnel-tray-linux-$arch.deb"
