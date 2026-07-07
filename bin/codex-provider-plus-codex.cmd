@echo off
setlocal
title Codex Provider Plus + Native UI

set "SCRIPT=%~dp0..\scripts\codex-provider-plus-codex.ps1"
if not exist "%SCRIPT%" set "SCRIPT=%~dp0codex-provider-plus-codex.ps1"
if not exist "%SCRIPT%" set "SCRIPT=%USERPROFILE%\.codex\codex-provider-plus-codex.ps1"

powershell -NoExit -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT%" %*
