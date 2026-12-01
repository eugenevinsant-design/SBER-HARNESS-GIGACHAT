@echo off
chcp 65001 >nul
rem ============================================================
rem  RepoDesk - launch the built app.
rem  Double-click to start dist\RepoDesk.exe.
rem  If the exe is missing, tells you to run СОБРАТЬ_ПРИЛОЖЕНИЕ.bat first.
rem ============================================================

cd /d "%~dp0"
set "EXE=dist\RepoDesk.exe"

if not exist "%EXE%" (
    echo ============================================================
    echo   RepoDesk is not built yet.
    echo   Double-click СОБРАТЬ_ПРИЛОЖЕНИЕ.bat to build it first.
    echo ============================================================
    pause
    exit /b 1
)

start "" "%EXE%"
exit /b 0
