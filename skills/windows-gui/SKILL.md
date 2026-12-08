---
name: windows-gui
license: MIT
compatibility: Windows 10/11 (x64), Python 3.10+, mcp and Pillow
description: >-
  Use the windows-gui MCP server (29 tools) to inspect and operate any Windows
  desktop app (including elevated admin apps), menus, taskbar, system tray,
  notifications, OS controls (volume, brightness, virtual desktops, keep-awake,
  processes, monitors), rich clipboard (text/image/files/HTML/RTF), native
  Office COM background channel (Excel/Word/PowerPoint without focus stealing
  or clipboard touch), and optional local Chrome/Edge extension or CDP bridge.
  Features capture-excluded HUD & click ripple, smooth cursor glide, auto focus
  restore, tray control, redacted audit log, hardware Esc/mouse-override stop
  (gui_control), warm WinRT OCR/UIA/OS/Office COM workers, GDI BitBlt
  screenshots with external zero-occlusion margin ruler & center-point zoom,
  Win32 SendInput, pure-PIL template matching, pixel/cursor/caret probing,
  smart waits, 8-snapshot LRU, gui_batch macros, and sandboxed gui_script.
---

# Windows desktop tools

Prefer the plugin's MCP tools. The enabled plugin exposes `windows-gui_desktop`
(**29 tools**). Begin a desktop task with `gui_doctor` when unsure of desktop
state; proceed when it reports `WinSta0`, `Default`, `SnapshotOK: true`, and
`Passed: true` (and check `IsElevated: true` when operating administrator
windows like Task Manager or installers).

## Autonomy, human-handoff & emergency-stop rules

- **STRICT STOP on user interruption (`USER_CANCELLED_ESC` / `USER_CANCELLED_MOUSE`)**:
  - Whenever ANY tool returns `user_interrupted: true` or `do_not_retry: true`
    (the user physically pressed `Esc` or moved the mouse to take over control),
    **STOP ALL GUI ACTIONS IMMEDIATELY**. Do NOT retry, do NOT call `gui_recover`,
    and do NOT call `gui_control(action="resume")` on your own! Tell the user
    you have stopped desktop control and ask how they want to proceed.
  - Physical `Esc` / mouse-override fences automatically reset after `cancel_window_s`
    (default `6.0 s`) so future user tasks run seamlessly without manual unlocking;
    if the user explicitly asks to resume sooner (or after a persistent manual
    `gui_control(action="pause")`), call `gui_control(action="resume")`.
