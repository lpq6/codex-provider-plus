@echo off
setlocal
title Codex Provider Plus

set "SCRIPT=%~dp0..\scripts\codex-provider-plus.ps1"
if not exist "%SCRIPT%" set "SCRIPT=%~dp0codex-provider-plus.ps1"
if not exist "%SCRIPT%" set "SCRIPT=%USERPROFILE%\.codex\codex-provider-plus.ps1"

powershell -NoExit -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT%" %*
