#!/usr/bin/env bash
set -euo pipefail

version=${1#v}
output=${2:-release}
python=${PYTHON:-python3}
mkdir -p "$output"
output=$(cd "$output" && pwd)
cd "$(dirname "$0")/.."

case $("$python" -c 'import platform; print(platform.system(), platform.machine())') in
    'Darwin x86_64') arch=amd64 ;;
    'Darwin arm64') arch=arm64 ;;
    *) echo 'Use native macOS Python on Intel or Apple silicon.' >&2; exit 1 ;;
esac

work=$(mktemp -d)
work=$(cd -P "$work" && pwd)
image_mount="$work/mounted"
image_attached=false
cleanup() {
    if [[ "$image_attached" == true ]]; then
        hdiutil detach -quiet "$image_mount" || return
    fi
    rm -rf -- "$work"
}
trap cleanup EXIT
"$python" -m venv "$work/venv"
venv_python="$work/venv/bin/python"
"$venv_python" -m pip install -r packaging/desktop-requirements.txt
bash packaging/fetch-cloudflared.sh "cloudflared-darwin-$arch.tgz" "$work/vendor"
tar -xzf "$work/vendor/cloudflared-darwin-$arch.tgz" -C "$work/vendor"
bash packaging/build-peer-runtime.sh "darwin-$arch" "$work/tty-peer"
peer_files=(--add-binary "$work/tty-peer/node:tty-peer")
for file in "$work/tty-peer/"*; do
    if [[ "$file" != "$work/tty-peer/node" ]]; then
        peer_files+=(--add-data "$file:tty-peer")
    fi
done
"$venv_python" -m PyInstaller --noconfirm --windowed --name QuickTunnelTray \
    --workpath "$work/build" --distpath "$work/dist" --specpath "$work" \
    --hidden-import pystray._darwin --osx-bundle-identifier com.robitman.quicktunneltray \
    --add-binary "$work/vendor/cloudflared:." --add-data "$work/vendor/cloudflared-LICENSE:." \
    --add-data "$PWD/src/signaling-defaults.json:." \
    "${peer_files[@]}" --add-data "$PWD/LICENSE:." "$PWD/src/cloudflared_quick_tunnel_desktop.py"
app="$work/dist/QuickTunnelTray.app"
plist="$app/Contents/Info.plist"
plutil -insert LSUIElement -bool YES "$plist"
plutil -replace CFBundleDisplayName -string 'Quick Tunnel' "$plist" || plutil -insert CFBundleDisplayName -string 'Quick Tunnel' "$plist"
plutil -replace CFBundleShortVersionString -string "$version" "$plist" || plutil -insert CFBundleShortVersionString -string "$version" "$plist"
plutil -replace CFBundleVersion -string "$version" "$plist" || plutil -insert CFBundleVersion -string "$version" "$plist"
codesign --force --deep --sign - "$app"
codesign --verify --deep --strict "$app"
"$app/Contents/MacOS/QuickTunnelTray" --self-test

mkdir -p "$work/package-root/Applications" "$work/scripts"
mv "$app" "$work/package-root/Applications/Cloudflare Quick Tunnel Tray.app"
install -m 755 packaging/macos-scripts/postinstall "$work/scripts/postinstall"
package="$work/quick-tunnel-macos-$arch.pkg"
image="$work/quick-tunnel-macos-$arch.dmg"
pkgbuild --root "$work/package-root" --install-location / --scripts "$work/scripts" \
    --identifier com.robitman.quicktunneltray.installer --version "$version" "$package"
pkgutil --expand "$package" "$work/expanded"
cmp packaging/macos-scripts/postinstall "$work/expanded/Scripts/postinstall"
# Populate a writable HFS+ volume before compressing it for distribution.
package_bytes=$(stat -f %z "$package")
image_mib=$(( (package_bytes + 1048575) / 1048576 + 32 ))
writable_image="$work/installer.dmg"
mkdir "$image_mount"
hdiutil create -size "${image_mib}m" -volname 'Quick Tunnel' -fs HFS+ "$writable_image"
hdiutil attach -nobrowse -mountpoint "$image_mount" "$writable_image"
image_attached=true
cp "$package" "$image_mount/Install Quick Tunnel.pkg"
cmp "$package" "$image_mount/Install Quick Tunnel.pkg"
hdiutil detach "$image_mount"
image_attached=false
hdiutil convert "$writable_image" -format UDZO -o "$image"
hdiutil verify "$image"
mv "$package" "$image" "$output/"
