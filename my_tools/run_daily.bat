@echo off
rem Daily portfolio analysis (stage 1 entry). Profile / scope / concurrency
rem defaults live in my_tools\state\schedule.json (written by the OpenAlice
rem cockpit scheduler) - do NOT hardcode them here. Extra args are passed
rem through and override the config, e.g.
rem   run_daily.bat --only NVDA,QBTS --no-commit --profile quick
rem Analysis date is resolved in US/Eastern terms - never hardcode it here.
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1
set PYTHONIOENCODING=utf-8
rem 2026-12-15: timed-out single-ticker runs must resume from the last
rem completed LangGraph node instead of redoing the whole ticker. The flag
rem only changes checkpointing (excluded from the run signature), so a
rem resume under the same ticker/date picks up where the killed run stopped.
set TRADINGAGENTS_CHECKPOINT_ENABLED=1
rem 2026-12-15: a single-ticker run must settle only that ticker's pending
rem memory decisions. The Memory Log node otherwise reflects the whole
rem watchlist in parallel with the analysts, which is what fanned out the
rem 14:17 ALNY run's empty-prompt reflection calls.
set TRADINGAGENTS_MEMORY_SETTLE_SCOPE=ticker
cd /d D:\work\trade\TradingAgents
if not exist my_tools\state mkdir my_tools\state

set LOG=my_tools\state\daily.log
echo. >> "%LOG%"
echo ===== %DATE% %TIME% start ===== >> "%LOG%"

rem Preflight: the akshare sidecar (:47995) is the market/news data source.
rem Without it every analyst reports data gaps, so try to bring it up first.
curl -s -m 4 --noproxy "*" -o nul "http://127.0.0.1:47995/health"
if errorlevel 1 (
    echo [warn] sidecar :47995 not responding, asking Service Hub to start it >> "%LOG%"
    curl -s -m 20 --noproxy "*" -X POST "http://127.0.0.1:8787/api/action" -H "Content-Type: application/json" -d "{\"id\":\"akshare\",\"action\":\"start\"}" >> "%LOG%" 2>&1
    echo. >> "%LOG%"
    rem cold start takes 10-20s (akshare import is slow); give it 30s
    ping -n 31 127.0.0.1 >nul
    curl -s -m 4 --noproxy "*" -o nul "http://127.0.0.1:47995/health"
    if errorlevel 1 (
        echo [error] sidecar still down - running anyway, expect data gaps >> "%LOG%"
    ) else (
        echo [ok] sidecar is up >> "%LOG%"
    )
)

.venv\Scripts\python.exe -u my_tools\portfolio_run.py --resume %* >> "%LOG%" 2>&1
set RC=!ERRORLEVEL!
echo ===== %DATE% %TIME% end (exit=!RC!) ===== >> "%LOG%"
endlocal & exit /b %RC%
