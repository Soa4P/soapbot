@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo Stopping the panel started by start-panel.bat ...

set "found=0"
for /f "tokens=2 delims=," %%p in ('tasklist /fi "imagename eq python.exe" /fo csv /nh 2^>nul') do (
    set "pid=%%~p"
    rem Match inside PowerShell and print a fixed token (audit S-DEP-26). The old
    rem version echoed the process command line into cmd, so a line containing & or |
    rem became a second command -- executed by whoever clicked this file.
    for /f "tokens=*" %%c in ('powershell -NoProfile -Command "$p=Get-CimInstance Win32_Process -Filter \"ProcessId=!pid!\"; if ($p -and $p.CommandLine -match 'soapbot\.cli') { 'match' }" 2^>nul') do (
        if "%%c"=="match" (
            taskkill /pid !pid! /f >nul 2>nul
            echo   stopped pid !pid!
            set "found=1"
        )
    )
)

if "!found!"=="0" (
    echo   nothing was running. If a window titled "soapbot panel" is still open,
    echo   close it by hand - it is holding port 6185.
) else (
    echo   done.
)
timeout /t 5 >nul
