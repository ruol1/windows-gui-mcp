# Windows GUI MCP User Guide (v2.5.0)

> **English** | [简体中文](USER_GUIDE_zh.md) · Back to [README](../README.md)

A practical guide covering **Quick Start, Multi-Client Setup (`SKILL.md` sync), Optional Chrome/Edge Extension, Desktop HUD Pills / Tray / Emergency Stop, Core Workflows, Maintenance, and FAQ**.

---

## Table of Contents

1. [Quick Start (3 Install Paths)](#1-quick-start-3-install-paths)
2. [Multi-Client Auto-Configuration & `SKILL.md` Sync](#2-multi-client-auto-configuration--skillmd-sync)
3. [Optional Chrome / Edge Browser Extension (Zero-Restart)](#3-optional-chrome--edge-browser-extension-zero-restart)
4. [HUD Pills, Screen Glow, System Tray & Emergency Stop](#4-hud-pills-screen-glow-system-tray--emergency-stop)
5. [Core Workflows at a Glance](#5-core-workflows-at-a-glance)
6. [Verification & Day-to-Day Maintenance](#6-verification--day-to-day-maintenance)
7. [FAQ & Safety Boundaries](#7-faq--safety-boundaries)

---

## 1. Quick Start (3 Install Paths)

### Prerequisites
- **OS**: Windows 10 / 11 (x64 or ARM64)
- **Python**: 3.10+ on `PATH` (`python --version`)
- **Minimal Dependencies**: only `mcp<2` and `Pillow` (zero GPU, OpenCV, NumPy, Playwright, Node, or third-party Office packages)

### Choosing a Runtime Mode

| Mode | Best For | Tray Icon & Auto-Start | Elevated Admin Windows | UAC Prompts |
| :--- | :--- | :---: | :---: | :---: |
| **Elevated Persistent Daemon (Default)** | Daily power users (Task Manager, installers, admin utilities) | Yes | Yes | 1 at install |
| **Standard Persistent Daemon (`-Standard`)** | Everyday desktop/Office work without UAC elevation | Yes | Skipped | 0 |
| **Stdio-Only (`-StdioOnly` / `uvx`)** | Quick single-client trials without a background daemon | No | Skipped | 0 |

> Note: Even in **Elevated** mode, everyday apps launched by the AI (Chrome, Office, WeChat, UWP) are started via the desktop shell token at **Medium Integrity**, avoiding drag-and-drop or profile quirks.

### Option 1 — Clone + One-Command Setup (Recommended)

```powershell
git clone https://github.com/ruol1/windows-gui-mcp.git "$env:USERPROFILE\windows-gui-mcp"
cd "$env:USERPROFILE\windows-gui-mcp"

# Installs deps, downloads & SHA-256 verifies agent-desktop.exe, registers daemon, and configures detected MCP clients
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -AllClients
```

Add `-Standard` (no UAC), `-StdioOnly` (no daemon), or `-DryRun` (preview changes without writing files).

### Option 2 — Zero-Setup `uvx` CLI

Automatically downloads and SHA-256 verifies `agent-desktop.exe` into `%LOCALAPPDATA%\windows-gui-mcp\bin` on first run:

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

### Option 3 — Antigravity Plugin CLI

```powershell
agy plugin install https://github.com/ruol1/windows-gui-mcp
cd "$env:USERPROFILE\.gemini\config\plugins\windows-gui"
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

---

## 2. Multi-Client Auto-Configuration & `SKILL.md` Sync

`scripts/setup.ps1` auto-discovers, timestamp-backups (`.bak.<timestamp>`), and non-destructively configures **5 MCP clients** alongside their `SKILL.md` playbook:

| Client | MCP Config Path | Installed `SKILL.md` Path |
| :--- | :--- | :--- |
| **Antigravity** | `%USERPROFILE%\.gemini\config\mcp_config.json` | `%USERPROFILE%\.gemini\config\skills\windows-gui\SKILL.md` |
| **Codex** | `%USERPROFILE%\.codex\config.toml` | `%USERPROFILE%\.codex\skills\windows-gui\SKILL.md` |
| **Claude Desktop / Code** | `%APPDATA%\Claude\claude_desktop_config.json` | `%USERPROFILE%\.claude\skills\windows-gui\SKILL.md` |
| **Cursor** | `%USERPROFILE%\.cursor\mcp.json` | `%USERPROFILE%\.cursor\skills\windows-gui\SKILL.md` |
| **Windsurf** | `%USERPROFILE%\.codeium\windsurf\mcp_config.json` | `%USERPROFILE%\.codeium\windsurf\skills\windows-gui\SKILL.md` |

```powershell
# Preview without touching files
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -AllClients -DryRun

# Configure only Antigravity & Codex (use -ClientsOnly if daemon is already installed: 1s, zero UAC)
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ClientsOnly -Clients antigravity,codex

# Health check & repair
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Repair

# Clean uninstall (removes daemon, client entries & SKILL.md while preserving all other MCP servers)
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Uninstall -AllClients
```

---

## 3. Optional Chrome / Edge Browser Extension (Zero-Restart)

Everything works out of the box without any extension. Loading the optional zero-build Manifest V3 extension unlocks silent background tab control on your everyday logged-in Chrome/Edge **without restarting with `--remote-debugging-port`**:

1. Open `chrome://extensions` (or `edge://extensions`) and enable **Developer mode**.
2. Click **Load unpacked** and select `<repo>\extensions\browser-bridge`.
3. Copy your local 48-char Bearer token to the clipboard:
   ```powershell
   (Get-Content "<repo>\http_token.txt" -Raw).Trim() | Set-Clipboard
   ```
4. Click the extension toolbar icon, check **Enable**, keep `http://127.0.0.1:18765`, paste the token into **Bearer Token**, and click **Save & Connect**.

**Status & Behavior:**
- **Green `ON` badge**: connected to the local daemon (click **Test** to confirm live tab count).
- **Red `!` badge**: local HTTP daemon not running or token mismatch.
- **Uncheck `Enable`**: disconnects immediately; `gui_browser_cdp` transparently falls back to CDP / UIA / OCR in `<0.1 ms`.
- **Memory-Saver sleeping tabs**: discarded background tabs are automatically reloaded and woken silently in the background before reading/clicking (0 focus steal).
- **Security**: strictly loopback-only (`127.0.0.1`), Bearer-authenticated, rejects all web `Origin` headers with `403`, and strips URL query parameters in global overview responses.

---

## 4. HUD Pills, Screen Glow, System Tray & Emergency Stop

All visual overlays use Win32 **`WDA_EXCLUDEFROMCAPTURE`** + click-through flags: **100% visible to your eyes, 100% invisible to screenshots, OCR, and template matching**.

![HUD Status Pill Legend (Chinese & English)](images/hud_pills_legend.png)

### Pill States Explained

| Pill Style | When It Appears | Edge Glow / Mouse Lock | Timing & Auto-Dismiss |
| :--- | :--- | :---: | :--- |
| **Pearl dot · `AI Controlling \| <task> \| [Esc] Stop`** | Physical mouse/keyboard control or active window switching | Warm-gold edge aura + FIFO Desktop Lease + Esc hook | Hides ~2.2 s after one-shot ops; stays steady across multi-turn sessions until `end_task` |
| **Cyan dot · `AI working in Chrome \| Hands-free`** | Background browser extension/CDP mutations (`Edge` for Edge) | None (no glow, no mouse lock, no focus steal) | **0.25 s fade-in → 3.25 s hold → 0.80 s fade-out**; sliding 30 s per-app cooldown shows strictly **once** per workflow |
| **Cyan dot · `AI editing Excel / Word / PowerPoint \| Hands-free`** | Background COM edits on **already-open visible** Office windows | None (no glow, no mouse lock, no focus steal) | Same 4.3 s one-shot toast (silent edits on closed disk files show **0** popups) |
| **Amber dot · `AI Control Off \| [Ctrl+Alt+R] Enable`** | Physical `Esc`, mouse takeover, or manual tray pause | Brief amber hint | Physical `Esc`/mouse resets after 6 s; manual pause stays locked until `Ctrl+Alt+R` or tray resume |
| **Emerald dot · `AI Control On`** | Right after resuming AI control | Brief emerald hint | Fades out after ~1.5 s |

### Emergency Stop & System Tray
- **Single `Esc` (default)** or **Double `Esc`** (600 ms window for heavy IME/Vim users): aborts active scripts, batches, drags, and waits in `<1 ms`, releases held modifier keys, and ignores AI-injected keys.
- **Physical Mouse Takeover** (optional, toggle in tray): moving your physical mouse >180 px stops AI control immediately.
- **System Tray Icon** (persistent daemon mode): color = ready, desaturated + amber dot = AI control disabled. Right-click to toggle control, switch `Esc` mode, open redacted `audit.jsonl`, or exit (relaunch anytime from **Start Menu → Windows GUI MCP**).

---

## 5. Core Workflows at a Glance

- **Native Office Background COM (`gui_office`)**: Read, write, format, replace text, and add slides on open (even unsaved!) or closed Excel/Word/PowerPoint files with 0 focus steal and 0 clipboard touch.
- **Stateful Sandboxed Python (`gui_script`)**: Run `if/else` popup branches, `for`/`while` pagination loops, coordinate math, and local data filtering in one turn with persistent cross-turn variables and `<10 ms` `Esc` abort.
- **External Zero-Occlusion Ruler & Center Zoom (`gui_screenshot`, `gui_annotate`)**: 4-edge outer dark frame covers **0 UI pixels**; `center=[x, y]` zooms tiny unlabeled icons in ~15–30 ms; `gui_annotate` groups crowded 2D icon grids into `D1/D2` clusters that auto-uncluster on zoom.
- **Multi-Session Desktop Lease & Dual-Slot Focus Return**: Read-only tools run concurrently; mutating sessions queue politely on a FIFO Desktop Lease; `suspend_task` yields during long external waits/logins and tracks real user window switches so focus returns politely without colliding with typing.

---

## 6. Verification & Day-to-Day Maintenance

### Quick 3-Step Verification
1. Confirm the **Windows GUI MCP** tray icon is visible (persistent daemon mode).
2. Confirm **`windows-gui`** is connected in your client (**29 tools**).
3. Ask the AI: *"Use windows-gui to run a desktop health check and list open windows without moving my mouse."* Expect `Passed: true`, live display geometry, Office suites, and browser extension status.

### Applying Code Changes Locally
- **Helper modules (`gui_overlay.py`, `win_office.py`, `gui_script.py`, `win_worker.ps1`, etc.)**: Ask the AI to run `gui_recover` — hot-reloads in-place with **no daemon restart**.
- **Main entrypoint (`mcp_server.py`)**: Right-click tray icon → **Exit Background Service** → relaunch **Windows GUI MCP** from Start Menu (or run `Stop-ScheduledTask -TaskName AntigravityWindowsGuiMcp; Start-ScheduledTask -TaskName AntigravityWindowsGuiMcp` in elevated PowerShell).
- **Browser extension (`extensions/browser-bridge/`)**: Click the reload icon `↻` on the card in `chrome://extensions`.
- **`SKILL.md` updates**: Run `powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ClientsOnly -AllClients`.

---

## 7. FAQ & Safety Boundaries

- **Why doesn't `windows-gui` appear under Antigravity "Plugins" after running `setup.ps1 -Clients antigravity`?**
  `setup.ps1` registers it as a **global MCP server + global Skill** (`~/.gemini/config/mcp_config.json` + `~/.gemini/config/skills/windows-gui/SKILL.md`), so check **Customizations → MCP Servers** and **Customizations → Skills** instead.
- **`agent-desktop.exe` missing or flagged by antivirus?**
  Re-fetch with SHA-256 verification via `.\scripts\setup.ps1 -ForceDownload`, and allowlist `skills\windows-gui\bin\agent-desktop.exe` (or `%LOCALAPPDATA%\windows-gui-mcp\bin\agent-desktop.exe`) if quarantined.
- **Hard Human-in-the-Loop (HITL) Walls**: Bundled agent instructions strictly prohibit bypassing Windows UAC Secure Desktop prompts, CAPTCHAs, account login/2FA, or payment confirmations — pausing cleanly for human takeover.
- **Privacy-Redacted Audit Log**: Right-click the tray icon → **View Action Audit Log** (`audit.jsonl`). Raw typed text, passwords, clipboard contents, and URL query strings are never stored.
