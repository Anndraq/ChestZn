@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "PY=%DOTMARK_BUILD_PYTHON%"
if not defined PY set "PY=.venv\Scripts\python.exe"
if not defined DOTMARK_BUILD_PYTHON if not exist "%PY%" set "PY=env\Scripts\python.exe"
if not exist "%PY%" (
  echo Set up a developer release environment first. See ..\CONTRIBUTING.md.
  exit /b 1
)
for /f %%I in ('powershell.exe -NoProfile -NonInteractive -Command "[guid]::NewGuid().ToString('N')"') do set "RUN_ID=%%I"
if not defined RUN_ID exit /b 1
"%PY%" -B release_build.py --stage "%TEMP%\Dotmark-release-%RUN_ID%" %*
exit /b %ERRORLEVEL%
