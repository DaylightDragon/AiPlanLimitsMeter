@echo off
rem Launch OpenCode Limits Meter from this checkout on Windows.
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
python -m opencode_limits_meter %*
