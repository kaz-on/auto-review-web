@echo off
rem Review the current local branch with codex, using the same instructions as
rem auto-review-web. Run it inside the repository to review. Usage: local-review --help
rem Runs the Python script next to this file (standard library only, no venv needed).
setlocal
where py >nul 2>nul
if %errorlevel% equ 0 (
  py -3 "%~dp0local-review" %*
) else (
  python "%~dp0local-review" %*
)
exit /b %errorlevel%
