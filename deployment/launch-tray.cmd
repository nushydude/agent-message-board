@echo off
setlocal DisableDelayedExpansion
rem Launch the Agent Message Board Windows System Tray host without a console window.
set "AMB_RELEASE="
if not exist "%~dp0current.txt" goto missing
for /f "delims=" %%R in ('findstr /r /x "[A-Za-z0-9][A-Za-z0-9_-]*" "%~dp0current.txt"') do set "AMB_RELEASE=%%R"
if not defined AMB_RELEASE goto missing
if not exist "%~dp0releases\%AMB_RELEASE%\venv\Scripts\pythonw.exe" goto missing
start "" "%~dp0releases\%AMB_RELEASE%\venv\Scripts\pythonw.exe" -I -B "%~dp0releases\%AMB_RELEASE%\runtime.py" tray --config "%~dp0config\board.json" --db "%~dp0state\board.sqlite3" --host 127.0.0.1 --port 18765 %*
exit /b 0
:missing
echo No valid Agent Message Board release is selected. 1>&2
exit /b 2