- **Safety HUD, macro task labels, smooth pointer & focus restore (`gui_control`)**:
  - While mutating desktop tools run, a capture-excluded (`WDA_EXCLUDEFROMCAPTURE`)
    matte obsidian status pill (`AI 控制中 | <task> | [Esc] 停止`), diffused screen
    edge aura, and click ripples show calm high-level status while remaining
    **100% invisible to screenshots/OCR**.
  - **Continuous multi-turn Big Task Sessions & Dual-Slot Smart Focus Return (`gui_control` / `gui_batch`)**:
    - Pass a concise macro `task` title (`gui_batch(..., task="新建 GitHub 仓库")`)
      plus **`keep_session=True`** on intermediate turns of a multi-turn desktop
      workflow (or start with `gui_control(action="start_task", task="...")`) so
      the HUD pill, edge aura, `Esc` hook, and dual-slot origin archive stay
      continuously active across LLM thinking pauses (read-only tools send
      heartbeats automatically).
    - **Yield cleanly during long gaps (`suspend_task`)**: when waiting for an
      external program, game, installer, or build (`handoff_mode="external"`), or
      waiting for the user to complete login/CAPTCHA/UAC (`handoff_mode="user_assist"`),
      pass **`suspend_task=True`** on `gui_batch` or call
      `gui_control(action="suspend_task", handoff_mode=...)`. This smoothly fades
      out the HUD, immediately unhooks `Esc`, does **NOT** yank focus away, keeps
      the dual-slot archive alive (no short timeout killing hours-long tasks), and
      attaches a zero-polling Win32 `EVENT_SYSTEM_FOREGROUND` listener so if the
      user physically switches to another window during the gap, the return target
      updates automatically (while ignoring program-driven popups and, in
      `user_assist` mode, clicks on the task window itself).
    - Pass **`end_task=True`** on the final `gui_batch` (or call
      `gui_control(action="end_task")`) to fade out the HUD smoothly in ~350 ms
      and restore focus once to the user's latest active window (falling back to
      the initial origin window only if closed; never popping up a user-minimized
      window and yielding if the user is actively typing/clicking).
    - For one-shot single-turn actions, leave `keep_session=False` (default) so
      the HUD auto-hides quickly after ~2.2 s.
  - **Smooth cursor glide (`smooth_cursor=True`)** and **auto focus restore
    (`restore_focus=True`)** are enabled by default (automatically suppressed on
    `Esc` takeover or standalone `launch`/`focus`, preserved across `gui_recover`
    hot-reloads, and overridable via `gui_batch(restore_focus=False)`).
  - **Multi-Session Desktop Lease & Per-Session Focus Isolation (`session_id`, `lease_wait_ms`)**:
    - Read-only tools (`gui_list_windows`, `gui_screenshot`, `gui_extract_text`, `gui_inspect_point`, `gui_find`, `gui_snapshot`, `gui_get`) run concurrently without blocking behind active mutating tasks.
    - Mutating tools acquire an exclusive FIFO Desktop Lease per `session_id` (auto-inferred from HTTP session headers or passed explicitly as `session_id` on `gui_batch` / `gui_control` / mutating calls). If another session holds the desktop, callers politely wait up to `lease_wait_ms` (default `4000 ms`) or receive structured `error_code: "DESKTOP_BUSY"` (`retryable: true`, identifying the holder session & task) without colliding.
    - Calling `suspend_task` immediately releases the Desktop Lease so other sessions can work during long gaps while preserving this session's dual-slot archive independently; ending a task while another session is queued hands off focus cleanly without flickering back to the editor; physical `Esc` immediately stops the holder and blocks queued waiters.
    - Use `gui_control(action="configure", ...)` to live-update and persist
      `cancel_mode` (`"esc"` | `"double_esc"` | `"off"`), `mouse_override`
      (`mouse_override_px`), `smooth_cursor`, `restore_focus`, `hud_enabled`,
      `border_enabled`, `click_ripple`, `session_watchdog_s`,
      `orphan_listener_timeout_s` (default `1800 s`), `lease_wait_ms` (default `4000 ms`),
      or `lease_ttl_s` (default `35.0 s`), `gui_control(action="release_lease")` to release
      an idle lease explicitly, and `gui_control(action="audit_log", limit=30)` to inspect
      the privacy-redacted local action log (`<state_dir>/audit.jsonl`).
  - In persistent HTTP daemon mode, a minimal pure-Win32 **system tray icon**
    shows live service status and lets the user toggle AI control, switch Esc /
    mouse-override modes, open the audit log, or exit the background daemon.

- **Auto-launch missing apps (do NOT ask the user to open them)**: if a target
  app (e.g. Chrome, Edge, WeChat / 微信, Word, Typora, Store/UWP apps like
  Calculator/Terminal/Settings, or URI schemes like `ms-settings:display`) is
  not in `gui_list_windows`, immediately call
  `gui_window_action(action="launch", app=..., url=..., args=...)` yourself. It
  resolves EN/ZH names via Windows Registry `App Paths`, Start Menu `.lnk`
  shortcuts, Microsoft Store `Get-StartApps` (`shell:AppsFolder`), and URI
  schemes, waits up to 8s for cold starts, and launches normal apps cleanly at
  Medium Integrity even when the MCP daemon is elevated.
- **Operate open elevated windows directly**: when `IsElevated: true`, operate
  already-open administrator windows (Task Manager, elevated installers, system
  tools) directly rather than asking the user to click their buttons.
- **Pause for the user ONLY on true OS/safety walls**: Windows UAC Secure
  Desktop prompts (`locked_or_secure_desktop`), CAPTCHAs, account login/2FA, or
  payment pages. Once the user completes that step, resume immediately.

