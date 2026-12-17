@echo off
setlocal
set ROOT=%~dp0
set PYTHONPATH=%ROOT%;%PYTHONPATH%
python -m mini_mis.cli %*
