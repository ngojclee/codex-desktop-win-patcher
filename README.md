# Codex Desktop Windows Patcher

[![License](https://img.shields.io/badge/license-MIT-10a37f?style=flat-square)](./LICENSE) [![Platform](https://img.shields.io/badge/platform-Windows-0078d4?style=flat-square)](#use)

Patch a user-writable copy of Codex Desktop on Windows so project sidebar
conversation history is not limited by the global recent-conversation window.

This repo ships patch scripts only. It does not include OpenAI/Codex binaries,
ASAR files, local databases, or transcripts.

## Use

Requirements:

- Windows
- Codex Desktop installed from Microsoft Store
- PowerShell
- Python 3 on `PATH`

Run from this repo:

```powershell
powershell -ExecutionPolicy Bypass -File .\patch-codex-desktop-recent-window.ps1 -Launch
```

Or run:

```text
Repatch-Codex.cmd
```

The patcher copies the Store app into:

```text
%LOCALAPPDATA%\OpenAI\CodexDesktopPatched
```

It patches that copy only, creates a `Codex Patched` shortcut, and can launch the
patched app. The Store app under `C:\Program Files\WindowsApps` is not modified.

## Why

Some Codex Desktop builds derive project sidebar history from a limited global
recent-conversations cache. If a project's sessions are outside that window, the
project can look empty even though the sessions still exist locally.

The patch:

- bumps the renderer recent-window patterns,
- disables Electron ASAR integrity validation on the copied executable,
- rewrites the renderer recent-thread refresh to auto-paginate `thread/list`
  in pages of 100 up to a safety cap of 2000.

More details are in [HANDOFF.md](./HANDOFF.md).

## After Store Updates

Run `Repatch-Codex.cmd` again. It refreshes the copied app from the current
Microsoft Store package and reapplies the patches.

## Rollback

Open the normal Codex Desktop app from Start Menu, or delete:

```powershell
Remove-Item -Recurse -Force "$env:LOCALAPPDATA\OpenAI\CodexDesktopPatched"
```

## Safety

- Do not patch `C:\Program Files\WindowsApps` directly.
- Do not commit copied app files, `.asar`, `.exe`, `.sqlite`, `.jsonl`, or local
  Codex data.
- Treat this as a temporary workaround until Codex Desktop loads project-scoped
  history upstream.

## License

Licensed under the [MIT License](./LICENSE).
