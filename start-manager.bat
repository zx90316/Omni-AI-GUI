@echo off
setlocal
rem Omni AI Manager launcher and watchdog.
rem  - Starts the Manager (no console window) and waits for it.
rem  - If the Manager exits normally (closed by the user), this script ends.
rem  - If it crashes or is killed, it is started again after 15 seconds; the new
rem    Manager re-adopts the Backend/Frontend that are still running.
rem Output and exit codes are logged to .manager\logs\manager-launcher.log.

title Omni AI Manager watchdog
cd /d "%~dp0"
if not exist ".manager\logs" mkdir ".manager\logs"
set "LOG=%~dp0.manager\logs\manager-launcher.log"

set "PYW=%LOCALAPPDATA%\Microsoft\WindowsApps\pythonw.exe"
if not exist "%PYW%" set "PYW="
if not defined PYW for %%P in (pythonw.exe) do set "PYW=%%~$PATH:P"
if not defined PYW (
    echo pythonw.exe was not found. Install Python 3.11 and try again.
    pause
    exit /b 1
)

powershell -NoProfile -Command "if (Get-CimInstance Win32_Process -Filter \"Name like 'python%%'\" | Where-Object { $_.CommandLine -match 'launch\.py' }) { exit 1 }"
if errorlevel 1 (
    echo Omni AI Manager is already running.
    timeout /t 5 >nul
    exit /b 0
)

:run
echo [%date% %time%] Starting Omni AI Manager
echo [%date% %time%] starting Manager>>"%LOG%"
"%PYW%" "%~dp0launch.py" >>"%LOG%" 2>&1
set "CODE=%errorlevel%"
echo [%date% %time%] Manager exited with code %CODE%>>"%LOG%"
if "%CODE%"=="0" (
    echo Manager closed normally.
    exit /b 0
)
echo [%date% %time%] Manager exited unexpectedly ^(code %CODE%^); restarting in 15 seconds...
timeout /t 15 /nobreak >nul
goto run
