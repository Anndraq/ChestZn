@echo off
setlocal
if not exist "%~dp0Dotmark_Setup.exe" (
  echo Place Dotmark_Setup.exe beside this batch file, or run the installer directly.
  echo See docs\requirements.md for prerequisites and ../CONTRIBUTING.md for release builds.
  exit /b 1
)
start "" "%~dp0Dotmark_Setup.exe"
exit /b %ERRORLEVEL%
