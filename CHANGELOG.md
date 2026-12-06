# Changelog — `windows-gui` Plugin

All notable bug fixes, capability expansions, performance upgrades, and verification milestones for the Antigravity `windows-gui` MCP plugin.

---

## [2.3.0] — 2026-12-07

Production-hardened **Dual-Slot Smart Focus Return + Suspended Gap Tracking** and **5 real-world desktop workflow optimizations** distilled from multi-stage installer & game-automation stress runs (still zero new third-party dependencies beyond Pillow & Win32 `ctypes`; 27 MCP tools):

- **Dual-Slot Smart Focus Return & Suspended Wait Gaps (`suspend_task`)** (`gui_overlay.py`, `desktop_scope.py`, `win32_input.py`, `mcp_server.py`):
  - **Dual-Slot Verified Origin Archive**: Records both `initial_origin` (written once at big-task start; read-only fallback) and `current_origin` (tracks the user's latest operated window during gaps). Each slot stores normalized top-level HWND (`GA_ROOTOWNER`/`GW_OWNER`), PID, Win32 process creation time (`GetProcessTimes`, preventing HWND/PID reuse bugs), exe path, class, and title, while filtering out own HUD/border/ripple overlays and shell chrome (`Progman`, `WorkerW`, `Shell_TrayWnd`, Start/Search/IME/tray/tooltips/lockscreen).
  - **Zero-Polling Gap Tracking & Real-vs-AI Input Separation**: Added `gui_control(action="suspend_task", handoff_mode="external"|"user_assist")` and `gui_batch(..., suspend_task=True, handoff_mode=...)` to smoothly fade out the HUD, immediately unhook `Esc`, yield the desktop to external apps/games/installers without stealing focus, and attach a zero-polling `SetWinEventHook(EVENT_SYSTEM_FOREGROUND, WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS)` listener. Distinguishes real physical user input from AI-injected input (`SendInput`, `agent-desktop --headed`, and Win32 focus-tap keys) via `GetLastInputInfo` vs recorded AI input tick so program-driven popups never overwrite `current_origin`, while real human window switches update it automatically (with `handoff_mode="user_assist"` protecting `current_origin` from clicks on registered AI task windows during login/CAPTCHA/UAC handoff).
  - **Respectful Return Priority & Anti-Collision Guard**: On `end_task`, returns to `current_origin` first → no-op if `already_foreground`; aborts cleanly if user-minimized (`user_minimized`, never popping up or falling back); falls back to `initial_origin` only when `current_origin` was closed/reused; yields (`user_actively_typing`) if real physical input occurred within the last 800 ms.
  - **Low-Frequency Persistence & Natural Expiry**: Persists `<state_dir>/focus_session.json` only on major lifecycle transitions (plus at most once per 10 min during multi-hour heartbeat waits), auto-invalidates across Windows reboots (`boot_epoch`), preserves live dual-slot sessions across `gui_recover(reload_scope=True)` hot-reloads (`preserved_focus_session`), keeps multi-hour tasks alive indefinitely via read-only `heartbeat()`, and detaches abandoned orphan listeners cleanly after `orphan_listener_timeout_s` (default `1800 s`) without yanking focus.
- **Optimization 1 — Native `ocr_click` & `wait_ocr_click` in `gui_batch`** (`mcp_server.py`):
  - Chain OCR search/wait + coordinate click directly inside `gui_batch` steps (`query`, `timeout_ms`, `window_id`/`screen`/`region`/`monitor_index`, `lang`, `index`, `offset_x`/`offset_y`, `button`, `count`, `modifiers`, `ensure_active`), eliminating extra read→think→click LLM turns.
- **Optimization 2 — Click-Target Window Activation Guard** (`desktop_scope.py`, `mcp_server.py`):
  - Before physical coordinate clicks without an explicit `window_id` (`gui_mouse_click(ensure_active=True)` / `ocr_click` / `gui_find_image(click=True)`), inspects `WindowFromPoint` and pre-activates inactive normal top-level windows (+ 60 ms settle) while explicitly skipping popups, dropdown menus, tooltips, taskbar, and desktop shell so Qt/Fluent/Electron apps never swallow the first click.
- **Optimization 3 — Child-Process-Tree `launch` Discovery & Cold-Start Patience** (`desktop_scope.py`, `mcp_server.py`):
  - Added pure-Win32 Toolhelp32 `descendant_pids()` tracking in `gui_window_action(action="launch")` and `gui_recover(relaunch=True)` to discover child GUI windows spawned by PyInstaller/onefile/launcher bootstrappers; raised `wait_ms` cap to `30000` with a one-time +4 s auto-extension when live child processes have spawned.
- **Optimization 4 — Fast Direct Win32 `focus`** (`mcp_server.py`, `desktop_scope.py`):
  - `_ensure_foreground`, `gui_window_action(action="focus")`, and `gui_recover` now take direct Win32 `force_focus_window` (~3 ms) as the primary fast path (working cleanly even over elevated/fullscreen games) and return clean `{ok: true, window_id, method: "win32_force_focus"}` without noisy failed nested `driver_result` payloads.
- **Optimization 5 — Fast Cropped Foreground-Window GDI Ruler Screenshots (`win32_gdi_window`)** (`gui_assist.py`, `mcp_server.py`):
  - Foreground `window_id` captures in `gui_screenshot`, `gui_ocr_find`, and `gui_annotate` now use in-process Win32 GDI `BitBlt` over the window's DWM bounds (~190–237 ms vs ~1,200 ms, **~5× faster**), capturing Qt/Fluent/Chromium popups over the window at 1:1 sharpness with exact 4-edge full-screen physical coordinate rulers (`grid=True`).
  - `gui_batch` auto-tracks `last_interacted_window_id` from coordinate/OCR/icon clicks and adds `screenshot_scope="auto"|"window"|"screen"` so trailing and inline screenshots automatically crop cleanly to the operated window.
- **Automated Regression Suite expanded to 40/40 tests** (`tests/test_regression.py`):
  - Added `TestGroup9V23FocusReturnAndOptimizations` (6 tests covering dual-slot suspend/gap tracking with real input-tick differentiation, closed fallback / minimized respect / anti-collision, `user_assist` protection, snapshot persistence / reboot invalidation / hot-reload preservation / orphan timeout, batch `ocr_click` + `screenshot_scope`, click activation guard, child-tree `launch`, and fast `focus`).

---

## [2.2.0] — 2026-12-04

Codex-inspired desktop UX & usability upgrade (zero new external dependencies; still pure Win32 `ctypes` + Pillow):

- **Macro Task Pill & Continuous Multi-Turn Task Sessions (zero flicker across LLM thinking pauses)** (`gui_overlay.py`, `mcp_server.py`):
  - Replaced noisy per-step captions (`批量 3/10: wait`) with calm high-level macro task titles via `gui_batch(..., task="...")` and `gui_control(action="start_task"|"set_task", task="...")`, falling back cleanly to friendly localized app names (`操作 Chrome` / `Chrome`, `操作微信` / `WeChat`, etc.) or minimal `AI 控制中` / `AI Controlling`.
  - Added continuous multi-turn **Task Session** lifecycle (`gui_batch(..., keep_session=True)` → `end_task=True`, or `gui_control(action="start_task"|"end_task")`) + read-only tool heartbeats + 30 s safety watchdog (`session_watchdog_s`), keeping the HUD pill, edge aura, `Esc` hook, and pre-task window rock-steady across multi-turn screenshot-and-think pauses, then fading out smoothly in ~350 ms on completion.
- **Smooth Ease-Out Cursor Glide + Pre-Click Pause (`smooth_cursor=True` by default)** (`win32_input.py`, `mcp_server.py`):
  - Added `win32_input.mouse_glide_to()` (~200 ms ease-out cubic trajectory + 200 ms interruptible hover pause before clicking, skipping tiny <24 px hops) before physical clicks, drags, and coordinate inputs so users can clearly anticipate every click and press `Esc` mid-flight or during the hover pause.
- **Automatic Focus Restore (`restore_focus=True` by default)** (`gui_overlay.py`, `mcp_server.py`):
  - Captures the user's original foreground HWND when an automation burst begins from idle and restores focus cleanly once the burst finishes and goes idle (never flickering between consecutive steps, never yanking focus after user `Esc`/mouse takeover, automatically suppressed for standalone `launch`/`focus` or `gui_batch(restore_focus=False)`, and supporting immediate `gui_batch(restore_focus=True)`).
- **Minimal Pure-Win32 System Tray Daemon Icon with Auto OS-Language i18n** (`gui_tray.py`, `gui_overlay.py`, `mcp_server.py`):
  - Auto-detects Windows UI language via `GetUserDefaultUILanguage()` (Chinese / English, overridable via `WINDOWS_GUI_LANG`) across both the HUD pill and system tray menu.
  - Launches automatically in persistent `streamable-http` daemon mode only (zero tray clutter in Stdio mode), reuses `assets/logo.png` (color = active, desaturated + amber dot = AI control disabled), auto-recovers on Explorer restart (`TaskbarCreated`), and groups the 3 emergency-stop options under a dedicated native radio submenu (`停止电脑操控` / `Stop Desktop Control` → `单击 ESC` / `双击 ESC` / `无`).
- **Privacy-Redacted Rolling Audit Log & Persisted Preferences** (`gui_audit.py`, `gui_overlay.py`, `mcp_server.py`):
  - Records every mutating GUI action (and one clean summary entry per `gui_batch`) into `<state_dir>/audit.jsonl` (auto-rotates at 1 MB) while strictly redacting raw typed text, clipboard contents, passwords, and URL query strings (`text_len` only); queryable via `gui_control(action="audit_log", limit=30)` or the tray menu.
  - Persists user settings (`cancel_mode`, `mouse_override`, `smooth_cursor`, `restore_focus`, etc.) to `<state_dir>/preferences.json` across restarts.
- **Mode A Persistent Daemon Default & Start Menu Relaunch Shortcut** (`scripts/install_elevated_service.ps1`, `scripts/uninstall_elevated_service.ps1`, `scripts/setup.ps1`):
  - Added `-Standard` switch (non-UAC persistent daemon) alongside default elevated AtLogOn service with all 4 reliability safeguards (`AtLogOn`, `ExecutionTimeLimit=0`, `DontStopIfGoingOnBatteries`, `RestartCount=3`), plus a Start Menu shortcut (`Windows GUI MCP.lnk`) for one-click restart after exiting the tray icon.

---

## [2.1.0] — 2026-12-04

Added **Plan B Human-Takeover UX & Safety Overlay Engine** (expanding `windows-gui_desktop` from **26 → 27 MCP tools**, zero new third-party dependencies beyond Pillow & Win32 `ctypes`):

- **New module `skills/windows-gui/scripts/gui_overlay.py` & 27th MCP tool `gui_control`**:
  - **Capture-Excluded Floating HUD (`WDA_EXCLUDEFROMCAPTURE`)**: 2×-supersampled frosted top-center status pill (`AI 操作中 · <action> · 按 Esc 取消`), 4 lightweight screen-edge glow strips (<150 KB total), and 30 fps expanding click/drag ripples (`click_ripple=True`) — 100% click-through (`WS_EX_TRANSPARENT | WS_EX_NOACTIVATE`), 100% visible to the user, and **100% invisible to `BitBlt` / `PrintWindow` / OCR / `gui_find_image` / `visual_stable`**; auto-hides after idle grace (`idle_hide_ms`, eliminating stuck overlays).
  - **Hardware-Level Emergency Stop & Human Override (`WH_KEYBOARD_LL` + `WH_MOUSE_LL`)**:
    - Strictly filters out AI-injected inputs via `LLKHF_INJECTED == 0` / `LLMHF_INJECTED == 0` and uses session arm timestamps to eliminate stale/ghost `Esc` cancellations; hooks automatically unhook when idle (zero overhead during normal typing/IME/gaming).
    - Configurable `cancel_mode`: `"esc"` (default), `"double_esc"` (600 ms window for heavy Chinese IME / Vim users), or `"off"`.
    - Optional physical mouse takeover (`mouse_override=True`, configurable `mouse_override_px` threshold, default `180 px`).
    - Physical `Esc` / mouse-override fences automatically reset after `cancel_window_s` (default `6.0 s`) so future tasks never get blocked by an earlier abort, while explicit `gui_control(action="pause")` stays persistently locked until resumed via `Ctrl+Alt+R` or `gui_control(action="resume")` (with anti-auto-resume cooldown guard `RESUME_COOLDOWN_ACTIVE`).
  - **Bulletproof MCP Interruption Fence**:
    - Aborts active `gui_wait` / `gui_batch` / `gui_drag` / `type_unicode` in <1 ms (`interruptible_sleep` + `cancel_check`), automatically releases held modifiers/mouse buttons via `win32_input.release_all_inputs()`, preserves merged clipboard restore in `gui_batch`, and returns structured `USER_CANCELLED_ESC` / `USER_CANCELLED_MOUSE` (`do_not_retry: true`) across all mutating tools.
- **Automated Regression Suite expanded to 26 tests** (`TestGroup7SafetyOverlay` covering rendering, premultiplied BGRA, `WDA_EXCLUDEFROMCAPTURE`, idle auto-hide/unhook, injected-vs-physical `Esc`/`double_esc`/`mouse_override`, cooldown fence, and mid-flight `gui_wait`/`gui_batch` abort).

---

## [2.0.0] — 2026-12-03

Major upgrade expanding `windows-gui_desktop` from **23 → 26 MCP tools**, resolving all P0/P1/P2 bugs found during full desktop stress testing, adding pure-PIL vision & full Win32 `SendInput` engines, native Windows 11 OS controls, a warm persistent PowerShell JSON-RPC worker + in-process helper execution (6–45× speedup), optional zero-dependency Chrome/Edge CDP hybrid bridging, and a 20-test automated regression suite.

### Group 1 — Core Stability & P0/P1 Bug Fixes
- **P0 DACL Hardening (`AGENT_DESKTOP_HOME`)** (`desktop_scope.py`, `gui_assist.py`, `mcp_server.py`):
  - Root cause: `state\elevated` inherited untrusted principal ACE (`CodexSandboxUsers`) from `%USERPROFILE%`, causing `agent-desktop.exe` to reject all UIA Ref tools (`INTERNAL: private file DACL grants an untrusted principal`).
  - Fix: Added `current_user_sid()` and 2-step `harden_private_dir_dacl()` (applies `(OI)(CI)F` on the directory without `/T`, resets subdirs with `/reset /T`, and grants file-only `:F` to existing files so files are never locked out). Auto-runs on startup, on transient DACL error retry, and inside `gui_recover`.
- **P0 UIA Text Extraction Array Bug** (`win_uia_text.ps1`):
  - Root cause: `return ,$docs.ToArray()` wrapped empty `@()` into `@(@())` (`Count == 1`), making Pass 2 `uia_tree` traversal unreachable for all non-Document apps (Calculator, Explorer, Settings).
  - Fix: Removed unary comma and filtered `Where-Object { $_ -is [System.Windows.Automation.AutomationElement] }`.
- **P1 Dark-Mode OCR Duplicate Text** (`gui_assist.py`, `mcp_server.py`):
  - Added `--dedup-overlap` to `ocr-find` (IoU / center-inside / vertical-overlap suppression of `white_text` duplicates) and enabled it on `gui_extract_text` OCR fallback so dark-mode apps no longer duplicate garbled lines.
- **P1/P2 Diagnostics & Error Surfacing** (`mcp_server.py`, `gui_assist.py`):
  - `gui_doctor` & `gui_recover` now run a live `snapshot --surface focused --max-depth 1` probe (`SnapshotOK`) and report `StateDir`.
  - Fixed `gui_extract_text` `truncated` flag calculation (merges upstream `truncated` & `total_chars`).
  - Surfaced `uia_error` in `gui_annotate`, `driver_error`/`last_error` in `gui_wait`, structured `ok: false` on zero-match `gui_ocr_find(click=True)`, and mapped raw CLI suggestions to MCP tool calls.

### Group 2 — Full Win32 `SendInput` Keyboard & Mouse Engine
- **New module**: `skills/windows-gui/scripts/win32_input.py` (ctypes Win32 `SendInput`, 40-byte x64 `INPUT` ABI).
- **`gui_press`**: Extended with `action="press"|"down"|"up"`, `repeat`, `hold_ms`, full OEM punctuation (`=`, `+`, `-`, `/`, `.`, `` ` ``, etc.), `F1–F24`, numpad, `Win+*`, `PrintScreen`, `Insert`, `Apps`, and media/volume keys.
- **`gui_mouse_click`**: Added `button="middle"|"x1"|"x2"`, `modifiers=["ctrl"|"shift"|"alt"|"win"]`, and `action="click"|"down"|"up"|"move"`.
- **`gui_scroll`**: Added horizontal `MOUSEEVENTF_HWHEEL` (`left`/`right`) and modifier wheel combos (`Ctrl+wheel` zoom, `Shift+wheel` pan).
- **`gui_drag`**: Added smooth multi-point `path=[[x,y], ...]`, `button`, `modifiers`, and `duration_ms` interpolation.
- **`gui_smart_input`**: Added `mode="unicode_type"` (`KEYEVENTF_UNICODE`, zero clipboard touch, works in password boxes / RDP / custom `<canvas>` inputs that ignore `Ctrl+V`) and `char_delay_ms`.
- **`gui_batch`**: Unified `last_window_id` inheritance across steps and expanded flat action aliases.

### Group 3 — Pure-PIL Vision Engine, Probes, Smart Waits & Multi-Monitor
- **New module**: `skills/windows-gui/scripts/vision_tools.py` (zero mandatory deps beyond Pillow; auto-accelerates if OpenCV/NumPy exist).
- **New MCP tool `gui_find_image`**: 3-stage coarse-to-fine Normalized Cross-Correlation (NCC) icon/template matcher with 4×4 spatial-grid anchors, transparent PNG alpha-mask erosion (prevents edge color bleed), multi-scale matching (`scales=[...]`), and optional modifier click.
- **New MCP tool `gui_inspect_point`**: Exact pixel RGB/HEX + neighborhood swatch, Win32 `GetCursorInfo` cursor shape (`arrow`, `hand`, `ibeam`, `cross`, `wait`, `resize_*`), `GetGUIThreadInfo` text caret rect, and window/class under cursor.
- **`gui_wait` Visual & OCR Conditions**: Added `ocr_appear`, `ocr_gone`, `visual_changed` (`change_threshold`), and `visual_stable` (`stable_ms`, C-speed `ImageChops` histogram diffing).
- **Multi-Monitor Support**: Added `monitor_index` to `gui_screenshot`, `gui_annotate`, `gui_ocr_find`, `gui_find_image`, `gui_wait`, and `gui_window_action(move_to_monitor)`.

### Group 4 — Windows 11 Shell, OS Controls, Store Apps & Rich Clipboard
- **New modules**: `skills/windows-gui/scripts/win_system.py`, `skills/windows-gui/scripts/win_notifications.ps1`.
- **Chinese Win11 Shell Surfaces**: Fixed `system-tray-overflow` via localized taskbar UIA chevron (`显示隐藏的图标` / `SystemTrayIcon`), `action-center` (`Win+N`), `quick-settings` (`Win+A`); removed non-Windows macOS enum entries.
- **Headless WinRT Notifications**: `list_notifications`, `dismiss_notification`, `dismiss_all_notifications` via `UserNotificationListener` with zero UI flicker.
- **Native OS Controls (`gui_system`)**: Core Audio COM master volume/mute (`get_volume`/`set_volume`), WMI display brightness (`get_brightness`/`set_brightness`), virtual desktop switching (`switch_desktop`), sleep prevention (`keep_awake`), process snapshots (`list_processes`), and display geometry (`list_monitors`).
- **Window Launching & Layout (`desktop_scope.py`, `gui_window_action`)**:
  - Strict unknown-app rejection (`FileNotFoundError` instead of falling back to `explorer.exe`).
  - Microsoft Store / UWP discovery via `Get-StartApps` (`shell:AppsFolder\...`) and full top-level window diffing for URI launches (`ms-settings:display`).
  - DWM-border-compensated `snap_left`, `snap_right`, `center`, `move_to_monitor`, and `set_topmost`.
- **Rich Clipboard (`gui_clipboard`)**: Added `get_image` (PNG / `CF_DIBV5` / `CF_DIB`, optional `save_path` + inline image return), `set_html`/`get_html` (exact UTF-8 `CF_HTML` v0.9 byte offsets), and `set_rtf`/`get_rtf`.

### Group 5 — Performance Architecture Refactor (6–45× Speedup)
- **New modules**: `skills/windows-gui/scripts/win_worker.ps1`, `skills/windows-gui/scripts/ps_worker.py`.
- **Persistent Warm PowerShell JSON-RPC Worker**: Pre-loads WinRT OCR (with per-language `OcrEngine` cache & `SoftwareBitmap` disposal), `UIAutomationClient`, `UserNotificationListener`, and Core Audio COM once; auto-respawns transparently on crash/timeout; exposed in `gui_doctor` (`PowerShellWorker`) and recycled/reloaded by `gui_recover`.
- **In-Process `gui_assist` Execution**: Added thread-local `_INPROCESS_CTX`, `_finish()`, `_InProcessArgumentParser`, and `invoke_inprocess(argv)` so `mcp_server._helper()` executes directly in-process (eliminating ~250–350ms `python.exe` cold starts and sharing the single warm PowerShell worker).
- **Fast Win32 GDI Screen Capture**: `screen=True` captures in `gui_screenshot` / `gui_annotate` / `gui_ocr_find` use `vision_tools.capture_region_pil` directly (~86ms for 2560×1600 → 1280px JPEG; ~7–16ms for cropped regions).
- **Temp File Hygiene**: Added `gui_assist.cleanup_temp_files()` (periodic sweep + `gui_recover` cleanup).

### Group 6 — Optional CDP Bridge, Docs & Regression Suite
- **New module**: `skills/windows-gui/scripts/cdp_bridge.py` + **New MCP tool `gui_browser_cdp`** (26th tool):
  - Zero-dependency stdlib RFC 6455 WebSocket client (masking, Ping/Pong, fragmentation, 64-bit extended frames), strictly loopback-only (`127.0.0.1` / `localhost` / `::1`).
  - Supports `discover`, `list_tabs`, `new_tab`, `activate_tab`, `close_tab`, `navigate`, Shadow-DOM-piercing `query_selector`/`click`/`fill`, `get_text`, `eval_js`, `network_entries`, and `console_logs`, with clean `cdp_available: false` fallback.
- **Automated Regression Suite**: Added `tests/test_regression.py` & `tests/run_tests.py` (20 unit/integration/mock-CDP tests + optional `--live-cdp` headless Chrome E2E).
- **Documentation Sync**: Updated `SKILL.md`, `README.md`, and `plugin.json` (`2.0.0`).

### Post-Test Live Stress Polish Fixes
- **Large Vector Icon (`pyr=4`) Stage-2 Fix** (`vision_tools.py`): Replaced brightness-sorted Stage-2 subset (which clustered on flat corners for 72×72 icons) with spatially-uniform stride + 4×4 stratified min/max sampling; fixed alpha-mask edge bleed via opaque-mean fill + `MinFilter(3)` interior mask erosion.
- **Normalized & AppID App Discovery** (`desktop_scope.py`): Added `_norm_app_token()` (hyphen/space/underscore agnostic so `clash-verge` resolves `Clash Verge.lnk`) and Store AppID token matching (so `codex` resolves `OpenAI.Codex_2p2nqsd0c76g0!App`); added `codex`, `clash-verge`, `反重力` aliases.
- **Heavy Electron `gui_find` Timeout Support** (`mcp_server.py`): Added `timeout_ms` (default `12000`, range `1000–60000`), `limit`, and `first` to `gui_find`, raised `_call_ref_driver` fallback to `10000ms`, and passed dynamic remaining budget inside `gui_wait`.
- **Blank Background GPU Frame Detection & DWM Fallback** (`vision_tools.py`, `gui_assist.py`): Added `is_blank_window_frame()` + `capture_window_pil()` (`PrintWindow` with `PW_RENDERFULLCONTENT`) + foreground GDI fallback + explicit `blank_client_warning` when an unpainted background GPU window cannot be captured without focus.
- **CJK `type_unicode` Auto-Pacing & Skill Playbooks** (`win32_input.py`, `SKILL.md`):
  - `win32_input.type_unicode()` now auto-paces non-ASCII/CJK text at `5 ms/char` when `delay_ms=0` (and caps ASCII bursts at 16 events / 8 chars) plus adds a `50 ms` pre-Enter flush and `15 ms` Return hold so Qt 5.15 (WeChat 4.x) / Electron IME queues never drop or transpose characters.
  - Added an **App-specific playbooks & speed pitfalls** section to `SKILL.md` documenting zero-trial-and-error workflows for WeChat 4.x (separate popup HWND `screen=True`, header verification, `mode="paste"` + `发送`), Clash Verge, Codex, heavy Electron apps, and popup overlays.

---

## [1.0.0] — 2026-12-02
- Initial 23-tool elevated Streamable HTTP / Stdio `windows-gui` plugin snapshot (`2eb7dd6` in `windows-gui-backup`).
