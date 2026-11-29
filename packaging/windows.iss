[Setup]
AppId=CloudflaredQuickTunnelTray
AppName=Cloudflare Quick Tunnel Tray
AppVersion={#TrayVersion}
AppPublisher=robit-man
AppPublisherURL=https://github.com/robit-man/cloudflared-quick-tunnel-tray
DefaultDirName={localappdata}\Programs\Cloudflare Quick Tunnel Tray
DefaultGroupName=Cloudflare Quick Tunnel Tray
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
PrivilegesRequired=lowest
OutputDir=..\release
OutputBaseFilename=quick-tunnel-tray-windows-amd64
SolidCompression=yes
UninstallDisplayIcon={app}\QuickTunnelTray.exe
RestartApplications=no

[Files]
Source: "..\dist\QuickTunnelTray\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Cloudflare Quick Tunnel Tray"; Filename: "{app}\QuickTunnelTray.exe"

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "CloudflareQuickTunnelTray"; ValueData: """{app}\QuickTunnelTray.exe"" --login"; Check: FirstInstall
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "CloudflareQuickTunnelTray"; Flags: uninsdeletevalue

[Run]
Filename: "{app}\QuickTunnelTray.exe"; Parameters: "--after-update"; Flags: nowait runasoriginaluser; Check: IsUpgrade
Filename: "{app}\QuickTunnelTray.exe"; Description: "Open Cloudflare Quick Tunnel Tray"; Flags: nowait postinstall skipifsilent; Check: FirstInstall

[Code]
var
  ExistingInstall: Boolean;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  ExistingInstall := FileExists(ExpandConstant('{app}\QuickTunnelTray.exe'));
  Result := '';
end;

function FirstInstall: Boolean;
begin
  Result := not ExistingInstall;
end;

function IsUpgrade: Boolean;
begin
  Result := ExistingInstall;
end;
