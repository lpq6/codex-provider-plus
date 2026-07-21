# Codex Provider Plus

Reusable local provider switcher and relay for Codex on Windows.

Codex Provider Plus provides:

- A local admin UI for storing and switching custom provider slots.
- A local Responses API relay for Chat Completions/OpenAI-compatible upstreams.
- Optional Codex Desktop launch with native model-list injection.
- Safe install behavior that preserves your existing `profiles.json`.

## Layout

```text
bin/                                Windows launchers
scripts/                            PowerShell launchers
provider-plus/relay.py              Admin UI and local relay
provider-plus/profiles.example.json Example profile file with fake keys only
install.ps1                         Installer for %USERPROFILE%\.codex
```

## Quick Start

Run directly from the cloned repository:

```powershell
.\bin\codex-provider-plus.cmd
```

This starts only the admin UI and relay. It does not close or relaunch Codex Desktop.

Run with Codex Desktop native model-list injection:

```powershell
.\bin\codex-provider-plus-codex.cmd
```

The native-injection launcher validates the installed Store package first, then closes and relaunches Codex Desktop with CDP enabled. Use it when custom models must appear in the native model picker.

Default endpoints:

- Admin UI: `http://127.0.0.1:17856/`
- Relay API: `http://127.0.0.1:17857/v1`
- Runtime data: `%USERPROFILE%\.codex\provider-plus\profiles.json`

## Install

Install launchers and relay code into `%USERPROFILE%\.codex`:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

Then launch from anywhere:

```powershell
%USERPROFILE%\.codex\codex-provider-plus.cmd
%USERPROFILE%\.codex\codex-provider-plus-codex.cmd
```

The installer backs up existing launcher/code files and does not overwrite `provider-plus\profiles.json`.

## Self Tests

Safe self-test without launching Codex or writing your real Codex config/state:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\codex-provider-plus-codex.ps1 -SelfTest -AdminPort 17858 -RelayPort 17859 -NoBrowser
```

Live injection test without changing your real selected model/config:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\codex-provider-plus-codex.ps1 -LiveInjectTest -AdminPort 17858 -RelayPort 17859 -DebugPort 19230 -NoBrowser
```

## Profile Data

`profiles.json` can contain real API keys and is intentionally ignored by git. Use `provider-plus/profiles.example.json` as a template.

Set `CODEX_PROVIDER_PLUS_CODEX_HOME` to point the relay at a non-default Codex home, or `CODEX_PROVIDER_PLUS_APP_DIR` to point only the Provider Plus state directory elsewhere.

For Chat Completions slots, Codex is configured with `wire_api = "responses"` and points at the local relay. The relay converts Codex `/v1/responses` requests to upstream `/v1/chat/completions`, then converts the upstream response or SSE stream back to Responses API events.

## Requirements

- Windows
- PowerShell
- Python 3.10+
- Codex Desktop or Codex CLI configured under `%USERPROFILE%\.codex`
