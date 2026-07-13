@echo off
setlocal
cd /d "%~dp0"
python "%~dp0codex_migration_tool.py"
if errorlevel 1 pause
