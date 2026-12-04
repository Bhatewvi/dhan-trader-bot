@echo off
setlocal
pushd "%~dp0"
if errorlevel 1 (
    echo ERROR: Unable to open the report project directory.
    pause
    exit /b 1
)

echo Unified BANKNIFTY, NIFTY and SENSEX trade report
echo Output: formatted Excel workbook (.xlsx) and Markdown. No CSV export.
echo Read-only analytics. No trading workers or live orders are started.
echo.
py -3.13 "%~dp0scripts\generate_trade_report.py" %*
set "EXIT_CODE=%errorlevel%"
if not "%EXIT_CODE%"=="0" echo ERROR: Report generation failed. See the message above.

popd
echo.
pause
endlocal & exit /b %EXIT_CODE%
