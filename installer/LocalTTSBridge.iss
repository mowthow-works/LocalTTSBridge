; LocalTTSBridge Inno Setup 6 Script
; Produces: dist\installer\LocalTTSBridge-Setup.exe

#define MyAppName "LocalTTSBridge"
#define MyAppVersion "0.4.0"
#define MyAppPublisher "mowthow-works"
#define MyAppURL "https://github.com/mowthow-works/LocalTTSBridge"
#define MyAppExeName "LocalTTSBridge.exe"

[Setup]
AppId={{8D6F3D19-5E2B-4B94-9C7C-3F9B7E42B10A}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist\installer
OutputBaseFilename=LocalTTSBridge-Setup
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes

[Languages]
Name: "japanese"; MessagesFile: "compiler:Languages\Japanese.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "startup"; Description: "Windows 起動時に {#MyAppName} を自動起動する"; GroupDescription: "追加オプション:"
Name: "firewall"; Description: "Windows ファイアウォールでポート 8080 を許可する（LAN 公開・M5Stack ガジェット等から使う場合・管理者権限が必要）"; GroupDescription: "追加オプション:"; Flags: unchecked

[Files]
Source: "..\dist\LocalTTSBridge\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autoprograms}\{#MyAppName} をアンインストール"; Filename: "{uninstallexe}"

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "{#MyAppName}"; ValueData: """{app}\{#MyAppExeName}"""; Flags: uninsdeletevalue; Tasks: startup

[Run]
Filename: "netsh"; Parameters: "advfirewall firewall add rule name=""LocalTTSBridge TCP 8080"" dir=in action=allow protocol=TCP localport=8080 profile=private"; Flags: runhidden; Tasks: firewall; StatusMsg: "ファイアウォール規則を追加しています..."
Filename: "{win}\explorer.exe"; Parameters: """{app}\{#MyAppExeName}"""; Description: "{#MyAppName} を今すぐ起動する"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "taskkill"; Parameters: "/F /IM {#MyAppExeName}"; Flags: runhidden; RunOnceId: "KillLocalTTSBridge"
