#ifndef BuildOutput
  #define BuildOutput "..\dist"
#endif
#ifndef ReleaseOutput
  #define ReleaseOutput "..\release"
#endif

[Setup]
AppId=CloudflaredQuickTunnelTray
AppName=Quick Tunnel
AppVersion={#TrayVersion}
AppPublisher=robit-man
AppPublisherURL=https://github.com/robit-man/quick-tunnel
DefaultDirName={localappdata}\Programs\Cloudflare Quick Tunnel Tray
DefaultGroupName=Quick Tunnel
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
PrivilegesRequired=lowest
OutputDir={#ReleaseOutput}
OutputBaseFilename=quick-tunnel-windows-amd64
SolidCompression=yes
UninstallDisplayIcon={app}\QuickTunnelTray.exe
RestartApplications=no

[Files]
Source: "{#BuildOutput}\QuickTunnelTray\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Quick Tunnel"; Filename: "{app}\QuickTunnelTray.exe"

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "CloudflareQuickTunnelTray"; ValueData: """{app}\QuickTunnelTray.exe"" --login"; Check: FirstInstall
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "CloudflareQuickTunnelTray"; Flags: uninsdeletevalue

[Run]
Filename: "{app}\QuickTunnelTray.exe"; Parameters: "--after-update"; Flags: nowait runasoriginaluser; Check: IsUpgrade
Filename: "{app}\QuickTunnelTray.exe"; Parameters: "--login"; Flags: nowait runasoriginaluser; Check: FirstInstall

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
