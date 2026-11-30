@echo off
REM One-time local setup: local PostgreSQL database + .env for this PC + first Admin login.
REM Double-click this file. It asks for the PostgreSQL 'postgres' password and a password for your login.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\setup_local.ps1" -Username pavan.sanap -Email pavan.sanap@karnex.in -FullName "Pavan Sanap"
echo.
echo (setup script finished with code %ERRORLEVEL%)
pause
