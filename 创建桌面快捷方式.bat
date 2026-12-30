@echo off
chcp 65001 >nul
setlocal
set "PYTHONUTF8=1"
cd /d "%~dp0"

set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" (
    echo [Error] Virtual environment not found:
    echo         %PYTHON_EXE%
    echo.
    echo Please create .venv and install dependencies first:
    echo   python -m venv .venv
    echo   .venv\Scripts\pip install -r requirements.txt
    echo.
    if not defined ANKI_NO_PAUSE pause
    exit /b 1
)

"%PYTHON_EXE%" -m anki_app.shortcut %*
set "EXIT_CODE=%ERRORLEVEL%"
echo.
if not defined ANKI_NO_PAUSE pause
exit /b %EXIT_CODE%
