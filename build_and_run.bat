@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion

rem ============================================================
rem  RepoDesk — сборка и запуск
rem  Один файл: пересобрать exe, запустить exe, запустить из
rem  исходников для отладки.
rem ============================================================

cd /d "%~dp0"
set "ROOT=%~dp0"
set "SPEC=RepoDesk.spec"
set "EXE=dist\RepoDesk.exe"
set "VENV=.venv"
set "VPY=%VENV%\Scripts\python.exe"
set "VPIP=%VENV%\Scripts\pip.exe"

:menu
cls
echo ============================================================
echo   RepoDesk - сборка и запуск
echo ============================================================
echo   1. Пересобрать exe и запустить
echo   2. Запустить готовый exe из dist\
echo   3. Запустить из исходников (python app.py, для отладки)
echo   4. Только пересобрать exe (без запуска)
echo   5. Очистить build и dist
echo   0. Выход
echo ============================================================
set /p CHOICE=Выбери пункт: 

if "%CHOICE%"=="1" goto build_run
if "%CHOICE%"=="2" goto run_exe
if "%CHOICE%"=="3" goto run_src
if "%CHOICE%"=="4" goto build_only
if "%CHOICE%"=="5" goto clean
if "%CHOICE%"=="0" goto end
goto menu

rem ---------- подготовка окружения ----------
:ensure_venv
if exist "%VPY%" (
    echo [venv] найден: %VENV%
    goto :eof
)
echo [venv] создаю %VENV%...
python -m venv "%VENV%"
if errorlevel 1 (
    echo ОШИБКА: не удалось создать venv. Установлен ли Python и есть ли он в PATH?
    pause
    exit /b 1
)
echo [venv] обновляю pip...
"%VPY%" -m pip install --upgrade pip setuptools wheel
if errorlevel 1 (
    echo ОШИБКА: pip не обновился. Проверь интернет/прокси.
    pause
    exit /b 1
)
goto :eof

:ensure_deps
echo [deps] ставлю pywebview и pyinstaller...
"%VPY%" -m pip install --upgrade pywebview pyinstaller
if errorlevel 1 (
    echo ОШИБКА: зависимости не установились. Проверь интернет/прокси.
    pause
    exit /b 1
)
echo [deps] готово.
goto :eof

rem ---------- 1: пересобрать и запустить ----------
:build_run
call :ensure_venv
call :ensure_deps
echo [build] чищу build и dist...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
echo [build] pyinstaller %SPEC%...
"%VPY%" -m PyInstaller --noconfirm "%SPEC%"
if errorlevel 1 (
    echo ОШИБКА сборки. Смотри вывод выше.
    pause
    goto menu
)
echo [build] готово: %EXE%
if not exist "%EXE%" (
    echo ОШИБКА: %EXE% не найден после сборки.
    pause
    goto menu
)
echo [run] запускаю %EXE%...
start "" "%EXE%"
goto menu

rem ---------- 2: запустить готовый exe ----------
:run_exe
if not exist "%EXE%" (
    echo Файл %EXE% не найден. Сначала собери (пункт 1 или 4).
    pause
    goto menu
)
echo [run] запускаю %EXE%...
start "" "%EXE%"
goto menu

rem ---------- 3: запуск из исходников ----------
:run_src
call :ensure_venv
if not exist "%VPY%" (
    echo ОШИБКА: venv отсутствует.
    pause
    goto menu
)
echo [run] python app.py...
"%VPY%" app.py
goto menu

rem ---------- 4: только пересобрать ----------
:build_only
call :ensure_venv
call :ensure_deps
echo [build] чищу build и dist...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
echo [build] pyinstaller %SPEC%...
"%VPY%" -m PyInstaller --noconfirm "%SPEC%"
if errorlevel 1 (
    echo ОШИБКА сборки.
    pause
    goto menu
)
echo [build] готово: %EXE%
pause
goto menu

rem ---------- 5: очистка ----------
:clean
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
if exist "%SPEC%.bak" del /q "%SPEC%.bak"
echo [clean] build и dist удалены.
pause
goto menu

:end
endlocal
exit /b 0
