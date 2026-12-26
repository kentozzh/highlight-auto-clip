@echo off
setlocal
pushd "%~dp0..\.." || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo Install the project into .venv first. See README-zh.md. 1>&2
    popd
    exit /b 1
)
".venv\Scripts\python.exe" -m clipper.cli %*
set "hac_exit=%errorlevel%"
popd
exit /b %hac_exit%
