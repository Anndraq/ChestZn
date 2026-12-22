; Build with make_setup.ps1 and a verified release manifest.
#ifndef ReleaseManifestChecked
  #error "Build Setup through make_setup.ps1 with a matching Dotmark.build.json."
#endif

[Setup]
AppId={{9C52E523-2892-4217-B5E3-72C411082AA1}
AppName=Dotmark
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}
VersionInfoProductVersion={#AppVersion}
VersionInfoProductTextVersion={#AppVersion}
#ifdef ReleaseSignTool
SignTool={#ReleaseSignTool}
SignedUninstaller=yes
#endif
AppPublisher=Dotmark
AppPublisherURL=https://github.com/Anndraq/ChestZn
AppSupportURL=https://github.com/Anndraq/ChestZn/issues
DefaultDirName={autopf}\Dotmark
DisableProgramGroupPage=yes
OutputDir={#DistDir}
OutputBaseFilename=Dotmark_Setup
SetupIconFile=..\app.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\Dotmark.exe
RestartApplications=no

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked
Name: "sqlclient"; Description: "Проверить драйвер для прямого подключения к MS SQL Server"; Flags: unchecked

[Files]
Source: "dotmark-setup-header.png"; Flags: dontcopy
Source: "{#PayloadDir}\Dotmark.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "README.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "Dotmark_Руководство_по_эксплуатации.pdf"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "requirements.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "install-gs.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "admin.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "operator.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "printer.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "problems.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "database.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "network-upgrade.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "backup.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "..\support\check-printing.ps1"; DestDir: "{app}\support"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\Dotmark"; Filename: "{app}\Dotmark.exe"
Name: "{autodesktop}\Dotmark"; Filename: "{app}\Dotmark.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Dotmark.exe"; Description: "Запустить Dotmark"; Flags: nowait postinstall skipifsilent unchecked runasoriginaluser

[Code]
const
  GsUrl = 'https://github.com/ArtifexSoftware/ghostpdl-downloads/releases/download/gs10081/gs10081w64.exe';
  GsSha256 = 'e661bfbbbbbd3935a5b6f26dd5e5856e3b1434288178a1132be1cdd5fc28adb8';
  VcUrl = 'https://aka.ms/vc14/vc_redist.x64.exe';
  OdbcUrl = 'https://go.microsoft.com/fwlink/?linkid=2388792';

var
  DownloadPage: TDownloadWizardPage;

procedure InitializeDotmarkHeader;
var
  Header: TPanel;
  Artwork: TBitmapImage;
  HeaderHeight, ArtworkHeight: Integer;
begin
  ExtractTemporaryFile('dotmark-setup-header.png');
  Header := TPanel.Create(WizardForm);
  Header.Parent := WizardForm;
  Header.BevelOuter := bvNone;
  Header.Color := $002C1D17;
  Header.ParentBackground := False;

  Artwork := TBitmapImage.Create(WizardForm);
  Artwork.Parent := Header;
  Artwork.PngImage.LoadFromFile(ExpandConstant('{tmp}\dotmark-setup-header.png'));
  Artwork.Stretch := True;

  { The logo and code sit in the central band. Clip only the empty margins,
    preserving the source aspect ratio and leaving native page titles in place. }
  HeaderHeight := (WizardForm.ClientWidth * 280) div Artwork.PngImage.Width;
  ArtworkHeight := (WizardForm.ClientWidth * Artwork.PngImage.Height) div Artwork.PngImage.Width;
  WizardForm.ClientHeight := WizardForm.ClientHeight + HeaderHeight;
  WizardForm.IncTopDecHeight(WizardForm.OuterNotebook, HeaderHeight);

  Header.SetBounds(0, 0, WizardForm.ClientWidth, HeaderHeight);
  Header.Anchors := [akLeft, akTop, akRight];
  Artwork.SetBounds(0, (HeaderHeight - ArtworkHeight) div 2, Header.Width, ArtworkHeight);
  Artwork.Anchors := [akTop];
end;

procedure InitializeWizard;
begin
  InitializeDotmarkHeader;
  DownloadPage := CreateDownloadPage('Загрузка компонентов',
    'Файл будет загружен с сайта производителя.', nil);
end;

function VcInstalled: Boolean;
var
  Installed: Cardinal;
begin
  Result := RegQueryDWordValue(HKLM64,
    'SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64',
    'Installed', Installed) and (Installed = 1);
end;

function OdbcInstalled: Boolean;
var
  State: String;
begin
  Result := (RegQueryStringValue(HKLM64, 'SOFTWARE\ODBC\ODBCINST.INI\ODBC Drivers',
    'ODBC Driver 17 for SQL Server', State) and (CompareText(State, 'Installed') = 0)) or
    (RegQueryStringValue(HKLM64, 'SOFTWARE\ODBC\ODBCINST.INI\ODBC Drivers',
    'ODBC Driver 18 for SQL Server', State) and (CompareText(State, 'Installed') = 0)) or
    (RegQueryStringValue(HKLM64, 'SOFTWARE\ODBC\ODBCINST.INI\ODBC Drivers',
    'SQL Server Native Client 11.0', State) and (CompareText(State, 'Installed') = 0));
end;

function HasGsConsole(Path: String): Boolean;
begin
  Path := Trim(Path);
  if (Length(Path) >= 2) and (Path[1] = '"') and (Path[Length(Path)] = '"') then
    Path := Copy(Path, 2, Length(Path) - 2);
  Result := (Path <> '') and
    (FileExists(AddBackslash(Path) + 'gswin64c.exe') or
     FileExists(AddBackslash(Path) + 'gswin32c.exe'));
end;

function HasGsRegistry(Root: Integer; Base: String): Boolean;
var
  Names: TArrayOfString;
  DllPath: String;
  I: Integer;
begin
  Result := False;
  if RegGetSubkeyNames(Root, Base, Names) then
    for I := 0 to GetArrayLength(Names) - 1 do
      if RegQueryStringValue(Root, Base + '\' + Names[I], 'GS_DLL', DllPath) and
         HasGsConsole(ExtractFileDir(DllPath)) then
      begin
        Result := True;
        Exit;
      end;
end;

function HasGsInFolder(Folder: String): Boolean;
var
  Found: TFindRec;
begin
  Result := False;
  if FindFirst(AddBackslash(Folder) + 'gs*', Found) then
    try
      repeat
        if ((Found.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0) and
           HasGsConsole(AddBackslash(Folder) + Found.Name + '\bin') then
        begin
          Result := True;
          Exit;
        end;
      until not FindNext(Found);
    finally
      FindClose(Found);
    end;
end;

function HasGsInPath: Boolean;
var
  Paths, Part: String;
  Sep: Integer;
begin
  Result := False;
  Paths := GetEnv('PATH');
  while Paths <> '' do
  begin
    Sep := Pos(';', Paths);
    if Sep = 0 then
      Sep := Length(Paths) + 1;
    Part := Copy(Paths, 1, Sep - 1);
    Delete(Paths, 1, Sep);
    if HasGsConsole(Part) then
    begin
      Result := True;
      Exit;
    end;
  end;
end;

function GhostscriptInstalled: Boolean;
begin
  Result := HasGsRegistry(HKLM64, 'Software\GPL Ghostscript') or
    HasGsRegistry(HKLM32, 'Software\GPL Ghostscript') or
    HasGsRegistry(HKCU64, 'Software\GPL Ghostscript') or
    HasGsRegistry(HKCU32, 'Software\GPL Ghostscript') or
    HasGsRegistry(HKLM64, 'Software\Artifex Ghostscript') or
    HasGsRegistry(HKCU64, 'Software\Artifex Ghostscript') or
    HasGsInFolder(ExpandConstant('{commonpf64}\gs')) or
    HasGsInFolder(ExpandConstant('{commonpf32}\gs')) or HasGsInPath;
end;

function MicrosoftSigned(Path: String): Boolean;
var
  Script: String;
  ResultCode: Integer;
begin
  StringChangeEx(Path, '''', '''''', True);
  Script := '$ErrorActionPreference=''Stop''; ' +
    '$s=Get-AuthenticodeSignature -LiteralPath ''' + Path + '''; ' +
    'if ($s.Status -eq ''Valid'' -and $s.SignerCertificate -and ' +
    '$s.SignerCertificate.GetNameInfo([System.Security.Cryptography.X509Certificates.X509NameType]::SimpleName,$false) ' +
    '-eq ''Microsoft Corporation'') {exit 0}; exit 1';
  Result := Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
    '-NoLogo -NoProfile -NonInteractive -Command ' + AddQuotes(Script),
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode) and (ResultCode = 0);
end;

function InstallDependency(Url, FileName, Sha256: String; IsMsi: Boolean;
  var NeedsRestart: Boolean): Boolean;
var
  LocalPath, ProgramPath, Params: String;
  ResultCode: Integer;
begin
  Result := False;
  LocalPath := ExpandConstant('{tmp}\') + FileName;
  DeleteFile(LocalPath);
  DownloadPage.Clear;
  DownloadPage.Add(Url, FileName, Sha256);
  DownloadPage.Show;
  try
    try
      DownloadPage.Download;
    except
      Log('Dependency download or verification failed: ' + FileName + ': ' + GetExceptionMessage);
      Exit;
    end;
  finally
    DownloadPage.Hide;
  end;
  if (Sha256 = '') and not MicrosoftSigned(LocalPath) then
  begin
    Log('Microsoft signature validation failed: ' + FileName);
    Exit;
  end;
  if IsMsi then
  begin
    ProgramPath := ExpandConstant('{sys}\msiexec.exe');
    Params := '/i ' + AddQuotes(LocalPath) + ' /norestart';
  end
  else
  begin
    ProgramPath := LocalPath;
    Params := '';
    if FileName = 'vc_redist.x64.exe' then
      Params := '/install /passive /norestart';
  end;
  if not ShellExec('runas', ProgramPath, Params, ExpandConstant('{tmp}'),
    SW_SHOWNORMAL, ewWaitUntilTerminated, ResultCode) then
  begin
    Log('Dependency start refused or failed: ' + FileName + ' (' + IntToStr(ResultCode) + ')');
    Exit;
  end;
  Log('Dependency exit: ' + FileName + ' (' + IntToStr(ResultCode) + ')');
  NeedsRestart := NeedsRestart or (ResultCode = 3010) or (ResultCode = 1641);
  Result := (ResultCode = 0) or (ResultCode = 3010) or (ResultCode = 1641);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if not VcInstalled then
  begin
    if WizardSilent then
    begin
      Result := 'Сначала установите Microsoft Visual C++ Redistributable x64.';
      Exit;
    end;
    if MsgBox('Не найден Microsoft Visual C++ Redistributable x64. Загрузить и установить его с сайта Microsoft?',
      mbConfirmation, MB_YESNO or MB_DEFBUTTON2) <> IDYES then
    begin
      Result := 'Для запуска Dotmark установите Microsoft Visual C++ Redistributable x64 и повторите установку.';
      Exit;
    end;
    if not InstallDependency(VcUrl, 'vc_redist.x64.exe', '', False, NeedsRestart) then
      Log('VC++ returned failure; checking whether it was already installed.');
    if not VcInstalled and not NeedsRestart then
    begin
      Result := 'Не удалось подтвердить установку Microsoft Visual C++ Redistributable x64. См. журнал установки.';
      Exit;
    end;
  end;

  if WizardSilent then
  begin
    if WizardIsTaskSelected('sqlclient') and not OdbcInstalled then
      Result := 'Для прямой SQL-интеграции установите ODBC Driver 17/18 x64; на существующем посту также определяется Native Client 11.0 x64.';
    Exit;
  end;

  if WizardIsTaskSelected('sqlclient') and not OdbcInstalled then
    if MsgBox('Не найден установленный SQL-драйвер x64 (ODBC 17/18 либо Native Client 11.0). Загрузить и установить Driver 17 с сайта Microsoft?',
      mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
    begin
      if not InstallDependency(OdbcUrl, 'msodbcsql17.msi', '', True, NeedsRestart) then
        Log('ODBC installer returned failure.');
      if not OdbcInstalled then
        MsgBox('ODBC не найден после установки. Dotmark установится; проверьте драйвер перед прямым подключением к SQL Server.',
          mbInformation, MB_OK);
    end;

  if not GhostscriptInstalled then
    if MsgBox('Ghostscript не найден. Для обычных этикеток Dotmark он не нужен.'#13#10 +
      'Загрузить Ghostscript 10.08.1 x64 с официального сайта Artifex и открыть его установщик?',
      mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
    begin
      if not InstallDependency(GsUrl, 'gs10081w64.exe', GsSha256, False, NeedsRestart) then
        Log('Optional Ghostscript installer returned failure.');
      if not GhostscriptInstalled then
        MsgBox('Ghostscript не найден после установки. Dotmark установится без него.',
          mbInformation, MB_OK);
    end;
end;

function InitializeSetup: Boolean;
begin
  Result := ExpandConstant('{param:DOTMARKCHECK|0}') <> '1';
  if not Result then
  begin
    Log('DOTMARK_CHECK read-only; application files will not be installed.');
    Log('DOTMARK_CHECK VC=' + IntToStr(Ord(VcInstalled)));
    Log('DOTMARK_CHECK ODBC=' + IntToStr(Ord(OdbcInstalled)));
    Log('DOTMARK_CHECK GHOSTSCRIPT=' + IntToStr(Ord(GhostscriptInstalled)));
  end;
end;
