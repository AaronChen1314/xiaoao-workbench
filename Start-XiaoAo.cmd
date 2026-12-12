@echo off
setlocal
set "XIAOAO_PYTHON=%~dp0runtime\python.exe"
if not exist "%XIAOAO_PYTHON%" (
  echo Bundled Python is missing. Use the packaged Windows ZIP.
  exit /b 1
)
"%XIAOAO_PYTHON%" "%~dp0deploy\windows\launch.py" %*
exit /b %errorlevel%