## Core workflows

1. **Global state overview, launch & lay out windows**:
   - `gui_list_windows(app=..., include_context=True, include_cdp=True, session_id=...)`:
     1-call opening overview returning live visible windows plus `foreground_window`,
     `desktop` (elevation/transport), `lease` (holder & wait queue), `session`/`sessions`
     (per-session pause & dual-slot return state), fast-probed `channels.browser_extension`
     and `channels.browser_cdp` tabs (<=80ms even when closed), and `channels.office`
     (native Excel/Word/PowerPoint COM status, <1ms when no Office window is open; lists
     live open workbooks/docs/decks when open). Pass `app` for a case-insensitive EN/ZH substring
     filter, or `include_context=False` for minimal window-only polling.
   - `gui_window_action`:
     - `launch(app=..., url=..., args=..., as_admin=False, wait_ms=8000)` — tracks full descendant process trees (for PyInstaller/launcher bootstrappers), supports `wait_ms` up to `30000` with one-time +4 s cold-start patience when live child processes spawn, and fails fast if the target is unknown.
     - Lifecycle & focus: `focus` (fast Win32 `AttachThreadInput` first — works cleanly even over elevated/fullscreen games), `restore`, `minimize`, `maximize`, `move(x, y)`, `resize(width, height)`, `close`.
     - Layout & multi-monitor: `snap_left`, `snap_right`, `center`, `move_to_monitor(monitor_index=...)`, `set_topmost(topmost=True|False)` (DWM border-compensated).
2. **Observe UI (fast visuals, center-point zoom-and-refine, read-only text & pixel probes)**:
   - **Fast clean screenshot & external zero-occlusion ruler**: prefer `gui_screenshot(window_id=..., screen=..., monitor_index=0, max_width=1440, grid=False, grid_lines=True, region=..., zoom=1.0..4.0, quality=85)`.
     - Both `screen=True` (`win32_gdi`) and foreground `window_id=...` (`win32_gdi_window`) capture directly via Win32 GDI `BitBlt` (~10–85 ms, including Qt/Fluent/Chromium popups painted over the foreground window!).
     - `grid=True` frames the image inside a Photoshop/Figma-style **external dark margin ruler** along all 4 outer edges (**0 UI pixels occluded by coordinate labels or tick marks**), with optional ultra-faint ~11% internal hairlines (pass `grid_lines=False` for 100% untouched interior pixels).
   - **Unfamiliar tiny / unlabeled icons — ALWAYS use Center-Point Zoom-and-Refine first**:
     - Call **`gui_screenshot(center=[x, y])`** (defaults to `400×260` crop @ `2.0×` zoom with edge clamping, ~10–30 ms GDI BitBlt, and external zero-occlusion ruler; pass `crop_width=320, crop_height=220, zoom=2.5` or `D1.zoom_params` for tighter zoom) to read exact 1:1 physical screen coordinates directly off the frame and click with `gui_mouse_click`.
     - **Do NOT crop ad-hoc temporary icon templates** just to click an unfamiliar button once.
   - **Zero-occlusion adaptive `gui_annotate` (UIA + OCR + `D1/D2` dense clusters + Mode B outer ruler)**:
     - Automatically deduplicates overlapping UIA wrappers (true `IoU >= 0.75`, plus `>= 0.60` for scroll-clipped identical-name wrapper+leaf pairs, while preserving SplitButton sub-buttons), draws high-contrast 2px 4-corner L-brackets + strictly non-overlapping outer badges (omitting isolated cramped badges rather than occluding icons), groups congested 2D icon grids into clean dashed `D1/D2` clusters with min-icon-aware `dense_clusters[*].zoom_params`, and frames the image with the external zero-occlusion margin ruler by default (`grid=True, grid_lines=False`).
     - **Action priority rule**: whenever the target control already has a clear standalone badge number on the annotated image, click it directly via its `ref` / badge ID rather than estimating full-screen coordinates. For targets inside a `D1/D2` dense cluster in a UIA-capable app, pass the cluster's `bounds` and `zoom` to `gui_annotate(window_id=..., region=..., zoom=...)` to auto-uncluster every icon into crisp zero-occlusion corner badges (or read the fine outer ruler directly for any tiny omitted icon); for custom/zero-UIA apps (WeChat, games, Canvas), zoom with `gui_screenshot(center=[x, y])` and click by external ruler coordinates.
   - **Read-only text & links (no clipboard touch)**:
     `gui_extract_text(window_id=..., include_links=True, include_chrome=False, scroll_pages=1..10, ocr_fallback=True)` uses the warm persistent worker for native UIA `TextPattern` + document tree first (auto-waking Chromium/Edge/Electron a11y), with Document-cropped dedup WinRT OCR fallback and multi-page overlap stitching.
   - **Optional template matching (downgraded — specialized use only)**:
     `gui_find_image(template_path=..., window_id=..., screen=..., monitor_index=0, region=..., threshold=0.82, scales=[0.75, 1.0, 1.25], click=False, button="left", modifiers=...)` is retained specifically for **user-supplied template images** or **high-frequency repetitive / game automation loops** (supports PNG alpha masks & multi-scale NCC with zero deps beyond Pillow). For one-off unfamiliar icons, use `gui_screenshot(center=[x, y])` instead.
   - **Pixel / cursor / caret probe**:
     `gui_inspect_point(x=..., y=..., sample_radius=2, include_caret=True, move_to=False)` returns exact RGB/HEX, neighborhood color stats, Win32 cursor shape (`arrow`, `hand`, `ibeam`, `wait`, `resize_*`), active text caret rect, and window/class under the point.
   - **Interactive refs (8-snapshot LRU)** & **OCR**:
     `gui_find`, `gui_snapshot`, `gui_annotate` (retains up to 8 snapshots per window + auto-refreshes expired refs via `native_id` / `role+name`), `gui_get`, and `gui_ocr_find` (`monitor_index`, `region`, dual-pass CJK/EN with fuzzy fallback).
