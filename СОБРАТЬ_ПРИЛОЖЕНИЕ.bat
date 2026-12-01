@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion

rem ============================================================
rem  RepoDesk - build in one click.
rem  Builds dist\RepoDesk.exe, copies .env next to the exe.
rem  Double-click this file to build.
rem ============================================================

cd /d "%~dp0"
set "ROOT=%~dp0"
set "SPEC=RepoDesk.spec"
set "EXE=dist\RepoDesk.exe"
set "VENV=.venv"
set "VPY=%VENV%\Scripts\python.exe"

echo ============================================================
echo   RepoDesk - build
echo ============================================================
echo.

if exist "%VPY%" (
    echo [venv] found: %VENV%
) else (
    echo [venv] creating %VENV%...
    python -m venv "%VENV%"
    if errorlevel 1 (
        echo ERROR: could not create venv. Is Python installed and on PATH?
        pause
        exit /b 1
    )
    "%VPY%" -m pip install --upgrade pip setuptools wheel
)

echo [deps] installing pywebview and pyinstaller...
"%VPY%" -m pip install --upgrade pywebview pyinstaller
if errorlevel 1 (
    echo ERROR: dependencies failed. Check internet/proxy.
    pause
    exit /b 1
)

echo [build] cleaning build and dist...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo [build] pyinstaller %SPEC%...
"%VPY%" -m PyInstaller --noconfirm "%SPEC%"
if errorlevel 1 (
    echo ERROR: build failed. See output above.
    pause
    exit /b 1
)

if not exist "%EXE%" (
    echo ERROR: %EXE% not found after build.
    pause
    exit /b 1
)
echo [build] done: %EXE%

if exist "bridge\.env" (
    copy /y "bridge\.env" "dist\.env" >nul
    echo [env] copied bridge\.env -^> dist\.env
) else (
    if exist "bridge\.env.example" (
        copy /y "bridge\.env.example" "dist\.env" >nul
        echo [env] WARNING: bridge\.env missing. Copied template to dist\.env - fill in API_KEY.
    ) else (
        echo [env] WARNING: no .env found. Create dist\.env with API_KEY manually.
    )
)

echo.
echo ============================================================
echo   DONE!
echo   Run: dist\RepoDesk.exe
echo   Or double-click ЗАПУСТИТЬ_RepoDesk.bat
echo ============================================================
echo.

set /p RUNNOW=Launch now? (y/n): 
if /i "%RUNNOW%"=="y" (
    start "" "%EXE%"
)

pause
exit /b 0
