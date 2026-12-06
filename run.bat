@echo off
setlocal
set "ROOT=%~dp0"
if exist "%ROOT%.venv\Scripts\pythonw.exe" (
    start "" "%ROOT%.venv\Scripts\pythonw.exe" -m aether_dl.main %*
    exit /b 0
)
if exist "%ROOT%.venv\Scripts\python.exe" (
    "%ROOT%.venv\Scripts\python.exe" -m aether_dl.main %*
    exit /b %ERRORLEVEL%
)
where py >nul 2>nul
if %ERRORLEVEL%==0 (
    py -3 -m aether_dl.main %*
    exit /b %ERRORLEVEL%
)
python -m aether_dl.main %*
exit /b %ERRORLEVEL%