3. **Full Win32 keyboard, mouse, scroll, drag & input**:
   - `gui_press(key=..., window_id=..., action="press"|"down"|"up", repeat=1, hold_ms=0, force=False)`: full Win32 `SendInput` supporting `win+*`, media/volume keys, `F1-F24`, numpad, key hold/repeat, and independent down/up.
   - `gui_mouse_click(x, y, button="left"|"right"|"middle"|"x1"|"x2", count=1..3, modifiers=["ctrl"|"shift"|"alt"|"win"], action="click"|"down"|"up"|"move", ensure_active=True)`: when `window_id` is omitted and `ensure_active=True`, activates an inactive normal top-level window under `(x, y)` before clicking (excluding popups/menus/shell) so Qt/Fluent/Electron apps never swallow the first click.
   - `gui_scroll(direction="up"|"down"|"left"|"right", amount=..., modifiers=...)`: supports horizontal `MOUSEEVENTF_HWHEEL` and `Ctrl+wheel` zoom / `Shift+wheel` pan.
   - `gui_drag(from_x, from_y, to_x, to_y, path=[[x,y],...], button="left"|"right"|"middle", modifiers=..., duration_ms=300)`: smooth interpolated 2-point or multi-point drag paths.
   - `gui_smart_input(text=..., mode="auto"|"uia"|"paste"|"unicode_type", char_delay_ms=0, ref=..., x=..., y=..., restore_clipboard=True)`:
     - `auto` / `uia`: headless UIA `set-value` first, lossless clipboard backup→Ctrl+V→restore fallback (omit `ref` & `x, y` to paste into the active caret).
     - `unicode_type`: direct Win32 `KEYEVENTF_UNICODE` typing — zero clipboard touch; ideal for password boxes, terminals, and remote desktops.
