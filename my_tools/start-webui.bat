@echo off
rem ============================================================
rem  TradingAgents WebUI (Streamlit) launcher (project-owned)
rem  URL: http://127.0.0.1:8501
rem  Streamlit runs headless (no auto browser); open the URL
rem  manually or from the dashboard "console" link.
rem ============================================================
setlocal
cd /d "%~dp0.."

set "PY=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [ERROR] venv python not found: %PY%
  exit /b 1
)

set "WEBUI=%~dp0webui.py"
if not exist "%WEBUI%" (
  echo [ERROR] webui.py not found: %WEBUI%
  exit /b 1
)

echo Starting TradingAgents WebUI on http://127.0.0.1:8501
echo Press Ctrl+C to stop.
"%PY%" -m streamlit run "%WEBUI%" --server.port 8501 --server.address 127.0.0.1 --server.headless true
set "RC=%ERRORLEVEL%"
echo [exit] TradingAgents WebUI ended with code %RC%
exit /b %RC%
