<div align="center">
  <img src="assets/logo.png" alt="Windows GUI Automation Plugin Logo" width="108" />
  <h1>Windows GUI Automation (MCP Plugin)</h1>
  <p>
    <strong>29-Tool Hybrid Windows Desktop Automation Engine for Antigravity &amp; MCP Clients</strong><br />
    Multi-Session Lease · External Zero-Occlusion Ruler &amp; Center Zoom · Sandboxed <code>gui_script</code> · Native Office COM (Excel/Word/PPT) · Optional Zero-Restart Chrome/Edge Extension · <code>uvx</code> &amp; Multi-Client Setup
  </p>
  <p>
    <strong>English</strong> | <a href="README_zh.md">简体中文</a> · <a href="docs/USER_GUIDE.md">User Guide</a> | <a href="docs/USER_GUIDE_zh.md">使用指南</a>
  </p>
  <p>
    <a href="https://github.com/ruol1/windows-gui-mcp/actions/workflows/ci.yml"><img src="https://github.com/ruol1/windows-gui-mcp/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
    <a href="https://github.com/ruol1/windows-gui-mcp/releases"><img src="https://img.shields.io/badge/version-2.6.4-2563EB?style=flat-square" alt="Version 2.6.4" /></a>
    <img src="https://img.shields.io/badge/MCP%20Tools-29-059669?style=flat-square" alt="29 MCP Tools" />
    <img src="https://img.shields.io/badge/platform-Windows%2010%2F11-0078D6?style=flat-square" alt="Windows 10/11" />
    <img src="https://img.shields.io/badge/deps-Python%203.10%2B%20%7C%20Pillow%20%7C%20mcp%3C2-4F46E5?style=flat-square" alt="Minimal Dependencies" />
    <img src="https://img.shields.io/badge/license-MIT-64748B?style=flat-square" alt="MIT License" />
  </p>
</div>

---

