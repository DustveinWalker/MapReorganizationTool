@echo off
setlocal

:run
set "PYTHON_EXE=C:\Users\33883\AppData\Local\Programs\Python\Python39\python.exe"
set "PYTHON_SCRIPT=%~dp0randomize_road_signs.py"

if not exist "%PYTHON_EXE%" (
    set "PYTHON_EXE=C:\Users\33883\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
)

if not exist "%PYTHON_EXE%" (
    echo Python was not found. Update PYTHON_EXE in this BAT file.
    goto :finish
)

if not exist "%PYTHON_SCRIPT%" (
    echo Python script was not found:
    echo %PYTHON_SCRIPT%
    goto :finish
)

"%PYTHON_EXE%" "%PYTHON_SCRIPT%" %*
set "EXIT_CODE=%ERRORLEVEL%"

echo.
if "%EXIT_CODE%"=="0" (
    echo Completed successfully.
) else (
    echo Failed with exit code %EXIT_CODE%.
)

:finish
echo.
echo Press ENTER to retry, or any other key to exit.
powershell.exe -NoProfile -Command "$key = [Console]::ReadKey($true); if ($key.Key -eq [ConsoleKey]::Enter) { exit 0 } else { exit 1 }"
if errorlevel 1 goto :exit
echo.
goto :run

:exit
endlocal
exit /b
