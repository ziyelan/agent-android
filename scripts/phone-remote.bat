@echo off
setlocal
set "PYTHONUTF8=1"
if not defined AGENT_ANDROID_PYTHON set "AGENT_ANDROID_PYTHON=python"
"%AGENT_ANDROID_PYTHON%" -m agent_android.phone_remote_cli %*
exit /b %ERRORLEVEL%
