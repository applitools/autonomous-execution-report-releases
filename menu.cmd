@echo off
rem Double-click to open the Applitools records menu (Windows). It runs menu.ps1 beside this file.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0menu.ps1" %*
set rc=%errorlevel%
if not "%rc%"=="0" (
  echo.
  pause
)
exit /b %rc%
