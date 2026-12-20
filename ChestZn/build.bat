@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "PY=env\Scripts\python.exe"
if not exist "%PY%" set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo Create the developer environment first. See ..\CONTRIBUTING.md.
  exit /b 1
)
for /f %%I in ('powershell.exe -NoProfile -NonInteractive -Command "[guid]::NewGuid().ToString('N')"') do set "RUN_ID=%%I"
if not defined RUN_ID exit /b 1
set "OUT=%CD%\dist\%RUN_ID%"
set "WORK=%TEMP%\Dotmark_build_%RUN_ID%"
"%PY%" -m PyInstaller --noconfirm --distpath "%OUT%" --workpath "%WORK%" ChestZn.spec
if errorlevel 1 exit /b 1
if not exist "%OUT%\Dotmark.exe" exit /b 1
echo Dotmark.exe: "%OUT%\Dotmark.exe"
