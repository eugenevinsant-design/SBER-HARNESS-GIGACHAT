@echo off
rem --- RepoDesk: выбор папки и запуск моста ---

rem Проверяем наличие python
where python >nul 2>&1
if errorlevel 1 (
    echo Ошибка: Python не найден в PATH. Установите Python и добавьте его в PATH.
    pause
    exit /b 1
)

rem Проверяем наличие папки bridge и файла bridge.py
if not exist "bridge\bridge.py" (
    echo Ошибка: не найден файл bridge\bridge.py. Убедитесь, что вы запускаете этот bat из корня проекта repodesk.
    pause
    exit /b 1
)

rem Выбор папки через PowerShell (диалог выбора папки)
for /f "delims=" %%I in ('
    powershell -NoProfile -Command "Add-Type -AssemblyName System.Windows.Forms; $f = New-Object System.Windows.Forms.FolderBrowserDialog; $f.Description = 'Выберите рабочую папку проекта для RepoDesk'; $f.ShowNewFolderButton = $false; if($f.ShowDialog() -eq 'OK') { $f.SelectedPath }"
') do set "WORKDIR=%%I"

if not defined WORKDIR (
    echo Выбор папки отменён.
    pause
    exit /b 0
)

echo Выбрана папка: %WORKDIR%

rem Запуск моста с передачей рабочей папки через переменную окружения
set "REPDESK_DIR=%WORKDIR%"
set "REPDESK_TOK=rdsk-2026-11"

echo Запуск моста...
python "%~dp0bridge\bridge.py"
