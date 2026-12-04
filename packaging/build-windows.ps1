param(
    [Parameter(Mandatory)][string]$Version,
    [string]$OutputDirectory = 'release',
    [string]$Python = 'python',
    [string]$Compiler,
    [switch]$SmokeTest
)

$ErrorActionPreference = 'Stop'
$Version = $Version.TrimStart('v')

function Invoke-Checked([string]$Command, [string[]]$Arguments) {
    & $Command @Arguments
    if ($LASTEXITCODE) { throw "$Command exited with code $LASTEXITCODE" }
}

if (!$Compiler) { $Compiler = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" }
if (!(Test-Path -LiteralPath $Compiler -PathType Leaf)) { throw 'Install Inno Setup 6 or pass its ISCC.exe path with -Compiler.' }
$Compiler = (Resolve-Path -LiteralPath $Compiler).Path
$output = (New-Item -ItemType Directory -Path $OutputDirectory -Force).FullName
$work = Join-Path ([IO.Path]::GetTempPath()) ("quick-tunnel-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $work | Out-Null
Push-Location (Join-Path $PSScriptRoot '..')
try {
    $vendor = Join-Path $work 'vendor'
    $wsl = Join-Path $work 'wsl'
    $fetch = 'bash packaging/fetch-cloudflared.sh "$1" "$(cygpath -u "$2")"'
    Invoke-Checked bash @('-c', $fetch, '--', 'cloudflared-windows-amd64.exe', $vendor)
    Invoke-Checked bash @('-c', $fetch, '--', 'cloudflared-linux-amd64', $wsl)
    Rename-Item -LiteralPath "$vendor\cloudflared-windows-amd64.exe" -NewName 'cloudflared.exe'
    Rename-Item -LiteralPath "$wsl\cloudflared-linux-amd64" -NewName 'cloudflared'
    $modules = 'gateway', 'terminal', 'noise', 'relay', 'files', 'display', 'screen', 'guac', 'desktop_session', 'wayland', 'audio', 'askpass', 'serial'
    foreach ($module in $modules) {
        Copy-Item -LiteralPath "src/cloudflared_quick_tunnel_$module.py" -Destination $wsl
    }

    Invoke-Checked $Python @('-m', 'venv', "$work\venv")
    $venvPython = "$work\venv\Scripts\python.exe"
    Invoke-Checked $venvPython @('-m', 'pip', 'install', '-r', 'packaging/desktop-requirements.txt')
    Invoke-Checked $venvPython @(
        '-m', 'PyInstaller', '--noconfirm', '--windowed', '--name', 'QuickTunnelTray',
        '--workpath', "$work\build", '--distpath', "$work\dist", '--specpath', $work,
        '--hidden-import', 'pystray._win32', '--add-binary', "$vendor\cloudflared.exe;.",
        '--add-data', "$vendor\cloudflared-LICENSE;.", '--add-data', "${PWD}\LICENSE;.",
        '--add-data', "$wsl;wsl", "${PWD}\src\cloudflared_quick_tunnel_desktop.py"
    )
    Invoke-Checked $Compiler @("/DTrayVersion=$Version", "/DBuildOutput=$work\dist", "/DReleaseOutput=$work", 'packaging/windows.iss')

    $installer = "$work\quick-tunnel-windows-amd64.exe"
    if ($SmokeTest) {
        $log = "$work\setup.log"
        $setup = Start-Process -FilePath $installer `
            -ArgumentList @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-', "/LOG=`"$log`"") -PassThru
        if (!$setup.WaitForExit(120000)) { throw 'Quick Tunnel installer did not finish' }
        if ($setup.ExitCode) { throw "Quick Tunnel installer exited with code $($setup.ExitCode)" }
        $app = Join-Path $env:LOCALAPPDATA 'Programs\Cloudflare Quick Tunnel Tray\QuickTunnelTray.exe'
        $startup = Get-ItemPropertyValue 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' CloudflareQuickTunnelTray
        if ($startup -ne ('"{0}" --login' -f $app)) { throw 'Tray startup registration is missing or invalid' }
        if (!(Select-String -LiteralPath $log -SimpleMatch 'Parameters: --login')) { throw 'Installer did not launch the tray' }
        $smoke = Start-Process -FilePath $app -ArgumentList '--self-test' -Wait -PassThru
        if ($smoke.ExitCode) { throw "Quick Tunnel self-test exited with code $($smoke.ExitCode)" }
    }
    Move-Item -LiteralPath $installer -Destination $output -Force
} finally {
    Pop-Location
    Remove-Item -LiteralPath $work -Recurse -Force
}
