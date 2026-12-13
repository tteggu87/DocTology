@echo off
setlocal DisableDelayedExpansion
set "HERE=%~dp0"
if not exist "%HERE%scripts\run_studio.py" (
  echo DocTology Studio v2 launcher is missing: scripts\run_studio.py
  pause
  exit /b 1
)
if exist "%HERE%.venv\Scripts\python.exe" (
  "%HERE%.venv\Scripts\python.exe" "%HERE%scripts\run_studio.py" --root "%HERE%." --open %*
  goto :done
)
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 "%HERE%scripts\run_studio.py" --root "%HERE%." --open %*
  goto :done
)
python "%HERE%scripts\run_studio.py" --root "%HERE%." --open %*
:done
exit /b %errorlevel%
