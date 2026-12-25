; CampusReconnect standard per-user Windows installer.
#ifndef MyAppVersion
  #define MyAppVersion "0.13.10"
#endif

#define MyAppName "校园网自动重连助手"
#define MyAppPublisher "lcq666666"
#define MyAppExeName "CampusReconnect.exe"

[Setup]
AppId={{B0F4A1F2-6F8E-4A95-8C1C-9C0B0D6F4F2A}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\CampusReconnect
MinVersion=10.0
DefaultGroupName={#MyAppName}
OutputDir=..\dist
OutputBaseFilename=CampusReconnectSetup
Compression=lzma2
SolidCompression=yes
PrivilegesRequired=lowest
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\{#MyAppExeName}
DisableProgramGroupPage=yes
RestartApplications=no

[CustomMessages]
UpgradeCloseFailed=无法关闭旧版校园网助手。请退出该安装目录下的校园网助手和后台守护，再重新运行安装包。
; User data and logs live below %LOCALAPPDATA%\CampusReconnect and are preserved.

[Files]
Source: "Stop-CampusReconnect.ps1"; Flags: dontcopy
Source: "Stop-CampusReconnect.ps1"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\build\onedir-dist\CampusReconnect\*"; DestDir: "{app}"; \
    Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "快捷方式："; Flags: unchecked

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; \
    ValueType: string; ValueName: "CampusReconnectTray"; \
    ValueData: """{app}\{#MyAppExeName}"" --background"; Flags: uninsdeletevalue

[Run]
Filename: "{app}\{#MyAppExeName}"; Parameters: "--background --installed-launch"; \
    Description: "启动校园网自动重连助手"; Flags: nowait postinstall

[Code]
var
  RestoreOnFailure, FilesInstalled: Boolean;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Target, Marker, Parameters: String;
  ExitCode: Integer;
begin
  Result := '';
  Target := ExpandConstant('{app}\{#MyAppExeName}');
  if not FileExists(Target) then
    exit;

  ExtractTemporaryFile('Stop-CampusReconnect.ps1');
  Marker := ExpandConstant('{tmp}\campus-restore-monitoring.marker');
  Parameters := '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File ' +
    AddQuotes(ExpandConstant('{tmp}\Stop-CampusReconnect.ps1')) +
    ' -Target ' + AddQuotes(Target) + ' -RunningMarker ' + AddQuotes(Marker);
  ExitCode := -1;
  if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
    Parameters, '', SW_HIDE, ewWaitUntilTerminated, ExitCode) or (ExitCode <> 0) then
  begin
    Log('Unable to stop the CampusReconnect processes. Exit code: ' + IntToStr(ExitCode));
    Result := CustomMessage('UpgradeCloseFailed');
  end;
  RestoreOnFailure := FileExists(Marker);
end;

procedure RestartPreviousGuard;
var
  ExitCode: Integer;
begin
  if FileExists(ExpandConstant('{tmp}\campus-restore-monitoring.marker.guard')) then
    Exec(ExpandConstant('{app}\{#MyAppExeName}'), '--guard', '', SW_HIDE, ewNoWait, ExitCode);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
    FilesInstalled := True;
end;

procedure DeinitializeSetup;
var
  ExitCode: Integer;
  Target: String;
begin
  if not RestoreOnFailure or FilesInstalled then
    exit;
  Target := ExpandConstant('{app}\{#MyAppExeName}');
  if FileExists(Target) then
  begin
    Exec(Target, '--background --installed-launch', '', SW_HIDE, ewNoWait, ExitCode);
    RestartPreviousGuard;
  end;
end;

function InitializeUninstall(): Boolean;
var
  Target, SafeTarget, StopScript, Marker, Parameters, FallbackCmd: String;
  ExitCode: Integer;
begin
  Result := True;
  ExitCode := -1;
  if not Exec(ExpandConstant('{sys}\schtasks.exe'),
    '/Delete /TN CampusReconnect.Guard /F', '', SW_HIDE,
    ewWaitUntilTerminated, ExitCode) or (ExitCode <> 0) then
  begin
    Log('CampusReconnect.Guard task removal exit code: ' + IntToStr(ExitCode));
  end;

  Target := ExpandConstant('{app}\{#MyAppExeName}');
  StopScript := ExpandConstant('{app}\Stop-CampusReconnect.ps1');
  if FileExists(StopScript) then
  begin
    Marker := ExpandConstant('{tmp}\campus-uninstall-running.marker');
    Parameters := '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File ' +
      AddQuotes(StopScript) + ' -Target ' + AddQuotes(Target) +
      ' -RunningMarker ' + AddQuotes(Marker);
    ExitCode := -1;
    if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
      Parameters, '', SW_HIDE, ewWaitUntilTerminated, ExitCode) or (ExitCode <> 0) then
    begin
      Log('Unable to stop CampusReconnect processes during uninstall. Exit code: ' + IntToStr(ExitCode));
    end;
    DeleteFile(Marker);
    DeleteFile(Marker + '.guard');
  end
  else if FileExists(Target) then
  begin
    SafeTarget := Target;
    StringChangeEx(SafeTarget, '''', '''''', True);
    FallbackCmd := '& { param($p) $t = [IO.Path]::GetFullPath($p); ' +
      '$s = [Diagnostics.Process]::GetCurrentProcess().SessionId; ' +
      'Get-CimInstance Win32_Process -OperationTimeoutSec 5 | ' +
      'Where-Object { $_.Name -ieq ''CampusReconnect.exe'' -and $_.SessionId -eq $s -and ' +
      '$_.ExecutablePath -and [IO.Path]::GetFullPath($_.ExecutablePath).Equals(' +
      '$t, [StringComparison]::OrdinalIgnoreCase) } | Sort-Object { ' +
      '$_.CommandLine -match ''(?:^|\s)--guard(?:\s|$)'' } -Descending | ' +
      'ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } } ''' +
      SafeTarget + '''';
    Parameters := '-NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "' +
      FallbackCmd + '"';
    ExitCode := -1;
    if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
      Parameters, '', SW_HIDE, ewWaitUntilTerminated, ExitCode) or (ExitCode <> 0) then
    begin
      Log('Fallback stop during uninstall exit code: ' + IntToStr(ExitCode));
    end;
  end;
end;
