@echo off
setlocal DisableDelayedExpansion
set "HERE=%~dp0"
if not exist "%HERE%scripts\run_studio.py" (
  echo DocTology Studio v2 launcher is missing: scripts\run_studio.py
  if not defined CI pause
  exit /b 1
)
set "STUDIO_PYTHON=python"
set "STUDIO_PY_ARGS="
if exist "%HERE%.venv\Scripts\python.exe" (
  set "STUDIO_PYTHON=%HERE%.venv\Scripts\python.exe"
  goto :launch
)
where py >nul 2>nul
if not errorlevel 1 (
  set "STUDIO_PYTHON=py"
  set "STUDIO_PY_ARGS=-3"
)
:launch
rem Open this server even if an older Studio still owns the default port.
rem Keep user arguments last so an explicit --port overrides the automatic port.
"%STUDIO_PYTHON%" %STUDIO_PY_ARGS% "%HERE%scripts\run_studio.py" --root "%HERE%." --port 0 --open %*
set "STUDIO_EXIT=%ERRORLEVEL%"
if not "%STUDIO_EXIT%"=="0" (
  echo [ERROR] Studio exited with code %STUDIO_EXIT%. Check the message above.
  if not defined CI pause
)
exit /b %STUDIO_EXIT%
