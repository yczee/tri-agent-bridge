@echo off
setlocal
set "TRI_WIZARD_PAUSE=1"
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\manage.ps1" %*
exit /b %ERRORLEVEL%
