; ═══════════════════════════════════════════════════════════════════
;  Eco Buro System — установщик (Inno Setup 6)
;
;  Макросы передаёт build.py:
;    AppVersion, AppName, AppPublisher, AppExeName, AppIcon, AppUrl,
;    HasDshRuntime / NoDshRuntime (упаковать runtime\dsh или собрать без него)
;
;  Арт мастера пересобирается скриптом:
;    python tools/make_installer_art.py  →  installer/assets/*.png
;
;  ВАЖНО: AppId — ключ обновления. Суффикс -PhotoEnjoyer сохранён
;  намеренно: именно с ним ставились версии 0.x, поэтому 1.0.0.0
;  встаёт поверх старой установки, а не второй копией. Менять нельзя.
; ═══════════════════════════════════════════════════════════════════

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef AppName
  #define AppName "Eco Buro System"
#endif
#ifndef AppPublisher
  #define AppPublisher "Eco Buro System"
#endif
#ifndef AppExeName
  #define AppExeName "EcoBuroSystem"
#endif
#ifndef AppIcon
  #define AppIcon "icon.ico"
#endif
#ifndef AppUrl
  #define AppUrl "https://github.com/webronin-inc/PhotoEnjoyer"
#endif

; ── нативный рантайм DeepSeek Harness (агентский режим) ─────────────
; build.py после tools/prepare_dsh_runtime.py передаёт ровно один флаг:
;   /DHasDshRuntime=1  — упаковать runtime\dsh;
;   /DNoDshRuntime=1   — собрать установщик без агентского режима.
; Без флагов (ручной запуск ISCC) наличие рантайма определяется по файлам.
; Сравнивать значение /D-макроса нельзя (ISCC подставляет строку), поэтому
; ниже оно превращается в числовой DshEnabled.
#ifdef HasDshRuntime
  #define DshEnabled 1
#else
  #ifdef NoDshRuntime
    #define DshEnabled 0
  #else
    #if FileExists("runtime\dsh\deepseek_harness\__init__.py")
      #define DshEnabled 1
    #else
      #define DshEnabled 0
    #endif
  #endif
#endif

; Тёмный мастер: Inno 6.6+ умеет dark-режим. На старых 6.x остаётся
; обычный modern — установщик продолжит собираться.
#define WizardAppearance ""
#if VER >= EncodeVer(6, 6, 0)
  #define WizardAppearance " dark"
#endif

#define WizardArtDir "installer\assets"

[Setup]
; Точное значение из 0.x — с закрывающей скобкой: именно так назывался
; ключ Uninstall ({...-PhotoEnjoyer}_is1). Суффикс -PhotoEnjoyer сохранён
; намеренно: это ключ обновления от 0.x, менять нельзя.
AppId={{1E2D4E1B-1DAA-484D-971F-54B5C4925CF5}-PhotoEnjoyer}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppUrl}
AppSupportURL={#AppUrl}
AppUpdatesURL={#AppUrl}
AppCopyright=© {#AppPublisher}

DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableWelcomePage=no
AllowNoIcons=yes
UsePreviousAppDir=yes
UsePreviousGroup=no
UsePreviousTasks=yes

; Имя файла: EcoBuroSystem-Setup-1.0.0.0.exe (AppExeName без пробелов)
OutputDir=installer
OutputBaseFilename={#AppExeName}-Setup-{#AppVersion}

; 64-МБ словарь жмёт 143-МБ Node SEA exe рантайма DSH чуть лучше, чем max
; (32 МБ): установщик остаётся одним файлом и экономит ~1 МБ.
Compression=lzma2/ultra64
SolidCompression=yes
LZMAUseSeparateProcess=yes

; ── внешний вид ────────────────────────────────────────────────────
WizardStyle=modern{#WizardAppearance}
WizardResizable=no
WizardSizePercent=100
WizardImageFile={#WizardArtDir}\wizard-large.png,{#WizardArtDir}\wizard-large@1.5x.png,{#WizardArtDir}\wizard-large@2x.png
WizardSmallImageFile={#WizardArtDir}\wizard-small.png,{#WizardArtDir}\wizard-small@2x.png
#if VER >= EncodeVer(6, 7, 0)
; Фон страниц в тон левой панели — картинка не «приклеена» к серому.
WizardBackColor=#0f1220
WizardBackColorDynamicDark=#0f1220
#endif

; ── поведение ──────────────────────────────────────────────────────
PrivilegesRequired=admin
PrivilegesRequiredOverridesAllowed=commandline
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
CloseApplications=yes
RestartApplications=no
SetupLogging=yes
ChangesAssociations=no

UninstallDisplayName={#AppName}
UninstallDisplayIcon={app}\{#AppExeName}.exe

; ── метаданные EXE установщика ─────────────────────────────────────
VersionInfoVersion={#AppVersion}
VersionInfoCompany={#AppPublisher}
VersionInfoDescription={#AppName} — установка
VersionInfoProductName={#AppName}
VersionInfoProductVersion={#AppVersion}
VersionInfoCopyright=© {#AppPublisher}

#ifdef AppIcon
  #if FileExists(AppIcon)
SetupIconFile={#AppIcon}
  #endif
#endif

LicenseFile=LICENSE.txt
InfoBeforeFile=installer\WHATS_NEW.txt

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
russian.CheckUpdates=Проверить обновления
english.CheckUpdates=Check for updates
russian.StartupTask=Запускать {#AppName} при входе в Windows
english.StartupTask=Start {#AppName} when I sign in to Windows
russian.AdditionalTasks=Дополнительно:
english.AdditionalTasks=Additional tasks:
russian.LaunchApp=Запустить {#AppName}
english.LaunchApp=Launch {#AppName}

[Messages]
russian.SetupAppTitle=Установка {#AppName}
russian.SetupWindowTitle=Установка %1
russian.WelcomeLabel1=Добро пожаловать
russian.WelcomeLabel2=Мастер установит [name/ver] на этот компьютер.%n%nЕсли [name] запущен, установщик аккуратно закроет его и продолжит. Ваши файлы и настройки не пострадают.
russian.LicenseLabel=Условия использования {#AppName}
russian.LicenseLabel3=Прочитайте лицензию ниже. Чтобы продолжить, выберите «Я принимаю условия соглашения» и нажмите «Далее».
russian.WizardInfoBefore=Что нового
russian.InfoBeforeLabel=Коротко о том, что изменилось в этой версии.
russian.InfoBeforeClickLabel=Нажмите «Далее», чтобы продолжить установку.
russian.FinishedHeadingLabel=Установка завершена
russian.FinishedLabel=Готово. [name] установлена и готова к работе.%n%nЗапустить приложение можно из меню «Пуск» или с рабочего стола.
russian.FinishedLabelNoIcons=Готово. [name] установлена и готова к работе.
russian.ConfirmUninstall=Удалить %1 и все файлы программы? Личные документы и настройки останутся на месте.
russian.UninstalledAll=Удаление %1 завершено.

english.SetupAppTitle=Install {#AppName}
english.SetupWindowTitle=Install %1
english.WelcomeLabel1=Welcome
english.WelcomeLabel2=This wizard will install [name/ver] on your computer.%n%nIf [name] is running, Setup will close it and continue. Your files and settings will be kept.
english.LicenseLabel=Terms of use for {#AppName}
english.LicenseLabel3=Please read the license below. To continue, select "I accept the agreement" and click Next.
english.WizardInfoBefore=What's new
english.InfoBeforeLabel=A quick look at what changed in this release.
english.InfoBeforeClickLabel=Click Next to continue with the installation.
english.FinishedHeadingLabel=[name] is installed
english.FinishedLabel=All done. [name] is installed and ready to use.%n%nYou can start it from the Start menu or the desktop shortcut.
english.FinishedLabelNoIcons=All done. [name] is installed and ready to use.
english.ConfirmUninstall=Remove %1 and all of its program files? Your personal documents and settings will be kept.
english.UninstalledAll=%1 has been removed from your computer.

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; \
      GroupDescription: "{cm:AdditionalIcons}"; Flags: checkedonce
Name: "autostart"; Description: "{cm:StartupTask}"; \
      GroupDescription: "{cm:AdditionalTasks}"; Flags: unchecked

[Files]
; onedir-сборка PyInstaller целиком
Source: "dist\{#AppExeName}\*"; DestDir: "{app}"; \
    Flags: ignoreversion recursesubdirs createallsubdirs
; ── агентский рантайм DeepSeek Harness ─────────────────────────────
; Отдельная папка рядом с exe (НЕ внутри _internal и не внутри exe):
; 150-МБ Node SEA бинарь не должен проходить через PyInstaller.
; Inno сжимает её в общий solid-поток, поэтому деплой остаётся одним
; установщиком. Source — готовый runtime\dsh из tools/prepare_dsh_runtime.py.
#if DshEnabled == 1
Source: "runtime\dsh\*"; DestDir: "{app}\runtime\dsh"; \
    Excludes: "*.pyc,*.pyo,__pycache__\*"; \
    Flags: ignoreversion recursesubdirs createallsubdirs
#endif
Source: "README.md"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist
Source: "LICENSE.txt"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist
Source: "installer\WHATS_NEW.txt"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}.exe"
Name: "{group}\{cm:CheckUpdates}"; Filename: "{app}\{#AppExeName}.exe"; Parameters: "--check-updates"
Name: "{group}\{cm:UninstallProgram,{#AppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}.exe"; Tasks: desktopicon
Name: "{userstartup}\{#AppName}"; Filename: "{app}\{#AppExeName}.exe"; Tasks: autostart

[Registry]
; App Paths: позволяет запускать приложение из Win+R по имени exe
Root: HKA; Subkey: "Software\Microsoft\Windows\CurrentVersion\App Paths\{#AppExeName}.exe"; \
      ValueType: string; ValueName: ""; ValueData: "{app}\{#AppExeName}.exe"; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Microsoft\Windows\CurrentVersion\App Paths\{#AppExeName}.exe"; \
      ValueType: string; ValueName: "Path"; ValueData: "{app}"; Flags: uninsdeletekey

[InstallDelete]
; После смены имени (PhotoEnjoyer → Eco Buro System) убираем прежний exe
; и старые ярлыки, чтобы не осталось двух копий приложения.
Type: files; Name: "{app}\PhotoEnjoyer.exe"
Type: filesandordirs; Name: "{autoprograms}\PhotoEnjoyer"
Type: files; Name: "{autodesktop}\PhotoEnjoyer.lnk"
Type: files; Name: "{userstartup}\PhotoEnjoyer.lnk"
; SDK глубоко вложен и обновляется только целиком: старую папку сносим перед
; распаковкой, иначе после апгрейда останутся файлы прошлой версии и рантайм
; «залипнет» на старом SDK. Удаляем лишь когда в новом установщике есть замена.
#if DshEnabled == 1
Type: filesandordirs; Name: "{app}\runtime\dsh"
#endif

[Run]
Filename: "{app}\{#AppExeName}.exe"; Description: "{cm:LaunchApp}"; \
          Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\plugins"
; Рантайм DSH: файлы ставит установщик, но при работе приложения в папке
; может появиться байткод (__pycache__) — удаляем папку целиком.
Type: filesandordirs; Name: "{app}\runtime"
