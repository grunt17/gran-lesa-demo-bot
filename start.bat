@echo off
setlocal
cd /d "%~dp0"
if not exist ".env" (
  copy /y ".env.example" ".env" >nul
  echo Set BOT_TOKEN and ADMIN_ID or SETUP_CODE in .env.
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  py -3.12 -m venv .venv 2>nul || python -m venv .venv 2>nul || "%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" -m venv .venv || exit /b 1
)
".venv\Scripts\python.exe" -m pip install -r requirements.txt || exit /b 1
set "BOT_MODE=polling"
".venv\Scripts\python.exe" -X utf8 -m bot
exit /b %errorlevel%
