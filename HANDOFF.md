# Codex Desktop Windows Recent Conversations Patch

This repo contains a small Windows patcher for Codex Desktop when project
conversation history disappears from the sidebar because the app only loads a
limited global recent-conversation window.

It does not include Codex binaries, ASAR files, SQLite databases, JSONL
transcripts, or any user-specific data.

## Problem

Codex Desktop project groups are built from a global recent-conversations cache.
When a project's threads fall outside that cache window, the project can show no
chats even though the sessions still exist in the local Codex data store.

Typical symptoms:

- Some projects show incomplete or empty chat history.
- Opening or updating one project makes another project's conversations vanish.
- The session files and local SQLite rows still exist.
- Pinging/resuming old sessions temporarily brings them back by moving them into
  the global recent window.

## Root Cause

There are three relevant layers:

1. Renderer recent-window request:
   `webview/assets/app-server-manager-signals-*.js` originally requests a small
   recent thread page.

2. App-server page cap:
   Codex app-server clamps `thread/list` page size to `THREAD_LIST_MAX_LIMIT =
   100`, so simply requesting a huge `limit` from the renderer still returns only
   one page.

3. Electron ASAR integrity fuse:
   Store builds enable `EnableEmbeddedAsarIntegrityValidation`, so changing
   `app.asar` requires flipping that fuse on the copied executable. Otherwise
   the app exits immediately at startup.

The practical fix is to patch a user-writable copy of the Store app so the
renderer auto-paginates `thread/list` until it has loaded enough recent
conversations.

## What The Patcher Does

The PowerShell entrypoint copies the Microsoft Store Codex app into:

```text
%LOCALAPPDATA%\OpenAI\CodexDesktopPatched
```

Then it applies three patches to the copied app only:

- `patch_codex_asar_recent_window.py`
  Bumps renderer `limit:50` patterns to `limit:1000`.

- `patch_codex_electron_fuse.py`
  Flips Electron fuse index 4, `EnableEmbeddedAsarIntegrityValidation`, from
  enabled to removed on the copied `Codex.exe`.

- `patch_codex_asar_autopaginate.py`
  Rewrites `refetchThreadList` to call `thread/list` in `limit:100` pages until
  `nextCursor` is exhausted or a safety cap of `2000` conversations is reached.

The original Store install under `C:\Program Files\WindowsApps` is not modified.

## Daily Workflow

Run:

```powershell
powershell -ExecutionPolicy Bypass -File .\patch-codex-desktop-recent-window.ps1 -Launch
```

Or double-click:

```text
Repatch-Codex.cmd
```

The script refreshes a `Codex Patched` shortcut on the Desktop and Start Menu.
After Microsoft Store updates Codex Desktop, run the patcher again.

## Verify

Run the auto-pagination patcher against the copied app:

```powershell
python .\patch_codex_asar_autopaginate.py --app-dir "%LOCALAPPDATA%\OpenAI\CodexDesktopPatched\<OpenAI.Codex_package>\app"
```

Expected result after a successful patch:

```json
{
  "status": "already_patched",
  "marker": "__cap=2000"
}
```

## Rollback

To stop using the patched copy, open the normal Codex Desktop app from Start
Menu.

To remove the patched copy entirely:

```powershell
Remove-Item -Recurse -Force "$env:LOCALAPPDATA\OpenAI\CodexDesktopPatched"
```

The Store app remains untouched.

## Notes

- This is a packaged-app patch for users blocked by the recent conversation
  window. Prefer an upstream Codex fix when available.
- Do not run this against `C:\Program Files\WindowsApps`.
- Backups are created next to the patched copied files before mutation.
