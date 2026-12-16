# Windows GUI MCP User Guide (v2.6.4)

> **English** | [简体中文](USER_GUIDE_zh.md) · Back to [README](../README.md)

`windows-gui-mcp` gives MCP-compatible AI clients reliable control over the Windows desktop. This guide explains installation, multi-client setup, the optional browser extension, status pills and emergency stop controls, key features, and troubleshooting.

---

## Contents

1. [Quick Start](#1-quick-start)
2. [Connecting Multiple AI Clients](#2-connecting-multiple-ai-clients)
3. [Browser Extension (Operate Chrome / Edge in the Background)](#3-browser-extension-operate-chrome--edge-in-the-background)
4. [Status Pills, System Tray & Emergency Stop](#4-status-pills-system-tray--emergency-stop)
5. [Key Features](#5-key-features)
6. [Verifying Installation & Maintenance](#6-verifying-installation--maintenance)
7. [FAQ & Safety Boundaries](#7-faq--safety-boundaries)

---

## 1. Quick Start

### Requirements
- Windows 10 or Windows 11
- Python 3.10 or newer (`python --version` works in PowerShell)

### Choosing a Runtime Mode

| Mode | Best For | System Tray & Auto-Start | Can Operate Admin Windows | Permission Prompt at Install |
| :--- | :--- | :---: | :---: | :---: |
| **Elevated Background Service (Default)** | Full desktop control, including Task Manager and elevated installers | Yes | Yes | Once |
| **Standard Background Service (`-Standard`)** | Everyday desktop and Office tasks without admin elevation | Yes | No | None |
| **On-Demand Mode (`-StdioOnly` / `uvx`)** | Starts and stops with a single AI client; no background service | No | No | None |

> Even in elevated mode, everyday apps launched by the AI (Chrome, Office, WeChat, etc.) open with normal user permissions so drag-and-drop and user profiles work normally.

### Option 1: Clone & One-Command Setup (Recommended)

```powershell
git clone https://github.com/ruol1/windows-gui-mcp.git "$env:USERPROFILE\windows-gui-mcp"
cd "$env:USERPROFILE\windows-gui-mcp"

# Installs dependencies, downloads & verifies the desktop driver, registers the service, and configures detected AI clients
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -AllClients
```

Optional switches:
- `-Standard`: install without admin elevation (no permission prompt)
- `-StdioOnly`: skip the background service
- `-DryRun`: preview planned changes without modifying any files

### Option 2: Direct Run with `uvx` (No Clone Needed)

If `uv` is installed, add this entry directly to your MCP client config. Required driver files are downloaded and verified automatically on first run:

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

## 2. Connecting Multiple AI Clients

The setup script automatically detects up to 5 popular AI clients, adds the MCP server entry, and copies the bundled usage instructions (`SKILL.md`) so each client uses the desktop tools properly:

| Client | Configuration File |
| :--- | :--- |
| **Antigravity** | `%USERPROFILE%\.gemini\config\mcp_config.json` |
| **Codex** | `%USERPROFILE%\.codex\config.toml` |
| **Claude Desktop / Code** | `%APPDATA%\Claude\claude_desktop_config.json` |
| **Cursor** | `%USERPROFILE%\.cursor\mcp.json` |
| **Windsurf** | `%USERPROFILE%\.codeium\windsurf\mcp_config.json` |

### Common Commands

```powershell
# Preview changes without editing files
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -AllClients -DryRun

# Configure only selected clients (when the background service is already installed)
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ClientsOnly -Clients antigravity,codex

# Check and repair dependencies or driver files
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Repair

# Uninstall service and remove entries from all clients
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Uninstall -AllClients

# Remove from one client only while keeping the background service
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Uninstall -ClientsOnly -Clients antigravity
```

> Before changing any existing config file, the script saves a timestamped backup in the same folder and leaves all other MCP servers untouched. **Restart the AI client** after configuration to load the tools.

---

## 3. Browser Extension (Operate Chrome / Edge in the Background)

### What It Enables
Without the extension, the AI can still operate browsers via screen recognition and mouse clicks, which brings the browser to the front.

**With this optional extension installed, you do not need to close or restart your logged-in Chrome or Edge:**
- **Read web pages in the background**: list open tabs and read text or links from background tabs even when the browser is minimized or behind other windows.
- **Click, fill forms, and upload files silently**: open or close tabs, navigate to URLs, fill inputs, choose dropdowns or dates, upload local files, and click buttons in the background without bringing the browser forward or moving your mouse.
- **Wake sleeping or hidden tabs automatically**: if Chrome's Memory Saver put an idle tab to sleep, or if an occluded background tab stops rendering behind another full-screen window, the extension can wake it silently in the background without switching your active window (Chrome may briefly display its built-in debugging bar while awake and removes it automatically once idle or finished).
- **Easy to turn off**: disabling or removing the extension seamlessly falls back to standard desktop control with no errors.

### Working with multiple pages

Use `gui_browser_cdp(action="list_tabs")` to find a connected tab. Reuse its `tab_id` or use `new_tab` for another page. If the browser is missing, check the extension connection or the CDP port. For direct CDP, keep one dedicated data directory separate from your everyday profile. Creating a fresh `--user-data-dir` on every retry repeats first-run setup.

When `gui_window_action` launches Chrome, Chromium or Edge directly with an uninitialized data directory, it allows one such attempt per Windows user per 60 seconds. On `BROWSER_PROFILE_LAUNCH_BLOCKED`, stop the current operation. Do not retry or call `gui_recover`. On the next task, connect to the existing browser. This limit does not affect normal tabs, initialized profiles, or programs launched outside the MCP.

### Setup Steps
1. Open `chrome://extensions` (or `edge://extensions`) and turn on **Developer mode**.
2. Click **Load unpacked** and select `<project-folder>\extensions\browser-bridge`.
3. Copy your local access token to the clipboard in PowerShell:
   ```powershell
   (Get-Content "<project-folder>\http_token.txt" -Raw).Trim() | Set-Clipboard
   ```
4. Click the extension icon in your browser toolbar:
   - Check **`Enable`** in the top right;
   - Leave the URL as `http://127.0.0.1:18765`;
   - Paste the token into **`Bearer Token`**;
   - Click **`Save & Connect`**.

### Toolbar Badge Meaning
- **Green `ON`**: connected to the local service (click **`Test`** to verify and see your open tab count).
- **Red `!`**: cannot reach the local service (check that the tray service is running or re-paste the token).
- **Blank**: extension toggle is off.

---

## 4. Status Pills, System Tray & Emergency Stop

All on-screen indicators (top pill, screen edge glow, and click ripples) are visible to you but completely invisible to screenshots and screen recognition, and they never block your mouse clicks.

![HUD Status Pill Legend (Chinese & English)](images/hud_pills_legend.png)

### 1. What Each Top Pill Means

| Pill Style | When It Appears | Moves Mouse / Takes Focus | Duration |
| :--- | :--- | :---: | :--- |
| **White dot · `AI Controlling \| <task> \| [Esc] Stop`** | The AI is physically operating your mouse, keyboard, or switching windows | Yes (soft warm-gold edge glow) | Fades ~2 s after a single action; stays visible across multi-step tasks until finished |
| **Blue dot · `Background · Chrome \| <task> \| Hands-free`** | The AI is opening, navigating, clicking, or filling pages in Chrome in the background (shows `Edge` for Edge) | No (no edge glow, mouse stays free) | Smoothly appears and fades out (~4 s total); shown once per continuous workflow without flashing |
| **Blue dot · `AI editing Excel / Word / PowerPoint \| Hands-free`** | The AI is editing an **already-open** Office document in the background | No (no edge glow, mouse stays free) | Same 4 s one-time notice (silent edits on closed disk files show no popup) |
| **Amber dot · `AI Control Off \| [Ctrl+Alt+R] Enable`** | You pressed `Esc`, moved the mouse to take over, or paused via the tray | Stopped | `Esc`/mouse takeover auto-resets after 6 s; manual tray pause stays off until re-enabled |
| **Green dot · `AI Control On`** | AI control was just re-enabled | Ready | Fades out after ~1.5 s |

### 2. Stopping and Taking Over
- **Press `Esc` (default)**: immediately stops any active click, typing, drag, or script and releases held modifier keys. Keys sent by the AI itself will never trigger a false stop.
- **Double `Esc` mode**: available in the tray menu for users who frequently press `Esc` in editors or input methods (requires two presses within 0.6 s).
- **Mouse Takeover (optional, off by default)**: when enabled in the tray menu, moving your physical mouse noticeably immediately hands control back to you.
- **Visible Pointer Glide**: before physical clicks, the pointer glides smoothly with a brief pause and click ripple so you can see where it will click and press `Esc` at any time.

### 3. System Tray Icon (Background Service Mode)
- **Color icon**: service is running and AI control is enabled.
- **Gray icon with amber dot**: AI control is manually paused.
- **Right-click menu**: enable/disable AI control, toggle mouse takeover, choose stop mode (`Single Esc` / `Double Esc` / `None`), open the local action log, or exit the service.
- After exiting, restart anytime from **Start Menu → Windows GUI MCP**.

---

## 5. Key Features

You do not need to memorize tool names—just describe what you want in plain language:

1. **Background Excel / Word / PowerPoint Editing**
   - Reads and updates already-open (including unsaved) or closed Office files directly in the background without stealing window focus or overwriting your clipboard. Supports bulk cell values and formulas, formatting, Word find/replace and tables, and PowerPoint slide text/notes/creation.
   - Changes to already-open windows remain unsaved until you review and save them.
   - *Example*: *"Read my open Excel budget sheet, add a SUM formula for column C at the bottom, bold the header with a light blue fill, and leave it unsaved for me to review."*

2. **Background Browser Automation (With Optional Extension)**
   - Inspects open tabs, reads background pages, fills forms, and clicks buttons without restarting your browser or pulling it to the front.
   - *Example*: *"Without switching my window, read the documentation tab currently open in Chrome and summarize it."*

3. **Accurate Clicking on Small Icons & Custom Apps**
   - Uses an external coordinate ruler frame that never covers UI elements, and zooms tightly around small unlabeled icons before clicking.

4. **Multi-Step Loops & Conditional Flows**
   - Handles repetitive scrolling, filtering, and unexpected popups locally in a single run instead of slow step-by-step round trips.

5. **Multi-Window Coordination & Polite Focus Return**
   - When multiple AI windows (e.g., Antigravity and Codex) run at the same time, read-only checks do not block each other and physical mouse actions queue cleanly without fighting over the cursor.
   - During long waits (installers or manual sign-in), the AI yields the desktop and tracks your window switches so focus returns politely when the task finishes—never interrupting while you are typing.

6. **App Launching, System Controls & Lossless Clipboard**
   - Launches desktop and Microsoft Store apps by English or Chinese name, controls system volume, display brightness, virtual desktops, keep-awake, and notifications, and restores your original clipboard contents (including images and rich text) after pasting.

---

## 6. Verifying Installation & Maintenance

### Quick Verification
1. Check that the **Windows GUI MCP** tray icon is running (background service mode).
2. Restart your AI client and confirm **`windows-gui`** is connected (29 tools).
3. Ask the AI: *"Check desktop status and list my open windows using windows-gui, without moving my mouse."* Seeing your display resolution, open window list, Office apps, and browser extension status confirms everything works.

### Applying Updates Locally
- **General code updates**: ask the AI to run a self-recovery reload; the background service reloads helper modules without a restart.
- **Main server changes**: right-click the tray icon → **Exit Background Service**, then reopen **Windows GUI MCP** from the Start Menu (refresh/restart the MCP client if tools were added or removed).
- **Browser extension updates**: click the reload button on the extension card in `chrome://extensions`.
- **Instruction updates (`SKILL.md`)**: run `powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ClientsOnly -AllClients`.

---

## 7. FAQ & Safety Boundaries

- **Why isn't it listed under "Plugins" in Antigravity after running `setup.ps1 -Clients antigravity`?**
  The setup script registers it as a global MCP server and global skill—check **Customizations → MCP Servers** and **Customizations → Skills** for `windows-gui`.
- **Driver missing or blocked by antivirus?**
  Run `powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ForceDownload` to re-download and verify the driver, and allowlist `skills\windows-gui\bin\agent-desktop.exe` (or `%LOCALAPPDATA%\windows-gui-mcp\bin\agent-desktop.exe`) if quarantined.
- **Browser extension badge stays red (`!`)?**
  Make sure the tray background service is running, then re-copy the token from `http_token.txt` into the extension popup and click **Save & Connect**.
- **Why does the AI pause on UAC prompts, CAPTCHAs, logins, or payment pages?**
  For account and system safety, the AI is strictly instructed never to bypass Windows UAC prompts, CAPTCHAs, sign-in/2FA flows, or payment confirmations; it pauses for you to complete those steps manually.
- **How do I review what the AI did?**
  Right-click the tray icon → **View Action Audit Log**. Typed text, passwords, clipboard contents, and URL parameters are automatically redacted, and the service listens strictly on your local computer only.