4. **Smart conditional waits (eliminate blind `delay_ms`)**:
   - `gui_wait` (standalone or inside `gui_batch` as `{"action": "wait", ...}`):
     - Window & UIA: `title_changed`, `title_contains`, `dialog_appear`, `element_appear`, `element_gone`, `text`, `menu`, `menu_closed`.
     - Visual & OCR: `ocr_appear` / `ocr_gone` (`lang`, `region`, `monitor_index`), `visual_changed` (`change_threshold`), `visual_stable` (`stable_ms`, `region`).
5. **Rich clipboard, OS controls & 1-turn `gui_batch` macros**:
   - `gui_clipboard`: `get`, `get_text`, `set_text`, `get_image(save_path=...)`, `set_image`, `set_files`, `get_html`, `set_html`, `get_rtf`, `set_rtf`, `clear`, plus optional immediate `Ctrl+V`.
   - `gui_system`:
     - Shell surfaces (localized ZH/EN Win11): `open_surface` (`start-menu`, `taskbar`, `system-tray`, `system-tray-overflow`, `action-center`, `quick-settings`).
     - Headless WinRT notifications: `list_notifications`, `dismiss_notification`, `dismiss_all_notifications`, `notification_action`.
     - Native OS controls: `get_volume` / `set_volume(level, mute)`, `get_brightness` / `set_brightness(level)`, `switch_desktop(direction="left"|"right"|"new"|"close"|"overview")`, `keep_awake(enabled, keep_display)`, `list_processes(name, limit)`, `list_monitors`.
   - `gui_batch`: chains 1–25 declarative steps in one turn with automatic `last_window_id` & `last_interacted_window_id` tracking, per-step **`on_error: "continue"`** (e.g. dismissing optional popups without aborting the batch), **`$prev` coordinate & ref chaining** (`"$prev.x + 80"`, `"$prev.y - 20"`, `"at": "$prev"` + `offset_x`/`offset_y`, `"ref": "$prev"`), native `ocr_click` / `wait_ocr_click` steps (`query`, `timeout_ms`, `offset_x`/`offset_y`, `ensure_active`), `screenshot_after=True` + `screenshot_scope="auto"|"window"|"screen"` (cropped window ruler by default), `keep_session` / `suspend_task` (`handoff_mode`) / `end_task`, merged single-backup clipboard across multiple `smart_input` steps, direct `name`/`role`/`native_id` auto-locators, and flattened `clipboard_*` / `open_surface` / `window_action` / `find_image` / `inspect_point` / OS control actions.
   - **Stateful sandboxed Code-Mode (`gui_script`)**: prefer `gui_script` whenever a workflow needs **`if/else` branching** (handling unpredictable popups), **`for`/`while` loops** (scrolling/paginating until an item appears or collecting multi-page lists), **coordinate arithmetic** (`btn.x + 80`), or **local filtering** so only compact JSON is returned via top-level `return ...`.
     - Variables persist automatically across turns per `session_id` (`reset=True` clears namespace; `inspect_vars=True` with empty `code=""` inspects saved variable summaries).
     - Runs in a restricted Python sandbox (safe builtins + `re`/`json`/`math`/`time`/`datetime`/`collections`/`itertools`; blocks `os`/`subprocess`/`open`/`eval`/`exec`/underscore escapes) with hard `timeout_s` (default `30s`) and `max_actions` (default `60`) loop guards, <10ms physical `Esc` abort, lazy Desktop Lease acquisition on first mutating `gui.*` call, and redacted `audit.jsonl` logging.
