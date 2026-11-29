@echo off
rem OpenAlice daily pipeline trigger - thin OS-task shim (D5/D6/D7, 2026-11-25).
rem
rem Contract:
rem   1. Wake the backend (Service Hub + watchdog task) and poll /api/version.
rem   2. POST the FULL five-stage pipeline with trigger=schedule.
rem   3. Poll /pipeline/result until the run finishes and exit with the REAL
rem      outcome, so the Windows task's LastTaskResult is honest.
rem   4. NO silent fallback to run_daily.bat. A dead backend is a visible
rem      failure: log it, leave a .missed marker in analysis-runs/pending for
rem      the backend to reconcile at boot (D5 catchUp), and exit 1.
rem
rem The old fallback (2026-11-12) ran a bare TA batch when the backend was
rem down. That produced seven empty "successful" days with no history, no log
rem and no error on the page. It is deliberately gone; do not re-add it.
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1

set LOG=D:\work\trade\TradingAgents\my_tools\state\daily.log
set BASE=http://127.0.0.1:47331
set HUB=http://127.0.0.1:8787
set BACKEND=%BASE%/api/cockpit/pipeline/run
set RESULTURL=%BASE%/api/cockpit/pipeline/result

rem Runs root mirrors analysisRunRoot(): env override wins, then OPENALICE_HOME,
rem then the migrated D: home. The backend reads the same markers on boot.
set RUNS=%OPENALICE_ANALYSIS_RUNS_DIR%
if "%RUNS%"=="" set RUNS=%OPENALICE_HOME%\data\analysis-runs
if "%RUNS%"=="" set RUNS=D:\work\trade\OpenAlice_home\data\analysis-runs

set SLOT=post
if "%~1"=="--slot" set SLOT=%~2

echo. >> "%LOG%"
echo ===== %DATE% %TIME% pipeline trigger (slot=%SLOT%) ===== >> "%LOG%"

rem --- 1. readiness: wake the backend, then poll (D6=A) ------------------
curl -s -m 15 --noproxy "*" -X POST "%HUB%/api/action" -H "Content-Type: application/json" -d "{\"id\":\"openalice\",\"action\":\"start\"}" >> "%LOG%" 2>&1
schtasks /Run /TN "\OpenAlice\Backend-Watchdog" >> "%LOG%" 2>&1

set READY=0
for /L %%i in (1,1,12) do (
    curl -s -m 5 --noproxy "*" -o NUL -w "%%{http_code}" "%BASE%/api/version" > "%TEMP%\oa_version_code.txt" 2>> "%LOG%"
    set /p VCODE=<%TEMP%\oa_version_code.txt
    if "!VCODE!"=="200" (
        set READY=1
        goto ready
    )
    echo [warn] backend not ready (attempt %%i, http !VCODE!) >> "%LOG%"
    ping -n 11 127.0.0.1 >nul
)
:ready
if "%READY%"=="0" goto unreachable
echo [ok] backend ready >> "%LOG%"

rem --- 2. deliver the five-stage pipeline ------------------------------
curl -s -m 20 --noproxy "*" -X POST "%BACKEND%" -H "Content-Type: application/json" -d "{\"slot\":\"%SLOT%\",\"trigger\":\"schedule\"}" -o "%TEMP%\oa_pipeline_ack.json" -w "%%{http_code}" > "%TEMP%\oa_pipeline_code.txt" 2>> "%LOG%"
set /p CODE=<%TEMP%\oa_pipeline_code.txt
if not "%CODE%"=="200" (
    echo [error] pipeline rejected by backend (http %CODE%) >> "%LOG%"
    type "%TEMP%\oa_pipeline_ack.json" >> "%LOG%" 2>nul
    echo. >> "%LOG%"
    echo ===== %DATE% %TIME% pipeline trigger end (FAILED: rejected) ===== >> "%LOG%"
    endlocal & exit /b 1
)
echo [ok] pipeline accepted by backend >> "%LOG%"
type "%TEMP%\oa_pipeline_ack.json" >> "%LOG%" 2>nul
echo. >> "%LOG%"

rem --- 3. result backfill: poll verdict until terminal (D7) -------------
rem /pipeline/result returns an uppercase quote-free verdict token so a bat
rem can match it with findstr. 360 x 30s = 3h ceiling for the widest batch.
set VERDICT=RUNNING
for /L %%i in (1,1,360) do (
    curl -s -m 10 --noproxy "*" "%RESULTURL%?slot=%SLOT%" -o "%TEMP%\oa_pipeline_result.json" >> "%LOG%" 2>&1
    findstr /C:SUCCESS "%TEMP%\oa_pipeline_result.json" >nul
    if !ERRORLEVEL!==0 (
        set VERDICT=SUCCESS
        goto reported
    )
    findstr /C:FAILED "%TEMP%\oa_pipeline_result.json" >nul
    if !ERRORLEVEL!==0 (
        set VERDICT=FAILED
        goto reported
    )
    ping -n 31 127.0.0.1 >nul
)
:reported

if "%VERDICT%"=="SUCCESS" (
    echo [ok] pipeline finished (verdict SUCCESS) >> "%LOG%"
    echo ===== %DATE% %TIME% pipeline trigger end (SUCCESS) ===== >> "%LOG%"
    endlocal & exit /b 0
)
echo [error] pipeline failed or timed out (verdict %VERDICT%) >> "%LOG%"
echo ===== %DATE% %TIME% pipeline trigger end (FAILED) ===== >> "%LOG%"
endlocal & exit /b 1

rem --- backend never came up: visible failure, NO fallback --------------
:unreachable
echo [error] backend unreachable after readiness polling - NO fallback (D5) >> "%LOG%"
if not exist "%RUNS%\pending" mkdir "%RUNS%\pending" >> "%LOG%" 2>&1
set T=%TIME: =0%
set STAMP=%DATE:~0,4%%DATE:~5,2%%DATE:~8,2%-%T:~0,2%%T:~3,2%%T:~6,2%-%RANDOM%
> "%RUNS%\pending\%STAMP%-%SLOT%.missed" echo backend unreachable after readiness polling - no silent fallback (D5)
echo [error] missed marker written: %STAMP%-%SLOT%.missed >> "%LOG%"
echo ===== %DATE% %TIME% pipeline trigger end (FAILED: backend unreachable) ===== >> "%LOG%"
endlocal & exit /b 1
