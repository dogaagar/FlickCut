; Inno Setup script for Flickcut (Windows).  Built by packaging/build.py, which passes:
;   /DAppVersion=x.y.z  /DSourceDir=<dist\Flickcut>  /DOutDir=<dist>
; Per-user install (no administrator prompt): %LOCALAPPDATA%\Programs\Flickcut
; User data lives in %LOCALAPPDATA%\Flickcut. Uninstall keeps clips and settings, offers to delete the downloads
; (models, GPU libraries) and always removes the "start with my computer" value.

#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif

[Setup]
AppId={{7C4B1E2A-5D3F-4A8E-9B61-AF2026D3E5C1}
AppName=Flickcut
AppVersion={#AppVersion}
AppVerName=Flickcut {#AppVersion}
AppPublisher=Flickcut
DefaultDirName={autopf}\Flickcut
DefaultGroupName=Flickcut
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir={#OutDir}
OutputBaseFilename=Flickcut-{#AppVersion}-windows-x64-setup
SetupIconFile=..\..\static\icon.ico
UninstallDisplayIcon={app}\Flickcut.exe
Compression=lzma2/max
SolidCompression=yes
LZMAUseSeparateProcess=yes
LZMADictionarySize=262144
LZMANumBlockThreads=4
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
CloseApplications=force
RestartApplications=no
LicenseFile=..\..\static\legal\third-party-notices.txt

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"
Name: "autostart"; Description: "Start Flickcut when I sign in (keeps clipping the channels you follow)"; GroupDescription: "Startup:"

[Registry]
; same value the app's Settings > App > "Start with my computer" switch reads and writes (autostart.py); skip on upgrades so an in-app disabled setting stays off
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "Flickcut"; ValueData: """{app}\Flickcut.exe"" --no-window"; Tasks: autostart; Check: not IsUpgrade; Flags: uninsdeletevalue
; notification app name + icon (app.py _register_toast_app writes it at startup); removed on uninstall
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\Flickcut"; Flags: uninsdeletekey dontcreatekey

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Flickcut"; Filename: "{app}\Flickcut.exe"
Name: "{autodesktop}\Flickcut"; Filename: "{app}\Flickcut.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Flickcut.exe"; Description: "Open Flickcut"; Flags: nowait postinstall skipifsilent
; in-app updates run the installer silently with /RELAUNCH: reopen Flickcut when done
Filename: "{app}\Flickcut.exe"; Flags: nowait; Check: WantsRelaunch

[UninstallRun]
Filename: "{cmd}"; Parameters: "/C taskkill /F /T /IM Flickcut.exe"; Flags: runhidden; RunOnceId: "StopFlickcut"

[Code]
const
  UninstallRegKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{7C4B1E2A-5D3F-4A8E-9B61-AF2026D3E5C1}_is1';

var
  UpgradeDetected: Boolean;
  ProcessesStopped: Boolean;

{ Decided once, before Setup writes anything: Inno creates the uninstall key during the install itself, so checking
  the registry later (when [Registry] Check: functions run) would wrongly report every fresh install as an upgrade. }
function IsUpgrade(): Boolean;
begin
  Result := UpgradeDetected;
end;

function InitializeSetup(): Boolean;
begin
  UpgradeDetected := RegKeyExists(HKEY_CURRENT_USER, UninstallRegKey);
  Result := True;
end;

procedure StopRunningProcesses();
var
  AppDir, EscapedAppDir, PsCmd: String;
  ResultCode: Integer;
begin
  { Stop the main app (works across install paths). No /T: during an in-app update this Setup was started BY
    Flickcut.exe, so a tree kill would also kill Setup itself and the update would silently stop half-way.
    Bundled child tools are stopped by path below. }
  Exec(ExpandConstant('{cmd}'), '/C taskkill /F /IM Flickcut.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);

  { Also stop any detached bundled child tools (ffmpeg/ffprobe/deno) running out of AppDir. }
  AppDir := ExpandConstant('{app}');
  if (AppDir <> '') and DirExists(AppDir) then
  begin
    if AppDir[Length(AppDir)] <> '\' then
      AppDir := AppDir + '\';
    EscapedAppDir := AppDir;
    StringChangeEx(EscapedAppDir, '''', '''''', True);
    PsCmd := '-NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "' +
      '$app = ''' + EscapedAppDir + '''; ' +
      'Get-CimInstance Win32_Process | ' +
      'Where-Object { $_.Name -in @(''Flickcut.exe'',''ffmpeg.exe'',''ffprobe.exe'',''deno.exe'') -and $_.ExecutablePath -and $_.ExecutablePath.StartsWith($app, [System.StringComparison]::OrdinalIgnoreCase) } | ' +
      'ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"';
    Exec('powershell.exe', PsCmd, '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    Sleep(250);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if FileExists(ExpandConstant('{app}\Flickcut.exe')) then
    UpgradeDetected := True;
  StopRunningProcesses();
  ProcessesStopped := True;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
  begin
    if not ProcessesStopped then
      StopRunningProcesses();
  end;
end;

function HasDownloadedData(): Boolean;
var
  Base: String;
begin
  Base := ExpandConstant('{localappdata}\Flickcut');
  Result := DirExists(Base + '\models') or
            DirExists(Base + '\gpu') or
            DirExists(Base + '\fonts') or
            DirExists(Base + '\updates') or
            DirExists(Base + '\work') or
            DirExists(Base + '\webview');
end;

procedure DeleteDownloads();
var
  Base: String;
begin
  Base := ExpandConstant('{localappdata}\Flickcut');
  DelTree(Base + '\models', True, True, True);
  DelTree(Base + '\gpu', True, True, True);
  DelTree(Base + '\fonts', True, True, True);
  DelTree(Base + '\updates', True, True, True);
  DelTree(Base + '\work', True, True, True);
  DelTree(Base + '\webview', True, True, True);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    StopRunningProcesses();
  if CurUninstallStep = usPostUninstall then
  begin
    { the "start with my computer" value may have been set from inside the app, not by this installer }
    RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', 'Flickcut');
    if (not UninstallSilent) and HasDownloadedData() then
      if MsgBox('Also delete the files Flickcut downloaded (speech models, graphics-card speed-up, updates, and cached data)?' + #13#10#13#10 +
                'Your clips and settings are kept.', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DeleteDownloads();
  end;
end;

function WantsRelaunch: Boolean;
var
  i: Integer;
begin
  Result := False;
  for i := 1 to ParamCount do
    if CompareText(ParamStr(i), '/RELAUNCH') = 0 then
      Result := True;
end;