6. **Native Windows Office background structured channel (`gui_office` / `gui.office.*`)**:
   - Prefer `gui_office` (or `gui.office.*` inside `gui_script`) over screenshots/keyboard macros whenever reading, editing, formatting, or summarizing **Excel**, **Word**, or **PowerPoint** documents.
   - Connects directly via Windows Office COM to already-open (including **unsaved!**) workbooks/documents/presentations (leaves edits unsaved in the live window until explicit `*_save` or `save_as`) OR opens a closed `file_path` silently in the background (auto-saves before closing on writes) — **zero focus stealing, zero clipboard touch, zero third-party packages**, and does not acquire/block the exclusive mouse Desktop Lease.
   - Even when the MCP HTTP daemon runs elevated, routes COM through a persistent Medium-Integrity helper so it attaches transparently to normal user Office windows, with structured degradation (`OFFICE_NOT_INSTALLED`, `OFFICE_PROTECTED_VIEW`, `OFFICE_BUSY_EDITING`, `OFFICE_UNSAVED_NEEDS_SAVE_AS`, WPS COM note) and strict COM cleanup (no zombie processes).
   - **Excel**: `excel_list`, `excel_read` (`range` or `UsedRange`, `include_formulas`), `excel_write` (bulk 2D values & `=SUM(...)` formulas, `create_sheet`), `excel_format` (`bold`/`italic`/`font_size`/`font_color`/`bg_color` `#RRGGBB`/`number_format`/`autofit`), `excel_save`.
   - **Word**: `word_list`, `word_read` (structured paragraphs + tables), `word_replace` (`find_text`, `replace_text`, `match_case`, `replace_all`), `word_insert` (`text` or 2D `table_data` at `start`/`end`/`after_text`/`before_text`, `style`), `word_save`.
   - **PowerPoint**: `ppt_list`, `ppt_read` (all slides or 1-based `slide_index`, title/shapes/notes), `ppt_write` (`target='title'|'body'|'notes'`, `shape_index`, `shape_name`, or `find_text`/`replace_text`), `ppt_add_slide` (`title`, `body`, `notes`, `layout`, 1-based `position`), `ppt_save`.
7. **Optional Chrome/Edge hybrid bridge (`gui_browser_cdp` — Extension → CDP → UIA/OCR)**:
   - **Zero-restart MV3 extension (optional)**: if the user loads the optional unpacked extension from `extensions/browser-bridge/` and connects it with the local HTTP Bearer token, `gui_browser_cdp` automatically routes through the live extension (`bridge: "extension"`) with **no browser restart or `--remote-debugging-port` required** — unlocking background tab listing, Shadow-DOM-piercing `query_selector`, `click`, `fill`, `get_text`, `eval_js`, `network_entries`, `navigate`, and tab management.
   - **Direct CDP fallback**: when the extension is absent/disconnected (or when `port` is specified explicitly) and Chrome/Edge/Electron exposes a loopback `--remote-debugging-port=9222`, `gui_browser_cdp` connects via pure-stdlib RFC 6455 WebSocket (`bridge: "cdp"`) for all actions including `console_logs`.
   - If neither the extension nor a CDP port is active, `gui_browser_cdp` returns `cdp_available: false` immediately (<1 ms / <=80 ms) so you seamlessly fall back to UIA/OCR tools.

## App-specific playbooks & speed pitfalls

Apply these verified shortcuts to avoid trial-and-error delays:

- **Popup overlays / dropdowns / menus (Qt, Chromium, Electron)**:
  - Search dropdowns, autocomplete menus, and context menus often render in a **separate top-level popup HWND**. Single-window capture (`window_id=...`) will NOT see them! Always inspect or OCR popups with **`screen=True` + `region=[x, y, w, h]`** (~7–20 ms via Win32 GDI) once the window is foreground.
- **WeChat 4.x (`Weixin.exe`, Qt 5.15 — zero UIA tree)**:
  - **Never waste calls on `gui_snapshot` / `gui_find`** (WeChat 4.x exposes `0` UIA children even with `force_electron_a11y=True`). Use `gui_ocr_find` or `gui_screenshot(center=[x, y])` / `gui_screenshot(screen=True, region=...)` directly.
  - **Fast & safe message send (~4 s, zero mis-sends)**:
    1. Restore & focus `Weixin.exe` (`gui_window_action`).
    2. **Always verify the active chat header first** via `gui_ocr_find(screen=True, region=<right-pane top bar>, query="<target>")`. Never type or send before confirming the header!
    3. To switch chats: **do NOT rely on `Ctrl+F`** — click the top-left `搜索` box directly, input the contact/feature name (`mode="paste"`), wait ~400 ms, then inspect the **separate popup dropdown with `screen=True` + `region`** and click the match under `联系人` / `群聊` / `功能` (skipping the top `搜索网络结果` web-search items). Re-verify the right-pane header!
    4. For Chinese messages, prefer **`gui_smart_input(mode="paste", allow_paste=True, clear=True, x=..., y=...)`** (lossless UTF-16LE clipboard backup→paste→restore) and click the bottom-right green **`发送`** button (works regardless of whether the user configured Enter vs Ctrl+Enter to send).
