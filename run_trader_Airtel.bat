@echo off
setlocal
cd /d "%~dp0"
call "%~dp0run_equity_trader.bat" %*
set "EXIT_CODE=%errorlevel%"
endlocal & exit /b %EXIT_CODE%
