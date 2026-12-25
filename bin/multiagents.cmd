@echo off
setlocal
set "probe=import sys; sys.exit(sys.version_info < (3, 9))"
for %%I in (py.exe) do set "launcher=%%~$PATH:I"
if defined launcher (
    "%launcher%" -3 -c "%probe%" >nul 2>&1 && goto use_py
)
for %%I in (python.exe) do set "launcher=%%~$PATH:I"
if defined launcher (
    "%launcher%" -c "%probe%" >nul 2>&1 && goto use_python
)
echo multiagents: Python 3.9 or newer is needed. 1>&2
exit /b 1
:use_py
"%launcher%" -3 "%~dp0..\multiagents" %*
exit /b %errorlevel%
:use_python
"%launcher%" "%~dp0..\multiagents" %*
exit /b %errorlevel%
