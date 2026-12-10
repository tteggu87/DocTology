@echo off
setlocal DisableDelayedExpansion
set "HERE=%~dp0"
if not exist "%HERE%scripts\run_studio.py" (
  echo DocTology Studio v2 launcher is missing: scripts\run_studio.py
  pause
  exit /b 1
)
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 "%HERE%scripts\run_studio.py" --root "%HERE%." --open %*
  exit /b %errorlevel%
)
python "%HERE%scripts\run_studio.py" --root "%HERE%." --open %*
exit /b %errorlevel%