- **Clash Verge (`clash-verge.exe`, Tauri + WebView2)**:
  - Full headless UIA works even in the background (`gui_extract_text` ~220–540 ms, `gui_snapshot(max_depth=14)` + `gui_click`). Note Chinese nav labels contain spaces (`"首 页"`, `"代 理"`, `"日 志"`, `"设 置"`).
- **Codex (`ChatGPT.exe` / MSIX `OpenAI.Codex`)**:
  - Resolves via `app="codex"` or `app="ChatGPT"`; prompt input (`role="textbox"`) accepts headless `uia_set_value` (`clipboard_touched: false`) cleanly.
- **Antigravity & heavy Electron apps (3000–5000+ UIA nodes)**:
  - `gui_extract_text` is fast (`uia_text_pattern`), but broad `gui_find` walks thousands of wrappers. Pass `first=True` and/or `timeout_ms=15000`, or use `gui_ocr_find` (~0.7–1.0 s) for immediate button coordinates.
- **Background GPU / hardware-accelerated browsers**:
  - If `gui_screenshot(window_id=...)` returns `blank_client_warning: true`, focus the window first or capture with `screen=True` + `region`.

## Autonomous self-healing protocol

- **Tier 1 — Automatic in-tool recovery**: DACL self-heal on `AGENT_DESKTOP_HOME`, persistent PowerShell worker auto-respawn on crash/timeout, minimized `auto_restore`, `auto_focus` + `AttachThreadInput`, 8-snapshot LRU + transparent `STALE_REF` re-resolution, Chromium `WM_GETOBJECT` a11y auto-activation, Document-cropped dedup OCR fallback, `0×0` ghost pruning, fuzzy OCR fallback, and transient driver retries.
- **Tier 2 — In-session recovery via `gui_recover`**: kills stuck helpers, recycles the persistent PowerShell worker, cleans stale `%TEMP%\agy_windows_gui` files, clears ref caches, hardens state dir DACL, hot-reloads all helper modules, verifies `WinSta0\Default`, and restores/focuses or relaunches the target app.
- **Tier 3 — Host / OS-level diagnosis**: unlock/dismiss UAC on `locked_or_secure_desktop`; restart `AntigravityWindowsGuiMcp` Scheduled Task if HTTP daemon disconnects or `mcp_server.py` was upgraded.

## Tool reference (29 tools)

