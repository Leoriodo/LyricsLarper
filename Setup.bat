@echo off
setlocal EnableExtensions
chcp 65001 >nul 2>&1
title LyricsLarper Setup
pushd "%~dp0"

echo ========================================================
echo   LyricsLarper - Windows Setup
echo ========================================================
echo.

set "PY_EXE="
set "PY_ARGS="
set "PY_VER="

call :find_python
if defined PY_EXE goto :python_found

echo [!] Python 3.11 - 3.14 was not found on this PC.
echo.
where winget >nul 2>&1
if errorlevel 1 goto :python_manual

choice /C YN /M "Install Python 3.13 automatically via winget?"
if errorlevel 2 goto :python_manual
echo.
echo Installing Python 3.13...
winget install -e --id Python.Python.3.13 --scope user --accept-package-agreements --accept-source-agreements
echo.
call :find_python
if defined PY_EXE goto :python_found
echo [!] Python was installed, but this terminal needs a refresh.
echo     Please close this window and double-click Setup.bat again.
echo.
pause
popd
exit /b 1

:python_manual
echo Please install Python 3.13 from:
echo   https://www.python.org/downloads/
echo.
echo Tip: Check "Add python.exe to PATH" during installation,
echo      then double-click Setup.bat again.
echo.
pause
popd
exit /b 1

:python_found
echo [1/4] Using Python %PY_VER%

if not exist ".venv\Scripts\python.exe" goto :create_venv
".venv\Scripts\python.exe" -c "import sys; raise SystemExit(0 if (3,11)<=sys.version_info[:2]<=(3,14) else 1)" >nul 2>&1
if not errorlevel 1 goto :reuse_venv

echo [2/4] Existing .venv is incompatible or moved - recreating...
rmdir /s /q ".venv" 2>nul

:create_venv
echo [2/4] Creating isolated virtual environment in .venv...
"%PY_EXE%" %PY_ARGS% -m venv .venv
if errorlevel 1 (
    echo.
    echo [ERROR] Failed to create virtual environment.
    pause
    popd
    exit /b 1
)
goto :install_deps

:reuse_venv
echo [2/4] Reusing existing virtual environment in .venv...

:install_deps
echo [3/4] Installing dependencies - first run takes 1-2 minutes...
".venv\Scripts\python.exe" -m pip install --upgrade pip --disable-pip-version-check >nul 2>&1
".venv\Scripts\python.exe" -m pip install -r requirements.txt --disable-pip-version-check
if errorlevel 1 (
    echo.
    echo [ERROR] Failed to install Python dependencies.
    echo         Check your internet connection and try running Setup.bat again.
    pause
    popd
    exit /b 1
)

echo.
echo [4/4] Creating Start Menu and Desktop shortcuts...
".venv\Scripts\python.exe" install_shortcut.py
if errorlevel 1 echo [WARN] Could not create shortcuts automatically. You can still run LyricsLarper from this folder.

echo.
echo ========================================================
echo   LyricsLarper is ready!
echo ========================================================
echo   - Press Ctrl+Alt+S anytime to identify playing audio
echo   - Press Ctrl+Alt+T to toggle Overlay Click-Through
echo   - Open Settings inside the app to enable Windows Startup
echo ========================================================
echo.

choice /C YN /M "Launch LyricsLarper now?"
if errorlevel 2 goto :done

start "" ".venv\Scripts\pythonw.exe" "lyricslarper.pyw"

:done
popd
exit /b 0

REM --------------------------------------------------------
REM Helper: Locate a working Python 3.11 - 3.14 interpreter
REM --------------------------------------------------------
:find_python
for %%V in (3.13 3.12 3.11 3.14) do (
    call :check_py_launcher %%V
    if defined PY_EXE exit /b 0
)

call :check_py_exe "python"
if defined PY_EXE exit /b 0

call :check_py_exe "%LOCALAPPDATA%\Python\bin\python.exe"
if defined PY_EXE exit /b 0

for %%V in (3.13 3.12 3.11 3.14) do (
    call :check_py_exe "%LOCALAPPDATA%\Python\pythoncore-%%V-64\python.exe"
    if defined PY_EXE exit /b 0
)

for %%D in (Python313 Python312 Python311 Python314) do (
    call :check_py_exe "%LOCALAPPDATA%\Programs\Python\%%D\python.exe"
    if defined PY_EXE exit /b 0
)
exit /b 1

:check_py_launcher
py -%1 -c "import sys; raise SystemExit(0 if (3,11)<=sys.version_info[:2]<=(3,14) else 1)" >nul 2>&1
if errorlevel 1 exit /b 1
set "PY_EXE=py"
set "PY_ARGS=-%1"
for /f "tokens=2" %%I in ('py -%1 --version 2^>^&1') do set "PY_VER=%%I"
exit /b 0

:check_py_exe
if not "%~1"=="python" if not exist "%~1" exit /b 1
"%~1" -c "import sys; raise SystemExit(0 if (3,11)<=sys.version_info[:2]<=(3,14) else 1)" >nul 2>&1
if errorlevel 1 exit /b 1
set "PY_EXE=%~1"
set "PY_ARGS="
for /f "tokens=2" %%I in ('"%~1" --version 2^>^&1') do set "PY_VER=%%I"
exit /b 0
