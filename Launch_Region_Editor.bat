@echo off
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 region_editor.py %*
    goto :done
)
where python >nul 2>nul
if %errorlevel%==0 (
    python region_editor.py %*
    goto :done
)
echo Python 3 was not found on your PC.
echo Install Python 3 from https://www.python.org/downloads/ (check "Add Python to PATH").
pause
:done