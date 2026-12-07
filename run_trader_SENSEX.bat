@echo off
setlocal

cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    set "PYTHON=.venv\Scripts\python.exe"
) else (
    where py >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Python launcher "py" was not found.
        echo Install Python 3.13 or create .venv.
        pause
        exit /b 1
    )
    set "PYTHON=py -3.13"
)

echo ================================================
echo SENSEX Trading Bot
echo ================================================
echo 1. PAPER - mock feed and simulated orders
echo 2. PAPER_END - stop entries and create paper summary
echo 3. LIVE - blocked unless every live guard passes
echo 4. Test Dhan API connection
echo 5. Run full test suite
echo 6. PAPER LIVE DATA - simulated Dhan options; hard cutoff at 15:00 IST
echo 7. Restart PAPER LIVE DATA - force-stop verified runners and resume
echo 8. LIVE READINESS CHECK - read-only validation, no orders placed
echo 9. Validate access token renew for BANKNIFTY, NIFTY ^& SENSEX
echo.

set /p choice="Select mode [1-9]: "

if "%choice%"=="1" goto paper
if "%choice%"=="2" goto paper_end
if "%choice%"=="3" goto live
if "%choice%"=="4" goto test_connection
if "%choice%"=="5" goto tests
if "%choice%"=="6" goto paper_live
if "%choice%"=="7" goto restart_paper_live
if "%choice%"=="8" goto live_readiness
if "%choice%"=="9" goto token_validation

echo [ERROR] Invalid selection.
pause
exit /b 2

:paper
echo.
echo [PAPER] Starting simulated paper trading.
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" main.py --paper
) else (
    py -3.13 main.py --paper
)
goto finish

:paper_end
echo.
echo [PAPER_END] Starting paper wind-down and summary mode.
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" main.py --paper-end
) else (
    py -3.13 main.py --paper-end
)
goto finish

:live
echo.
echo [WARNING] LIVE mode can place real orders.
echo Live execution remains blocked unless .env and runtime guards all pass.
set /p confirm="Type LIVE to confirm: "
if /i not "%confirm%"=="LIVE" (
    echo [SAFE] Live run cancelled.
    goto finish
)

echo.
echo Starting live guard validation...
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" main.py --live
) else (
    py -3.13 main.py --live
)
goto finish

:test_connection
echo.
echo [TEST] Testing Dhan API connection only.
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" main.py --test-connection
) else (
    py -3.13 main.py --test-connection
)
goto finish

:tests
echo.
echo [TEST] Running full test suite.
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" -m pytest -q
) else (
    py -3.13 -m pytest -q
)
goto finish

:paper_live
echo.
echo [PAPER LIVE DATA] Simulated orders only. No real orders are placed.
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" -u "%~dp0paper_live.py"
) else (
    py -3.13 -u "%~dp0paper_live.py"
)
goto finish

:restart_paper_live
echo.
echo [WARNING] This forcibly stops verified paper runners and resumes the saved report.
echo An open simulated position remains in the report for recovery.
set "confirm="
set /p confirm="Type RESTART to continue: "
if /i not "%confirm%"=="RESTART" (
    echo [SAFE] Paper restart cancelled.
    pause
    endlocal & exit /b 0
)
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" -u "%~dp0paper_live.py" --restart
) else (
    py -3.13 -u "%~dp0paper_live.py" --restart
)
goto finish

:live_readiness
echo.
echo [READINESS] Read-only live readiness validation. No orders are placed.
echo Guards are never changed by this check; enabling LIVE is a manual .env step.
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" -u "%~dp0live_readiness.py"
) else (
    py -3.13 -u "%~dp0live_readiness.py"
)
goto finish

:token_validation
echo.
echo [TOKEN] Validate and refresh access tokens; PAPER checks only. No orders are placed.
if "%PYTHON%"==".venv\Scripts\python.exe" (
    "%PYTHON%" -u "F:\Playwright\Finance\Working\dhan-trader-bot\scripts\validate_token.py"
) else (
    py -3.13 -u "F:\Playwright\Finance\Working\dhan-trader-bot\scripts\validate_token.py"
)
goto finish

:finish
echo.
set "EXIT_CODE=%errorlevel%"
echo Process exited with code %EXIT_CODE%.
pause
endlocal & exit /b %EXIT_CODE%
