[Setup]
AppId={{8F3B2A1C-5E4D-4B9A-9C12-7E6D5F4A3B21}
AppName=EagleViewer
AppVersion=1.0.0
AppPublisher=Local
DefaultDirName={autopf}\EagleViewer
DefaultGroupName=EagleViewer
PrivilegesRequired=lowest
OutputDir=Output
OutputBaseFilename=EagleViewer-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
DisableProgramGroupPage=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加选项:"
Name: "contextmenu"; Description: "添加到文件夹右键菜单 (用 EagleViewer 浏览)"; GroupDescription: "附加选项:"

[Files]
Source: "dist-dir\EagleViewer\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\EagleViewer"; Filename: "{app}\EagleViewer.exe"
Name: "{autodesktop}\EagleViewer"; Filename: "{app}\EagleViewer.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Classes\Directory\shell\EagleViewer"; ValueType: string; ValueData: "用 EagleViewer 浏览"; Flags: uninsdeletekey; Tasks: contextmenu
Root: HKCU; Subkey: "Software\Classes\Directory\shell\EagleViewer"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\EagleViewer.exe"; Tasks: contextmenu
Root: HKCU; Subkey: "Software\Classes\Directory\shell\EagleViewer\command"; ValueType: string; ValueData: """{app}\EagleViewer.exe"" ""%1"""; Tasks: contextmenu
Root: HKCU; Subkey: "Software\Classes\Directory\Background\shell\EagleViewer"; ValueType: string; ValueData: "用 EagleViewer 浏览"; Flags: uninsdeletekey; Tasks: contextmenu
Root: HKCU; Subkey: "Software\Classes\Directory\Background\shell\EagleViewer"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\EagleViewer.exe"; Tasks: contextmenu
Root: HKCU; Subkey: "Software\Classes\Directory\Background\shell\EagleViewer\command"; ValueType: string; ValueData: """{app}\EagleViewer.exe"" ""%V"""; Tasks: contextmenu

[Run]
Filename: "{app}\EagleViewer.exe"; Description: "启动 EagleViewer"; Flags: nowait postinstall skipifsilent unchecked
