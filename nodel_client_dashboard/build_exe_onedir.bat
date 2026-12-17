@echo off
REM Build the dashboard into a Windows GUI application (PyInstaller onedir).
REM Outputs: dist_onedir\<app folder>\ (exe + _internal) and packages\node_client_dashboard-VERSION.zip
REM
REM onedir notes:
REM   - The exe no longer unpacks itself into %TEMP%\_MEIxxxx on every start,
REM     which avoids the onefile bootloader error "Could not create temporary directory".
REM   - Distribute the WHOLE app folder (exe + _internal), never the exe alone.
REM
REM Keep this file ASCII-only with CRLF line endings (same rules as build_exe.bat).
setlocal
cd /d %~dp0

if not exist .venv (
    echo Creating virtual environment...
    python -m venv .venv
)
call .venv\Scripts\activate.bat

echo Installing dependencies...
pip install -q -r requirements.txt
pip install -q "pyinstaller>=6.0"

REM Stamp first: _build_info.py must exist before PyInstaller analysis to get frozen in.
echo Stamping build version ...
set "APPVER="
for /f "usebackq delims=" %%v in (`python build_version.py stamp`) do set "APPVER=%%v"
if not defined APPVER (
    echo Failed to stamp build version.
    exit /b 1
)
echo   Version: %APPVER%

echo Building onedir ...
pyinstaller --noconfirm --clean dashboard_onedir.spec --distpath dist_onedir --workpath work_onedir
if errorlevel 1 (
    echo Build failed.
    exit /b 1
)

set "OUT=dist_onedir"

REM The COLLECT folder and exe have non-ASCII names; locate them instead of hardcoding.
set "APP_DIR="
for /d %%d in ("%OUT%\*") do if not defined APP_DIR set "APP_DIR=%%d"
if not defined APP_DIR (
    echo Build failed: output folder not found under %OUT%.
    exit /b 1
)

set "EXE="
for %%f in ("%APP_DIR%\*.exe") do if not defined EXE set "EXE=%%f"
if not defined EXE (
    echo Build failed: exe not found in %APP_DIR%.
    exit /b 1
)

python build_version.py write "%APP_DIR%"
if errorlevel 1 (
    echo Failed to write version.txt
    exit /b 1
)

REM Distribution zip. Runtime data stays out (see build_package.py).
echo Packaging distribution zip ...
set "PKG="
for /f "usebackq tokens=1 delims=|" %%p in (`python build_package.py "%APP_DIR%" "packages"`) do set "PKG=%%p"
if not defined PKG (
    echo Packaging failed.
    exit /b 1
)

echo.
echo Build successful.
echo   App dir:    %APP_DIR%
echo   Executable: %EXE%
echo   Version:    %APPVER%
echo   Package:    %PKG%
echo.
echo Remember: ship the whole app folder (exe + _internal), not just the exe.
echo.

endlocal
