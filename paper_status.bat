@echo off
setlocal
set "PAPER_STATUS_ROOT=%~dp0"

echo Checking PAPER LIVE DATA processes for this workspace...
powershell.exe -NoProfile -NonInteractive -Command ^
 "$ErrorActionPreference='Stop'; try {" ^
 "  $path = [IO.Path]::GetFullPath((Join-Path $env:PAPER_STATUS_ROOT 'paper_live.py'));" ^
 "  $escaped = [regex]::Escape($path); $q = [char]34;" ^
 "  $pattern = '^\s*(?:' + $q + '[^' + $q + ']*[\\/](?:python\d*|py)\.exe' + $q + '|[^\s' + $q + ']*(?:python\d*|py)\.exe)\s+(?:-3(?:\.\d+)?\s+)?(?:-u\s+)?(?:' + $q + $escaped + $q + '|' + $escaped + ')(?=$|\s)';" ^
 "  $processes = @(Get-CimInstance Win32_Process -Filter 'Name LIKE ''python%%.exe'' OR Name = ''py.exe''');" ^
 "  $runners = @($processes | Where-Object { $_.CommandLine -and $_.CommandLine -match $pattern });" ^
 "  if ($runners.Count) {" ^
 "    $runners | Select-Object @{Name='Status';Expression={'Running'}},ProcessId,Name,CreationDate | Format-Table -AutoSize" ^
 "  } else {" ^
 "    $unverified = @($processes | Where-Object { -not $_.CommandLine -or $_.CommandLine -match '(?i)(paper_live\.py|-m\s+paper_live)' });" ^
 "    if ($unverified.Count) { Write-Output 'Status: UNKNOWN - a Python process or paper runner could not be verified for this workspace.' }" ^
 "    else { Write-Output 'Status: NotRunning' }" ^
 "  }" ^
 "} catch { [Console]::Error.WriteLine('Unable to inspect paper processes: ' + $_.Exception.Message); exit 1 }"
set "EXIT_CODE=%errorlevel%"
echo.
pause
endlocal & exit /b %EXIT_CODE%
