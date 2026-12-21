@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "PY=py -3.13"
%PY% -V >nul 2>&1 || set "PY=py -3.12"
%PY% -V >nul 2>&1 || set "PY=python"
%PY% -c "import sys; assert (3,12) <= sys.version_info[:2] <= (3,13) and sys.maxsize > 2**32" || goto :python
%PY% -m venv .venv || goto :fail
.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements.txt || goto :fail
.venv\Scripts\python.exe -B -m unittest discover -s tests || goto :fail
echo Ready. Load the REAPER_*.lua action in REAPER.
if /i not "%~1"=="--no-pause" pause
exit /b 0
:python
echo Please install Python 3.13 or 3.12 for Windows x64 from python.org.
:fail
echo Setup failed. Check the errors above.
if /i not "%~1"=="--no-pause" pause
exit /b 1
