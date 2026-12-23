; Inno Setup: makes AgentBabysitter-Setup.exe. Run through build.ps1.
#define AppName "Agent Babysitter"
#define Source "..\dist\AgentBabysitter"
#define AppVersion GetStringFileInfo(Source + "\AgentBabysitter.exe", "ProductVersion")

[Setup]
AppId={{7F0C9B52-6C0B-4B0E-9D5B-3E1C6E0A9A41}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=Roya Vosoughi
AppPublisherURL=https://github.com/RoyaVosoughi/agent-babysitter
VersionInfoVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\AgentBabysitter
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableReadyPage=yes
; Only for this user, so Windows doesn't ask for an administrator password.
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
ShowLanguageDialog=yes
WizardStyle=modern
SetupIconFile=..\icon.ico
UninstallDisplayIcon={app}\AgentBabysitter.exe
UninstallDisplayName={#AppName}
; The app closes itself, see StopApp.
CloseApplications=no
Compression=lzma2/max
SolidCompression=yes
OutputDir=..\dist
OutputBaseFilename=AgentBabysitter-Setup

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"; InfoBeforeFile: "about-en.txt"
Name: "fa"; MessagesFile: "compiler:Default.isl,Farsi.isl"; InfoBeforeFile: "about-fa.txt"

[CustomMessages]
en.Connecting=Connecting to Claude Code...
fa.Connecting=در حال اتصال به Claude Code...
en.ConnectPhone=Show the last steps (phone alerts are optional)
fa.ConnectPhone=نمایش مراحل آخر (هشدارهای گوشی اختیاری است)

[InstallDelete]
; Files of an older version
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "{#Source}\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\AgentBabysitter.exe"; Parameters: "app"

[Run]
Filename: "{app}\babysitter-cli.exe"; Parameters: "finish-install"; StatusMsg: "{cm:Connecting}"; Flags: runhidden
Filename: "{app}\AgentBabysitter.exe"; Parameters: "setup --language {language}"; Description: "{cm:ConnectPhone}"; Flags: postinstall nowait skipifsilent

[UninstallRun]
Filename: "{app}\babysitter-cli.exe"; Parameters: "uninstall-hooks"; Flags: runhidden; RunOnceId: "hooks"

[Code]
procedure StopApp;
var
  Code: Integer;
begin
  if FileExists(ExpandConstant('{app}\babysitter-cli.exe')) then
  begin
    Exec(ExpandConstant('{app}\babysitter-cli.exe'), 'stop', '', SW_HIDE, ewWaitUntilTerminated, Code);
    { Also closes the app's open windows. }
    Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM AgentBabysitter.exe', '', SW_HIDE, ewWaitUntilTerminated, Code);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopApp;
  Result := '';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    StopApp;
end;
