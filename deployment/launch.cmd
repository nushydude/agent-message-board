@echo off
setlocal DisableDelayedExpansion
rem Ignore inherited selector values; read only a validated release ID.
set "AMB_RELEASE="
if not exist "%~dp0current.txt" goto missing
for /f "delims=" %%R in ('findstr /r /x "[A-Za-z0-9][A-Za-z0-9_-]*" "%~dp0current.txt"') do set "AMB_RELEASE=%%R"
if not defined AMB_RELEASE goto missing
if not exist "%~dp0releases\%AMB_RELEASE%\venv\Scripts\python.exe" goto missing
"%~dp0releases\%AMB_RELEASE%\venv\Scripts\python.exe" -I -B "%~dp0releases\%AMB_RELEASE%\runtime.py" %*
exit /b %errorlevel%
:missing
echo No valid Agent Message Board release is selected. 1>&2
exit /b 2
