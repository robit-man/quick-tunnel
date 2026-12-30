#!/usr/bin/env bash
set -euo pipefail

version=${1#v}
output=${2:-release}
case $(uname -s) in
    Linux)
        python=(wine "${3:-C:\Python312\python.exe}")
        compiler=(wine "${4:-C:\Inno\ISCC.exe}")
        winpath() { winepath -w "$1"; }
        ;;
    MINGW*|MSYS*)
        python=("${3:-python}")
        if [[ ${python[0]} == *[\\/]* ]]; then python=("$(cygpath -u "${python[0]}")"); fi
        compiler=("$(cygpath -u "${4:?Pass the path to ISCC.exe}")")
        output=$(cygpath -u "$output")
        winpath() { cygpath -w "$1"; }
        ;;
    *) echo 'Use Git Bash on Windows or Wine on Linux to build the Windows installer.' >&2; exit 1 ;;
esac

mkdir -p "$output"
output=$(cd "$output" && pwd)
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
bash packaging/fetch-cloudflared.sh cloudflared-windows-amd64.exe "$work/vendor"
bash packaging/fetch-cloudflared.sh cloudflared-linux-amd64 "$work/wsl"
bash packaging/build-peer-runtime.sh linux-amd64 "$work/wsl/tty-peer"
mv "$work/vendor/cloudflared-windows-amd64.exe" "$work/vendor/cloudflared.exe"
mv "$work/wsl/cloudflared-linux-amd64" "$work/wsl/cloudflared"
cp src/cloudflared_quick_tunnel_{gateway,terminal,noise,relay,brokers,text_brokers,schnorr,http_broker,pkarr,files,display,screen,guac,desktop_session,wayland,audio,askpass,serial,agents}.py "$work/wsl/"
cp src/signaling-defaults.json "$work/wsl/"

MSYS2_ARG_CONV_EXCL='*' "${python[@]}" -m venv "$(winpath "$work/venv")"
if [[ ${python[0]} == wine ]]; then
    venv_python=(wine "$(winpath "$work/venv/Scripts/python.exe")")
else
    venv_python=("$work/venv/Scripts/python.exe")
fi
MSYS2_ARG_CONV_EXCL='*' "${venv_python[@]}" -m pip install -r packaging/desktop-requirements.txt
MSYS2_ARG_CONV_EXCL='*' "${venv_python[@]}" -m PyInstaller --noconfirm --windowed --name QuickTunnelTray \
    --workpath "$(winpath "$work/build")" --distpath "$(winpath "$work/dist")" --specpath "$(winpath "$work")" \
    --hidden-import pystray._win32 --add-binary "$(winpath "$work/vendor/cloudflared.exe");." \
    --add-data "$(winpath "$work/vendor/cloudflared-LICENSE");." --add-data "$(winpath "$PWD/LICENSE");." \
    --add-data "$(winpath "$work/wsl");wsl" "$(winpath "$PWD/src/cloudflared_quick_tunnel_desktop.py")"
MSYS2_ARG_CONV_EXCL='*' "${compiler[@]}" "/DTrayVersion=$version" "/DBuildOutput=$(winpath "$work/dist")" \
    "/DReleaseOutput=$(winpath "$work")" "$(winpath "$PWD/packaging/windows.iss")"
mv "$work/quick-tunnel-windows-amd64.exe" "$output/"