| Tool | Purpose |
| --- | --- |
| `gui_doctor` | Desktop session, `IsElevated`, transport, DPI, driver, OCR, `SnapshotOK`, `PowerShellWorker`, `OfficeWorker`/`OfficeSuites`, `BrowserExtension`, & `SafetyOverlay` health |
| `gui_control` | Status, `start_task`/`suspend_task`/`end_task`/`set_task` dual-slot session & focus return, `audit_log`, pause/resume, persisted config, & `test_hud` |
| `gui_recover` | Kill stuck helpers, recycle PS/Office workers, clean temp files, harden DACL, hot-reload modules (preserves user pause & dual-slot focus session), restore/relaunch |
| `gui_list_windows` | 1-call global overview: visible windows (optional EN/ZH `app` filter), foreground window, lease, session focus state, `channels.browser_cdp`, & `channels.office` |
| `gui_window_action` | `launch` (Registry/Start Menu/Store UWP/URI + child-process tree), fast Win32 `focus`, `restore`, `minimize`, `maximize`, `move`, `resize`, `close`, layout & `set_topmost` |
| `gui_screenshot` | Fast clean JPEG (Win32 GDI `BitBlt`), one-call `center=[x, y]` zoom-and-refine (`crop_width`/`crop_height`/`zoom`), external zero-occlusion 4-edge `grid` (`grid_lines=True|False`), `region`, `monitor_index`, `max_width` |
| `gui_extract_text` | Read-only UIA `TextPattern` text & links via warm worker + Chromium a11y wake + Document-cropped dedup OCR |
| `gui_snapshot` | UIA tree for windows or `menu`/`sheet`/`taskbar`/`system-tray`; filters `0×0` ghosts |
| `gui_find` | Targeted UIA search (`timeout_ms=12000`, `limit`, `first`; per-window 8-snapshot LRU, never wipes prior refs) |
| `gui_get` | Read one UIA property (`text`, `value`, `title`, `bounds`, `role`, `states`) |
| `gui_annotate` | Zero-occlusion adaptive UIA/OCR map (true-IoU dedup + SplitButton protection, L-brackets, collision-free badges, `D1/D2` `dense_clusters` + `zoom_params`, Mode B external margin ruler `grid=True, grid_lines=False`) |
| `gui_ocr_find` | Warm dual-pass CJK/EN OCR search (`monitor_index`, `region`) with fuzzy fallback + optional click |
| `gui_find_image` | Optional pure-PIL multi-scale NCC matcher for user-provided templates or repetitive/game loops (for unfamiliar one-off icons, prefer `gui_screenshot(center=[x, y])`) |
| `gui_inspect_point` | Pixel RGB/HEX + neighborhood color, Win32 cursor shape, active caret bounds, & window/class under point |
| `gui_click`, `gui_check` | Headless semantic click / toggle on ref (with transparent `STALE_REF` refresh) |
| `gui_interact` | `hover` (ref or xy), `select`, `expand`, `collapse`, `scroll_to`, `clear` |
| `gui_press` | Full Win32 `SendInput` keys/combos (`action=press/down/up`, `repeat`, `hold_ms`, Win/Media/F1-F24/Numpad) |
| `gui_mouse_click` | Physical click/down/up/move (`left`/`right`/`middle`/`x1`/`x2`, `modifiers`, `ensure_active` click activation guard, popup & multi-monitor safe) |
| `gui_scroll` | Semantic ref scroll or vertical/horizontal mouse wheel with optional `modifiers` (`ctrl`/`shift`) |
| `gui_drag` | Smooth 2-point or multi-point `path` drag between refs or coordinates (`button`, `modifiers`, `duration_ms`) |
| `gui_wait` | Smart waits: `ms`, `title_changed`, `title_contains`, `dialog_appear`, `element_appear`/`gone`, `ocr_appear`/`gone`, `visual_changed`/`stable`, `text`, `menu` |
| `gui_smart_input` | `auto` (UIA→lossless paste), `uia`, `paste`, or `unicode_type` (zero clipboard touch) across ref/xy/active focus |
| `gui_clipboard` | `get`, `get_text`/`set_text`, `get_image`/`set_image`, `set_files`, `get_html`/`set_html`, `get_rtf`/`set_rtf`, `clear` |
| `gui_batch` | 1–25 declarative steps with `on_error='continue'`, `$prev` coordinate/ref chaining, `ocr_click`/`wait_ocr_click`, `keep_session`/`suspend_task`/`end_task`, `screenshot_after` + `screenshot_scope`, merged clipboard & flat actions |
| `gui_script` | Stateful sandboxed Python orchestration (branching, loops, coord math, local filtering, cross-turn variable persistence, `gui.office.*`, <10ms `Esc` abort) |
| `gui_office` | Native Windows Office background COM channel for Excel/Word/PowerPoint (open unsaved docs or `file_path`, read/write/format/replace/insert/slides, zero focus steal or clipboard touch) |
| `gui_system` | Localized shell surfaces, headless WinRT notifications, volume, brightness, virtual desktops, keep-awake, processes, monitors |
| `gui_browser_cdp` | Optional loopback Chrome/Edge hybrid bridge (zero-restart MV3 extension → CDP fallback: tabs, navigate, CSS/Shadow-DOM query/click/fill, text, JS, network, console) |
