@echo off
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    set "PYTHON=.venv\Scripts\python.exe"
) else (
    where py >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Python launcher "py" was not found.
        exit /b 1
    )
    set "PYTHON=py -3.13"
)

echo ================================================
echo NSE CASH EQUITY RUNNER - BHARTIARTL / RELIANCE
echo ================================================
echo 1. PAPER with DhanHQ v2 live feed (default)
echo 2. PAPER with synthetic feed (no Dhan connection)
echo 3. Check configuration only
echo 4. Guarded LIVE (requires all existing safety flags)
echo 5. Run test suite
echo.
set /p choice="Select mode [1-5]: "

if "%choice%"=="1" goto paper
if "%choice%"=="2" goto mock
if "%choice%"=="3" goto check
if "%choice%"=="4" goto live_confirm
if "%choice%"=="5" goto tests

echo [ERROR] Invalid selection.
exit /b 2

:paper
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" -u equity_trader.py
) else (
    py -3.13 -u equity_trader.py
)
goto finish

:mock
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" -u equity_trader.py --mock-feed
) else (
    py -3.13 -u equity_trader.py --mock-feed
)
goto finish

:check
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" -u equity_trader.py --check
) else (
    py -3.13 -u equity_trader.py --check
)
goto finish

:live_confirm
set "confirm="
set /p confirm="Type LIVE to request guarded real orders: "
if /i not "%confirm%"=="LIVE" (
    echo [SAFE] Live run cancelled.
    goto finish
)
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" -u equity_trader.py --live
) else (
    py -3.13 -u equity_trader.py --live
)
goto finish

:tests
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" -m pytest -q
) else (
    py -3.13 -m pytest -q
)
goto finish

:finish
set "EXIT_CODE=%errorlevel%"
echo.
echo Process exited with code %EXIT_CODE%.
pause
endlocal & exit /b %EXIT_CODE%
