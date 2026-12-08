# Windows GUI MCP User Guide (v2.5.0)

> **English** | [简体中文](USER_GUIDE_zh.md) · Back to [README](../README.md)

Reference documentation covering installation, multi-client setup, the optional Chrome/Edge browser extension, status overlays and interruption controls, core capabilities, local maintenance, and security boundaries.

---

## Contents

1. [Quick Start](#1-quick-start)
2. [Multi-Client Configuration & `SKILL.md` Sync](#2-multi-client-configuration--skillmd-sync)
3. [Optional Chrome / Edge Browser Extension](#3-optional-chrome--edge-browser-extension)
4. [Status Pills, System Tray & Interruption Controls](#4-status-pills-system-tray--interruption-controls)
5. [Core Capabilities](#5-core-capabilities)
6. [Verification & Local Maintenance](#6-verification--local-maintenance)
7. [Troubleshooting & Security Boundaries](#7-troubleshooting--security-boundaries)

---

## 1. Quick Start

### Requirements
- **OS**: Windows 10 / 11 (x64 or ARM64)
- **Python**: 3.10+ on `PATH` (`python --version`)
- **Dependencies**: `mcp<2` and `Pillow` only (no GPU, OpenCV, NumPy, Playwright, Node, or third-party Office packages)

### Runtime Modes

| Mode | Intended Use | Tray Icon & Logon Auto-Start | Elevated Windows | UAC Prompt |
| :--- | :--- | :---: | :---: | :---: |
| **Elevated Persistent Daemon (Default)** | Full desktop control including Task Manager, installers, and elevated utilities | Yes | Yes | Once at install |
| **Standard Persistent Daemon (`-Standard`)** | Standard desktop and Office automation without elevation | Yes | No | None |
| **Stdio-Only (`-StdioOnly` / `uvx`)** | Per-client on-demand process without a background daemon | No | No | None |

> In elevated mode, launching everyday applications (`gui_window_action(action="launch")`) and attaching to standard-integrity Office windows automatically drop privileges to `Medium Integrity` via the desktop shell token.

### Option 1: Repository Clone + Setup Script (Recommended)

```powershell
git clone https://github.com/ruol1/windows-gui-mcp.git "$env:USERPROFILE\windows-gui-mcp"
cd "$env:USERPROFILE\windows-gui-mcp"

# Install Python deps, download & SHA-256 verify agent-desktop.exe, register daemon, and configure detected MCP clients
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -AllClients
```

Common switches:
- `-Standard`: register a non-elevated persistent daemon (no UAC prompt)
- `-StdioOnly`: install dependencies and binary only, without a background daemon
- `-DryRun`: print planned actions without modifying files

### Option 2: Direct Execution via `uvx`

Requires `uv` (`uvx`). On first launch, `agent-desktop.exe` v1.3.1 is downloaded and SHA-256 verified automatically into `%LOCALAPPDATA%\windows-gui-mcp\bin`:

```json
{
  "mcpServers": {
    "windows-gui": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/ruol1/windows-gui-mcp.git",
        "windows-gui-mcp",
        "--transport",
        "stdio"
      ]
    }
  }
}
```

### Option 3: Antigravity Plugin CLI

```powershell
agy plugin install https://github.com/ruol1/windows-gui-mcp
cd "$env:USERPROFILE\.gemini\config\plugins\windows-gui"
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

---

## 2. Multi-Client Configuration & `SKILL.md` Sync

`scripts/setup.ps1` discovers installed MCP clients, registers the server entry, and syncs `skills/windows-gui/SKILL.md`:

| Client | MCP Configuration Path | `SKILL.md` Target Path |
| :--- | :--- | :--- |
| **Antigravity** | `%USERPROFILE%\.gemini\config\mcp_config.json` | `%USERPROFILE%\.gemini\config\skills\windows-gui\SKILL.md` |
| **Codex** | `%USERPROFILE%\.codex\config.toml` | `%USERPROFILE%\.codex\skills\windows-gui\SKILL.md` |
| **Claude Desktop / Code** | `%APPDATA%\Claude\claude_desktop_config.json` | `%USERPROFILE%\.claude\skills\windows-gui\SKILL.md` |
| **Cursor** | `%USERPROFILE%\.cursor\mcp.json` | `%USERPROFILE%\.cursor\skills\windows-gui\SKILL.md` |
| **Windsurf** | `%USERPROFILE%\.codeium\windsurf\mcp_config.json` | `%USERPROFILE%\.codeium\windsurf\skills\windows-gui\SKILL.md` |

### Common Commands

```powershell
# Preview changes without modifying any files
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -AllClients -DryRun

# Update selected clients and SKILL.md only (skips pip, binary download, and daemon install)
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ClientsOnly -Clients antigravity,codex

# Configure MCP entries without copying SKILL.md
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ClientsOnly -AllClients -SkipSkill

# Verify dependencies, binary presence, and run self-test
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Repair

# Full uninstall (removes daemon, windows-gui client entries, and synced SKILL.md copies)
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Uninstall -AllClients

# Remove a single client entry while keeping the background daemon
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Uninstall -ClientsOnly -Clients antigravity
```

> **Non-Destructive Updates**: Before modifying any existing config file, `setup.ps1` creates a timestamped backup (e.g., `config.toml.bak.20261209-012751`) and merges only the `windows-gui` entry, preserving all other configured MCP servers. If Antigravity already has the plugin installed under `plugins\windows-gui`, duplicate global `SKILL.md` creation is skipped automatically.

---

## 3. Optional Chrome / Edge Browser Extension

All core desktop features operate out of the box without any browser extension. Installing the bundled Manifest V3 extension enables background tab inspection and DOM interaction on everyday Chrome/Edge instances without restarting with `--remote-debugging-port`.

### Setup
1. Open `chrome://extensions` (or `edge://extensions`) and enable **Developer mode**.
2. Click **Load unpacked** and select `<repo>\extensions\browser-bridge`.
3. Copy the daemon's 48-character Bearer token to the clipboard:
   ```powershell
   (Get-Content "<repo>\http_token.txt" -Raw).Trim() | Set-Clipboard
   ```
4. Open the extension popup:
   - Check **`Enable`**;
   - Keep `Local MCP Daemon URL` set to `http://127.0.0.1:18765`;
   - Paste the token into **`Bearer Token`**;
   - Click **`Save & Connect`**.

### Status & Runtime Behavior
- **Green `ON` badge**: connected to the local HTTP daemon (use **`Test`** to confirm live status and tab count).
- **Red `!` badge**: local daemon unreachable or Bearer token mismatch.
- **Fallback**: disabling `Enable` or uninstalling the extension returns `gui_browser_cdp` to CDP / UIA / OCR fallback in `<0.1 ms`.
- **Discarded Tab Auto-Wake**: tabs discarded by Chrome Memory Saver (`discarded: true`) are reloaded silently in the background before script injection without switching tabs or stealing focus.
- **Loopback Isolation**: `/ext/*` endpoints accept only `127.0.0.1`, valid Bearer tokens, and `chrome-extension://` / `extension://` origins; web `Origin` headers receive `403`, and query strings are stripped in overview responses.

---

## 4. Status Pills, System Tray & Interruption Controls

All overlay windows use Win32 `WDA_EXCLUDEFROMCAPTURE` and `WS_EX_TRANSPARENT | WS_EX_NOACTIVATE`: visible to the user, click-through, and completely invisible to `BitBlt` / `PrintWindow` captures, OCR, and template matching.

![HUD Status Pill Legend (Chinese & English)](images/hud_pills_legend.png)

### 1. Status Pill Reference

| Pill Appearance | Trigger | Edge Aura & Desktop Lease | Lifecycle |
| :--- | :--- | :---: | :--- |
| **Pearl dot · `AI Controlling \| <task> \| [Esc] Stop`** | Physical mouse, keyboard, or foreground window automation | Warm-gold edge aura + exclusive FIFO Desktop Lease + armed `Esc` hook | Fades ~2.2 s after one-shot calls; persists across multi-turn sessions until `end_task` |
| **Cyan dot · `AI working in Chrome \| Hands-free`** | Background browser extension/CDP mutations (`Edge` for Edge) | None (no edge aura, no Desktop Lease, no keyboard hook) | `0.25 s` fade-in → `3.25 s` hold → `0.80 s` fade-out; sliding 30 s per-app cooldown notifies once per continuous workflow |
| **Cyan dot · `AI editing Excel / Word / PowerPoint \| Hands-free`** | Native COM writes on **open visible** Office windows | None (no edge aura, no Desktop Lease, no keyboard hook) | Same 4.3 s one-shot toast (silent writes on closed disk files emit no popup) |
| **Amber dot · `AI Control Off \| [Ctrl+Alt+R] Enable`** | Physical `Esc`, mouse override, or manual tray disable | Brief amber edge hint | Physical `Esc`/mouse resets after 6 s; manual pause persists until resumed |
| **Emerald dot · `AI Control On`** | Control resumed via hotkey, tray, or `gui_control(action="resume")` | Brief emerald edge hint | Fades out after ~1.5 s |

### 2. Interruption & Takeover Controls
- **Hardware `Esc` Interrupt**: low-level keyboard hook checks `LLKHF_INJECTED == 0` to ignore synthetic inputs, aborts active waits/batches/scripts/drags in `<1 ms`, and releases held modifier keys.
- **Cancel Modes**: `esc` (single press, default), `double_esc` (600 ms window for IME/Vim workflows), or `off`, persisted via tray menu or `gui_control(action="configure")`.
- **Mouse Override**: optional `mouse_override` aborts control if physical pointer travel exceeds the configured threshold (default 180 px).
- **Cursor Motion**: physical clicks use a 200 ms ease-out glide + 200 ms interruptible hover settle + 30 fps click ripple by default.

### 3. System Tray (Persistent HTTP Mode)
- **Icon States**: full color indicates active readiness; desaturated with an amber dot indicates AI control is manually disabled.
- **Context Menu**: toggle AI control, toggle mouse override, select stop mode (`Single Esc` / `Double Esc` / `None`), open redacted `audit.jsonl`, or exit the daemon.
- **Relaunch**: restart anytime via the **Windows GUI MCP** Start Menu shortcut.

---

## 5. Core Capabilities

1. **Native Windows Office COM Channel (`gui_office` / `gui.office.*`)**
   - Reads, writes, formats, replaces text, and manages slides on open (including unsaved) or closed Excel, Word, and PowerPoint files via native COM with zero third-party Office packages.
   - Executes silently without focus stealing, clipboard modification, or Desktop Lease contention. Edits on open windows remain unsaved for review; silent writes on closed `file_path` files auto-save and release COM cleanly.
2. **Stateful Sandboxed `gui_script` & Tolerant `gui_batch`**
   - `gui_script` runs per-session persistent Python inside a restricted sandbox supporting conditionals, pagination loops, coordinate math, and local filtering with `timeout_s`, `max_actions`, and `<10 ms` `Esc` abort.
   - `gui_batch` chains 1–25 declarative steps with `on_error="continue"`, `$prev` coordinate/ref chaining, and native `ocr_click` / `wait_ocr_click`.
3. **External Zero-Occlusion Ruler & Zoom-and-Refine (`gui_screenshot` / `gui_annotate`)**
   - `grid=True` places 4-edge coordinate scales outside the image frame (0 UI pixels occluded, exact 1:1 physical screen coordinates including negative multi-monitor offsets).
   - `gui_screenshot(center=[x, y])` captures 2×–4× zoomed crops in ~15–30 ms via Win32 GDI `BitBlt`; `gui_annotate` applies true-IoU deduplication and adaptive `D1/D2` dense-cluster zooming.
4. **Multi-Session Desktop Lease & Dual-Slot Focus Return**
   - Read-only tools execute concurrently via worker threads; mutating calls queue FIFO per `session_id` and return structured `DESKTOP_BUSY` on wait timeout.
   - `suspend_task` releases the lease during long external waits or manual sign-in, tracks physical user window switches without polling, and returns focus cleanly on `end_task` (respecting minimized windows and yielding if physical input occurred within 800 ms).
5. **Cross-Stack Perception & OS Controls (`gui_system` / `gui_clipboard`)**
   - Supports WinUI, UWP/Store, Tauri/WebView2, heavy Electron, self-drawn Qt (e.g., WeChat 4.x), and HTML5 `<canvas>`, plus Core Audio volume, WMI brightness, virtual desktops, keep-awake, headless WinRT notifications, and lossless multi-format clipboard (`text`, `PNG`/`CF_DIB`, files, `CF_HTML`, `CF_RTF`).

---

## 6. Verification & Local Maintenance

### Verification Checklist
1. Confirm the **Windows GUI MCP** tray icon is active (persistent HTTP mode).
2. Confirm **`windows-gui`** is connected in the MCP client with **29 tools** registered.
3. Run `gui_doctor` or `gui_list_windows(include_context=True)` and confirm `Passed: true`, display metrics, detected Office suites, and `BrowserExtension` status.

### Applying Local Code Changes

| Modified Component | Required Action |
| :--- | :--- |
| Helper modules & PowerShell scripts (`gui_overlay.py`, `win_office.py`, `gui_script.py`, `gui_assist.py`, `win_worker.ps1`, etc.) | Call `gui_recover(reload_scope=True)` to hot-reload modules and recycle workers without restarting the daemon |
| Server entrypoint (`mcp_server.py`) | Exit via tray menu and relaunch from Start Menu (or run `Stop-ScheduledTask -TaskName AntigravityWindowsGuiMcp; Start-ScheduledTask -TaskName AntigravityWindowsGuiMcp` in elevated PowerShell); refresh client MCP list if tool schemas changed |
| Browser extension (`extensions/browser-bridge/`) | Click the reload icon on the extension card in `chrome://extensions` |
| Playbook (`skills/windows-gui/SKILL.md`) | Run `powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ClientsOnly -AllClients` |

---

## 7. Troubleshooting & Security Boundaries

- **`windows-gui` is not listed under Antigravity "Plugins" after running `setup.ps1 -Clients antigravity`**
  - `setup.ps1` registers a global MCP server (`~/.gemini/config/mcp_config.json`) and global skill (`~/.gemini/config/skills/windows-gui/SKILL.md`). Inspect **Customizations → MCP Servers** and **Skills** instead.
- **`agent-desktop.exe` missing or quarantined**
  - Re-download and SHA-256 verify via `.\scripts\setup.ps1 -ForceDownload`, and allowlist `skills\windows-gui\bin\agent-desktop.exe` or `%LOCALAPPDATA%\windows-gui-mcp\bin\agent-desktop.exe` if quarantined by antivirus software.
- **Browser extension shows red `!` badge**
  - Verify the persistent HTTP daemon is listening on `127.0.0.1:18765` and that the popup Bearer token matches `http_token.txt`.
- **Security & HITL Boundaries**
  - HTTP and extension endpoints bind strictly to `127.0.0.1` with a 48-character random Bearer token; state directories undergo 2-step NTFS DACL hardening.
  - Bundled `SKILL.md` rules forbid bypassing Windows UAC Secure Desktop prompts, CAPTCHAs, 2FA/login flows, or payment confirmations.
  - Mutating actions are logged to `<state_dir>/audit.jsonl` (1 MB rotation) with typed text, passwords, clipboard payloads, and URL query strings automatically redacted.
