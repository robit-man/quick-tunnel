param(
    [Parameter(Mandatory)][string]$Version,
    [string]$OutputDirectory = 'release',
    [string]$Python = 'python',
    [string]$Compiler,
    [switch]$SmokeTest
)

$ErrorActionPreference = 'Stop'
$Version = $Version.TrimStart('v')

if (!$Compiler) { $Compiler = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" }
if (!(Test-Path -LiteralPath $Compiler -PathType Leaf)) { throw 'Install Inno Setup 6 or pass its ISCC.exe path with -Compiler.' }
$Compiler = (Resolve-Path -LiteralPath $Compiler).Path
$output = (New-Item -ItemType Directory -Path $OutputDirectory -Force).FullName
Push-Location (Join-Path $PSScriptRoot '..')
try {
    & bash packaging/build-windows.sh $Version $output $Python $Compiler
    if ($LASTEXITCODE) { throw "Windows packaging exited with code $LASTEXITCODE" }
} finally {
    Pop-Location
}

if ($SmokeTest) {
    $installer = Join-Path $output 'quick-tunnel-windows-amd64.exe'
    $log = New-TemporaryFile
    try {
        $setup = Start-Process -FilePath $installer `
            -ArgumentList @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-', "/LOG=`"$($log.FullName)`"") -PassThru
        if (!$setup.WaitForExit(120000)) { throw 'Quick Tunnel installer did not finish' }
        if ($setup.ExitCode) { throw "Quick Tunnel installer exited with code $($setup.ExitCode)" }
        $app = Join-Path $env:LOCALAPPDATA 'Programs\Cloudflare Quick Tunnel Tray\QuickTunnelTray.exe'
        $startup = Get-ItemPropertyValue 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' CloudflareQuickTunnelTray
        if ($startup -ne ('"{0}" --login' -f $app)) { throw 'Tray startup registration is missing or invalid' }
        if (!(Select-String -LiteralPath $log.FullName -SimpleMatch 'Parameters: --login')) { throw 'Installer did not launch the tray' }
        $smoke = Start-Process -FilePath $app -ArgumentList '--self-test' -Wait -PassThru
        if ($smoke.ExitCode) { throw "Quick Tunnel self-test exited with code $($smoke.ExitCode)" }
    } finally {
        Remove-Item -LiteralPath $log.FullName
    }
}
