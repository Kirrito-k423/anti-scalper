@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
if exist ".venv\Scripts\python.exe" goto installed
py -3.12 -V >nul 2>&1
if errorlevel 1 goto python_path
py -3.12 install_local.py
goto check_install
:python_path
python install_local.py
goto check_install
:installed
".venv\Scripts\python.exe" install_local.py
:check_install
if errorlevel 1 goto failed
".venv\Scripts\python.exe" run_local.py
if errorlevel 1 goto failed
popd
exit /b 0
:failed
echo Check RUN.md for the required Python, Git and Node.js versions.
pause
popd
exit /b 1
