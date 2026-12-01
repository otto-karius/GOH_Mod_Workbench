; GOH Mod Workbench v1.6.0 Inno Setup 安装脚本
; 严格基于 PyInstaller 产物 ..\dist\GOH_Mod_Workbench 构建标准安装程序，自动排除 portable.flag 与 data 目录

[Setup]
AppId={{B4E73E3C-9A2F-4F4A-8D1A-5B8E716D9A02}}
AppName=GOH Mod Workbench
AppVersion=1.6.0
AppPublisher=Otto Karius
AppPublisherURL=https://github.com/otto-karius/GOH_Mod_Workbench
DefaultDirName={autopf}\GOH Mod Workbench
DefaultGroupName=GOH Mod Workbench
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
SetupIconFile=..\assets\icons\app.ico
UninstallDisplayIcon={app}\GOH_Mod_Workbench.exe
OutputDir=..\dist
OutputBaseFilename=GOH_Mod_Workbench_v1.6.0_Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\GOH_Mod_Workbench\*"; DestDir: "{app}"; Excludes: "portable.flag,data\*"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\GOH Mod Workbench"; Filename: "{app}\GOH_Mod_Workbench.exe"
Name: "{group}\{cm:UninstallProgram,GOH Mod Workbench}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\GOH Mod Workbench"; Filename: "{app}\GOH_Mod_Workbench.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\GOH_Mod_Workbench.exe"; Description: "{cm:LaunchProgram,GOH Mod Workbench}"; Flags: nowait postinstall skipifsilent