**`windows-gui`** is a production-grade [Antigravity](https://antigravity.google) plugin and standalone MCP server that gives AI agents fast, reliable, semantic-first control over **the entire Windows desktop** — from standard WinUI/UWP/Tauri/Electron apps, native Microsoft Office (Excel/Word/PowerPoint via background COM), and everyday Chrome/Edge tabs (via optional zero-restart MV3 extension or CDP), to zero-UIA self-drawn apps (e.g. WeChat 4.x Qt5, HTML5 `<canvas>`), Windows 11 OS controls, rich clipboards, and (optionally) elevated Administrator windows.

All **29 MCP tools** run with **zero GPU, zero OpenCV, zero NumPy, zero Playwright, zero Node, and zero third-party Office packages** — only Python stdlib, `Pillow`, `mcp>=1.22,<2`, native Win32/WinRT/COM APIs, and the upstream Rust CLI [`vercel-labs/agent-desktop`](https://github.com/vercel-labs/agent-desktop) (downloaded and SHA-256 verified automatically by `uvx windows-gui-mcp` or `scripts/setup.ps1`).

![Windows GUI MCP v2.0 4-Tier Perception Architecture & 6–45× Warm Benchmarks](docs/images/architecture_benchmarks.png)

---

## Why `windows-gui`?

| Dimension | Pure-VLM Computer Use | OmniParser + SoM | Playwright / Browserbase | Raw Desktop Drivers / RPA | **`windows-gui` v2.6.4 (29 Tools)** |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Control Scope** | Full desktop (pixel-only) | Full desktop | Browser tabs only | Full desktop (standard integrity) | **Full OS + Native Office COM + Optional Admin UIPI + Win11 Shell + Rich Clipboard + Opt. MV3 Extension / CDP** |
| **Perception Routing** | 100% raw pixel guessing | Extra GPU YOLO + Caption models | DOM / CDP | UIA tree only (breaks on Qt/Canvas) | **Hybrid Routing**: Opt. MV3 Extension / stdlib CDP → Native Office COM → UIA/`TextPattern` → Warm Dual-Pass OCR → External Zero-Occlusion Ruler & `center` Zoom |
| **Execution Latency** | 1 step = 1 LLM turn + blind sleep | 1 step = 1 LLM turn + vision pass | Fast inside browser | Cold subprocess per call (500–2000 ms) | **In-Process + Warm Worker (6–45×) + 1-Turn `gui_batch` (`on_error`/`$prev`) + Stateful Sandboxed `gui_script` + Multi-Session Lease** |
| **CJK IME & Clipboard** | Keystrokes break on CJK IME | Same | Native DOM fill | Overwrites user clipboard | **UIA `set-value` / Office COM → Lossless multi-format paste (`CF_DIB`/`HTML`/`RTF`) → Auto-paced `KEYEVENTF_UNICODE`** |
| **Privilege Isolation** | Blocked by UIPI | Blocked by UIPI | N/A | Blocked by UIPI or leaks admin token | **Elevated control plane + Win32 Shell Token Drop (normal apps & Office COM bridge stay at Medium Integrity)** |

![Competitive Landscape & Smart Privilege / HITL Boundary](docs/images/comparison_privilege.jpg)

---

## Quick Start

### Prerequisites
- **Windows 10 / 11** (x64 or ARM64)
- **Python 3.10+** available in `PATH` (`python --version`)
- PowerShell 5.1+ (built into Windows)

### 1. Install the Plugin or Standalone MCP Server

**Option A — Zero-Setup `uvx` CLI (Any MCP Client, auto-bootstraps `agent-desktop.exe`):**
```powershell
uvx --from git+https://github.com/ruol1/windows-gui-mcp.git windows-gui-mcp --transport stdio
```

**Option B — Antigravity CLI (Recommended for Antigravity):**
```powershell
agy plugin install https://github.com/ruol1/windows-gui-mcp
```

**Option C — Manual Clone (Antigravity App / IDE / Multi-Client Setup):**
```powershell
git clone https://github.com/ruol1/windows-gui-mcp.git "$env:USERPROFILE\.gemini\config\plugins\windows-gui"
```

### 2. Run One-Command Setup (Persistent Mode A Default + Multi-Client Auto-Config)

> For repository cleanliness and security, the upstream third-party binary `agent-desktop.exe` is **not** committed to Git. `scripts/setup.ps1` (or `uvx windows-gui-mcp` on first run) installs `mcp>=1.22,<2` + `Pillow`, downloads `v1.3.1` directly from official `vercel-labs/agent-desktop` GitHub Releases with SHA-256 verification, and configures the persistent local Streamable HTTP daemon (**Mode A**, recommended) with auto-start at logon, zero battery/timeout throttling, automatic crash recovery, a Start Menu relaunch shortcut, and the minimal system tray icon.

```powershell
cd "$env:USERPROFILE\.gemini\config\plugins\windows-gui"

# Default (Recommended): Elevated Mode A persistent daemon (one UAC prompt; supports Admin windows + Tray icon)
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1

# Auto-detect & configure ALL installed MCP clients + SKILL.md (Antigravity, Claude Desktop, Cursor, Windsurf, Codex)
# Always creates timestamped .bak backups before modifying any existing config!
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -AllClients

# Preview changes without touching any files (-DryRun), repair broken setup (-Repair), or remove (-Uninstall)
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -AllClients -DryRun
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Clients claude,cursor,codex -UseUvx -StdioOnly

# Optional: Non-UAC persistent Mode A (no UAC prompt; still gets Tray icon & auto-start, skips Admin windows)
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Standard

# Optional: Stdio-only Mode B (no background daemon or tray icon)
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -StdioOnly
```

- Listens **strictly on `127.0.0.1:18765/mcp`** with a 48-character random Bearer token (NTFS ACL-locked to your user + `Administrators` + `SYSTEM`) and rejects web `Origin` headers to prevent CSRF.
- **Optional Zero-Restart Chrome/Edge Extension** (`extensions/browser-bridge/`): Load unpacked in `chrome://extensions` or `edge://extensions`, paste your local Bearer token once, and `gui_browser_cdp` automatically reads/clicks/fills background tabs on your everyday browser **without restarting with `--remote-debugging-port`**. Uninstalled or disconnected? Falls back transparently to CDP / UIA / OCR in `<0.1 ms`.
- **Opening several pages?** [Reuse the browser and open tabs](docs/USER_GUIDE.md#working-with-multiple-pages). Launching Chrome or Edge with a fresh `--user-data-dir` for each URL or retry repeats first-run setup. The MCP limits direct launches with uninitialized profiles to one attempt per Windows user per minute.
- Runs as a native interactive `AtLogOn` Windows Scheduled Task with 4 reliability safeguards (`AtLogOn`, `ExecutionTimeLimit=0`, `DontStopIfGoingOnBatteries`, `RestartCount=3`) and a minimal pure-Win32 **system tray icon** (one-click disable/enable AI control, Esc/mouse-override toggles, redacted audit log viewer, clean exit + Start Menu relaunch).
- Even when elevated, auto-launching everyday apps (Chrome, WeChat, Office, UWP) and attaching to open Office windows uses Win32 **`CreateProcessWithTokenW`** with the desktop shell token so apps stay cleanly at **Medium Integrity** with zero admin quirks.
- Restart or enable **Windows GUI Automation** in Antigravity (**Customizations → Installed → MCP Servers**). Revert to Stdio mode at any time via `.\scripts\uninstall_elevated_service.ps1` or remove multi-client entries with `.\scripts\setup.ps1 -Uninstall -AllClients`.

### Using with Any MCP Client (Claude Desktop, Claude Code, Cursor, Codex, Windsurf)

Run `.\scripts\setup.ps1 -AllClients` (or `-Clients claude,cursor,windsurf,codex`) to auto-discover, back up, and configure your clients automatically — or configure any standard MCP client manually via `uvx`, persistent Streamable HTTP (`http://127.0.0.1:18765/mcp` + `Authorization: Bearer <token>`), or Stdio:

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

> Tip: Copy `skills/windows-gui/SKILL.md` into your client's skills/instructions folder so the agent automatically uses the hybrid routing strategy, `gui_office`, `gui_script`, external zero-occlusion rulers, and app playbooks.

---

## What's New in v2.4 – v2.6.4

- **Occluded Chrome Background Render Wake, SPA Primitives & Strict CSP Fallback (`v2.6.0 – v2.6.4`)**: Added `wake_tab`/`release_wake` powered by a unified per-tab `TabDebuggerManager` (wakes 100% occluded SPA tabs, restores `isTrusted` clicks, unthrottled timers, and background `beforeunload` dismissal with zero focus steal, sliding idle TTL, and instant `end_task` cleanup); full SPA primitives (`wait_for`, `click_text` with top-modal priority, React/Vue `fill`, `select_option`, AntD v3 background-safe `set_date` with `value_unchanged` verification & zero residual popups, silent `set_files`, `snapshot_form`, `<2 s` `PAGE_NAVIGATED` fast-fail, and automatic `chrome.debugger` CSP fallback); plus 3-segment background pills, 7-param slimmed `gui_script` (`gui.cdp`/`gui.set_task`), and heavy-Electron `gui_find` OCR fallback.

- **Multi-Session Desktop Lease & 1-Call Global Overview (`v2.4.0-r1`)**: Read-only tools run concurrently without blocking; mutating calls queue politely on a FIFO per-session Desktop Lease (`DESKTOP_BUSY` on timeout, instant release on `suspend_task`, clean multi-session focus handoff without editor flicker). `gui_list_windows(include_context=True)` returns windows, lease/session state, browser extension/CDP channels, and open Office docs in one call.
- **External Zero-Occlusion Margin Ruler, Center-Point Zoom & Adaptive `D1/D2` `gui_annotate` (`v2.4.0-r2`)**: Photoshop/Figma-style 4-edge external dark frame (**0 UI pixels covered**, exact 1:1 physical coordinates including negative multi-monitor coordinates), one-call `gui_screenshot(center=[x, y])` (`400×260 @ 2.0×` ~10–30 ms GDI), and true-IoU deduped `gui_annotate` with `D1/D2` dense cluster auto-unclustering.
- **Stateful Sandboxed Code-Mode (`gui_script`) + `gui_batch` Tolerance (`v2.4.0-r3`)**: Persist variables across turns per session, run `if/else` popup branches, `for`/`while` pagination loops, coordinate math, and local filtering inside a safe Python sandbox (with `timeout_s`, `max_actions`, and `<10 ms` `Esc` abort); `gui_batch` gains `on_error="continue"` and `$prev` coordinate/ref chaining.
- **Native Windows Office Background COM Channel (`gui_office` + `gui.office.*`) (`v2.4.0-r4`)**: Read, write, format, replace, and add slides directly on live open (even unsaved!) or closed **Excel, Word, and PowerPoint** files with **0 focus stealing, 0 clipboard touch, 0 third-party Office libs, and 0 zombie processes** — verified **6/6 (100%)** on both `Qwen3.8-27B` and `DeepSeek-V4.1-Flash` real-Office benchmarks.
- **Optional Zero-Restart Chrome/Edge MV3 Extension + `uvx` & Multi-Client Setup (`v2.5.0`)**: Load `extensions/browser-bridge/` to unlock background tab control on everyday Chrome/Edge without debug flags (`extension -> CDP -> UIA/OCR`), or install in seconds via `uvx` and `scripts/setup.ps1 -AllClients`.

---

## Key Capabilities & Performance Benchmarks

### Measured v1.0 Cold vs v2.0 Warm Latency (Windows 11, 2560×1600 @ 150% DPI)

v2.0 executes `gui_assist` commands **in-process** (eliminating ~250–350 ms `python.exe` cold starts), shares a self-healing **persistent warm PowerShell JSON-RPC worker** (`win_worker.ps1` / `ps_worker.py`), and captures screen regions directly via **Win32 GDI `BitBlt`**:

| Operation | v1.0 Cold Subprocess | v2.0 Warm / In-Process | Speedup |
| :--- | :---: | :---: | :---: |
| **Dual-Pass WinRT OCR** (47 Chinese lines, normal + white-text mask) | ~1,500–2,000 ms | **`152.3 ms`** | **6.1× – 10×** |
| **Core Audio Master Volume** (`get_volume`) | ~800–1,200 ms | **`20.1 ms`** | **~45×** |
| **Process Snapshot** (`list_processes`) | ~550 ms | **`24.8 ms`** | **~22×** |
| **WMI Display Brightness** (`get_brightness`) | ~650 ms | **`93.9 ms`** | **~7×** |
| **Full-Screen 2560×1600 → 1280px JPEG** (`screen=True`) | ~450–600 ms | **`86.3 ms`** (GDI `BitBlt`) | **~6×** |
| **Foreground Window + 4-Edge Ruler JPEG** (`win32_gdi_window`) | ~1,200 ms | **`191.3 ms`** (GDI cropped) | **~6×** |
| **Cropped Region Capture** (popups / input boxes) | ~400 ms | **`6.8 – 16.1 ms`** | **~30×** |
| **UIA Document Text Extraction** (Calculator) | `723.5 ms` | **`288.3 ms`** | **2.5×** |
| **Worker Crash Auto-Respawn** (`taskkill /F` → transparent recovery) | N/A | **`493.1 ms`** | **Zero error** |

### All 29 MCP Tools (`windows-gui_desktop`)

| Category | Tools | Highlights |
| :--- | :--- | :--- |
| **Safety HUD, Lease & Audit** | `gui_control` | Codex-style capture-excluded (`WDA_EXCLUDEFROMCAPTURE`) matte obsidian macro-task pill (`start_task`/`suspend_task`/`end_task`/`set_task`), diffused edge aura, smooth cursor glide, **FIFO multi-session Desktop Lease** (`release_lease`), **per-session dual-slot smart focus return**, minimal system tray daemon, hardware `Esc`/`double_esc`/`mouse_override` stop, persisted preferences & redacted `audit_log` |
| **Diagnostics & Recovery** | `gui_doctor`, `gui_recover` | Verifies `WinSta0\Default`, elevation, DPI, `SnapshotOK`, `PowerShellWorker`, `OfficeWorker`/`OfficeSuites`, `BrowserExtension`, & `SafetyOverlay`; kills stuck helpers, recycles PS/Office workers, hardens `AGENT_DESKTOP_HOME` DACL, hot-reloads modules while preserving active/suspended dual-slot focus sessions |
| **Window & App Lifecycle** | `gui_list_windows`, `gui_window_action` | 1-call global overview (`foreground_window`, `lease`, `session`, `channels.browser_extension`, `channels.browser_cdp`, `channels.office`); EN/ZH app discovery (Registry, `.lnk`, Store UWP, URI, Toolhelp32 child-process tree); fast Win32 `focus` (~3 ms); DWM-aware layout & `set_topmost` |
| **Hybrid Perception** | `gui_browser_cdp`, `gui_extract_text`, `gui_snapshot`, `gui_find`, `gui_get`, `gui_annotate`, `gui_ocr_find`, `gui_screenshot`, `gui_find_image`, `gui_inspect_point` | Optional zero-restart MV3 browser extension → stdlib RFC 6455 CDP fallback (Shadow DOM); UIA `TextPattern` + `WM_GETOBJECT` wake + dedup OCR; 8-snapshot LRU; **external zero-occlusion 4-edge margin ruler**, **`center=[x, y]` zoom-and-refine**, true-IoU deduped `gui_annotate` with `D1/D2` dense clusters; pure-PIL NCC icon matcher & RGB/cursor/caret probe |
| **Native Office COM** | `gui_office` | 13-parameter native Windows COM background channel for **Excel** (`list`/`read`/`write`/`format`/`save`), **Word** (`list`/`read`/`replace`/`insert`/`save`), & **PowerPoint** (`list`/`read`/`write`/`add_slide`/`save`) — works on live unsaved windows or closed files with 0 focus steal, 0 clipboard touch, 0 Desktop Lease lock & 0 zombie processes |
| **Full Win32 Input** | `gui_click`, `gui_check`, `gui_interact`, `gui_press`, `gui_mouse_click`, `gui_scroll`, `gui_drag`, `gui_smart_input` | 40B x64 `SendInput` ABI: `middle`/`x1`/`x2` + modifier clicks, click-target window activation guard (`ensure_active=True`), horizontal `HWHEEL`, `Ctrl+wheel`, multi-point `path` drag, UIA `set-value`, lossless clipboard paste, and auto-paced CJK `KEYEVENTF_UNICODE` |
| **Waits, Macros & Code-Mode** | `gui_wait`, `gui_batch`, `gui_script` | Smart waits (`title_changed`, `dialog_appear`, `element_appear`/`gone`, `ocr_appear`/`gone`, `visual_changed`/`stable`); 1–25 step `gui_batch` (`on_error="continue"`, `$prev` chaining, `ocr_click`/`wait_ocr_click`, merged clipboard); stateful sandboxed Python **`gui_script`** (branching, loops, coord math, local filtering, `gui.office.*`, `<10 ms` `Esc` abort) |
| **OS Controls & Clipboard** | `gui_system`, `gui_clipboard` | Localized Win11 shell surfaces, headless WinRT notifications, Core Audio volume, WMI brightness, virtual desktops, keep-awake, processes, multi-monitor; rich clipboard (`text`, `PNG`/`CF_DIB`, `CF_HDROP` files, `CF_HTML`, `CF_RTF`) |

---

## Verification, Stress Testing & Automated Regression Suite

See [the testing guide](docs/TESTING.md) for browser pinning, per-commit Windows x64 and ARM64 checks, release checks and evidence limits.

Every capability in v2.0 has been stress-tested across a **zero-UIA / zero-text / paste-blocked HTML5 `<canvas>` adversarial bench (`CanvasLab`)** and **6 heterogeneous Windows UI stacks** (WeChat 4.x Qt 5.15, Codex MSIX/UWP, Clash Verge Tauri/WebView2, Antigravity heavy Electron with 5,000+ nodes, Chrome 158 CDP, and elevated WinUI/Admin apps). See the full report in [docs/TEST_REPORT_v2.md](docs/TEST_REPORT_v2.md).

![v2.0 Adversarial Eval & 6-Framework Real Desktop App Matrix](docs/images/eval_matrix.png)

**Avoid batch-launching Chrome or Edge.** Use an up-to-date checkout. Older test scripts can launch a separate browser with a fresh profile for each case.

The default suite includes real headless tests when Chrome or Edge is installed. **Choose one command below.** Both use [one dedicated test browser](tests/browser_fixture.py) per run, including the optional smoke test. The suite reuses its own profile across runs, isolates each case in a disposable browser context and stops launching after a failure. It leaves your personal profile alone. Run one suite at a time. When adding tests, use `browser_fixture.suite_browser.page()` instead of launching a browser yourself.

```powershell
# Regression suite, including local browser tests when available
python -X utf8 tests/run_tests.py

# Same suite plus a Shadow DOM and CJK form input check
python -X utf8 tests/run_tests.py --live-cdp
```

---

## Security & Human-in-the-Loop (HITL) Boundaries

- **Loopback-Only & Token-Locked**: The Streamable HTTP daemon (`127.0.0.1:18765`), optional `/ext/*` browser bridge, and `gui_browser_cdp` strictly enforce loopback hosts (`127.0.0.1` / `localhost` / `::1`) and Bearer token authentication (`/mcp` rejects all `Origin` headers; `/ext/*` permits only `chrome-extension://` / `extension://`).
- **No Privilege Leakage**: Elevated mode launches normal user apps via Win32 Shell Token Drop (`Medium Integrity`) and applies 2-step NTFS DACL hardening on `AGENT_DESKTOP_HOME`.
- **Strict HITL Walls**: Bundled agent instructions (`skills/windows-gui/SKILL.md`) explicitly prohibit bypassing Windows UAC Secure Desktop prompts, CAPTCHAs, account login/2FA, or payment confirmations — handing control back to the human whenever those walls appear.

---

## License & Acknowledgments

- **License**: [MIT License](LICENSE) — Copyright (c) 2026 [Ye Qiu (`ruol1`)](https://github.com/ruol1).
- **Upstream Driver**: Built on top of [`vercel-labs/agent-desktop`](https://github.com/vercel-labs/agent-desktop) (licensed under **Apache-2.0**), downloaded directly from official releases via `scripts/setup.ps1`.
- See [CHANGELOG.md](CHANGELOG.md) for the full v2.0.0 release history.
