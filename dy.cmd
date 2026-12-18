@echo off
setlocal
set "PYTHONUTF8=1"
python -m douyin_cli %*
exit /b %ERRORLEVEL%
