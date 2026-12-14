@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "STUDIO_BUILD_EXIT=1"
set "PYTHONHOME="
set "PYTHONPATH="
set "VIRTUAL_ENV="
set "CHECK=import sys,sysconfig; sys.exit(sys.version_info[:2] != (3,12) or sysconfig.get_platform() != 'win-amd64')"

python -I -c "%CHECK%" >nul 2>&1
if not errorlevel 1 goto :python
py -3.12 -I -c "%CHECK%" >nul 2>&1
if not errorlevel 1 goto :launcher
echo [ERROR] Install Python 3.12 for Windows x64 and enable Python Launcher or PATH.
goto :done

:python
python -I packaging\build_windows.py %*
set "STUDIO_BUILD_EXIT=%ERRORLEVEL%"
goto :done

:launcher
py -3.12 -I packaging\build_windows.py %*
set "STUDIO_BUILD_EXIT=%ERRORLEVEL%"

:done
popd
if not "%STUDIO_BUILD_EXIT%"=="0" echo [ERROR] Studio build failed. See the first error above.
if "%~1"=="" if not defined CI pause
exit /b %STUDIO_BUILD_EXIT%
