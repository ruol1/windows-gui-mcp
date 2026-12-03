# `windows-gui` v2.0.0 Comprehensive Verification & Stress-Test Report

> **Environment**: Windows 11 (`zh-Hans-CN`) | 2560×1600 @ 150% DPI (144 dpi) | Python 3.13 (Pillow 12.2.0, zero NumPy/OpenCV) | `windows-gui_desktop` MCP (**26 tools**, elevated Streamable HTTP daemon `AntigravityWindowsGuiMcp`, `agent-desktop 1.3.1`).  
> **Dates**: 2026-12-03 – 2026-12-04.

---

## 1. Test Coverage Summary (Two Full Rounds)

| Round | Scope | Outcome |
| :--- | :--- | :--- |
| **Round 1 (Baseline v1.0, 23 tools)** | Edge/Chrome HTML5 bench, Notepad (WinUI), Calculator (UWP), Paint (Canvas + `CF_DIB`), Explorer, Task Manager (Elevated Admin / UIPI), Windows Settings (`ms-settings:display`), Antigravity (Electron), Win11 Shell & Clipboard | Exposed **2 P0** (DACL refusal, `win_uia_text.ps1` unary-comma bug) + **5 P1/P2** bugs; defined 6-group roadmap |
| **Round 2 (Upgraded v2.0, 26 tools)** | Pure zero-text / zero-UIA `<canvas>` stress bench (`CanvasLab`), all 26 MCP tools live on elevated daemon, **WeChat 4.x (`Weixin.exe`)**, **Codex (`ChatGPT.exe` / `OpenAI.Codex`)**, **Clash Verge (Tauri/WebView2)**, **Antigravity (Electron)**, performance benchmarks, and 20-test automated regression suite + real headless Chrome CDP E2E | All 6 groups verified live; caught & fixed 4 real-world edge cases (`pyr=4` flat icon plateau, alpha bleed, `codex`/`clash-verge` resolution, Antigravity `gui_find` timeout & background GPU blank frame detection); **20/20 regression tests pass in 4.27s** |

---

## 2. Pure Zero-Text & Zero-UIA `<canvas>` Stress Bench (`CanvasLab`)

Rendered in Edge `--app` frameless mode with **0 DOM text nodes, 0 `<button>`/`<input>` elements, 0 `aria-label`s**, and explicit `Ctrl+V` blocking:

| Capability Tested | Tool(s) | Result & Evidence |
| :--- | :--- | :--- |
| **Unlabeled icon matching & click** | `gui_find_image` | Independently PIL-drawn templates matched live Edge canvas: `Play ▶` (`score=0.9432`, `227 ms`), `Gear ⚙` (`72×72`, `score=0.9359`, `320 ms`), pure-canvas modal `Close ×` (zero HWND, `score=0.8937`, `334 ms`) |
| **Pixel color & cursor shape probing** | `gui_inspect_point` | LED #1 `#EF4444 → #22C55E`; LED #2 `#475569 → #06B6D4`; modal `#F59E0B`; hover cursor shapes accurately identified as `hand`, `cross`, and `ibeam` |
| **Visual stability wait** | `gui_wait(visual_stable)` | Waited for 700ms progress animation to settle (`mad=0.0`, `changed_ratio=0.0`) |
| **Full Win32 mouse/drag/wheel** | `gui_drag`, `gui_mouse_click`, `gui_scroll` | 4-waypoint `path` zigzag (36 samples), right-click, `Ctrl+Click`, and `Ctrl+Wheel` zoom all verified visually |
| **Zero-clipboard typing + OCR wait** | `gui_smart_input(mode="unicode_type")`, `gui_wait(ocr_appear)` | Typed `Canvas直打2026!` into non-DOM canvas listener ignoring `Ctrl+V` in **`91.3 ms`** (`clipboard_touched: false`), detected by `ocr_appear` in `772.5 ms` |

---

## 3. Desktop Application Compatibility Matrix (v2.0 Live)

| Application (UI Framework) | UIA Tree & Refs | Text Extraction (`gui_extract_text`) | Visual / OCR / Icon / Input Verification | Status |
| :--- | :--- | :--- | :--- | :---: |
| **WeChat 4.x** (`Weixin.exe`, `Qt51514QWindowIcon`) | **0 UIA children** (`ref_count=0` even with `force_electron_a11y=True`) | Auto-fallback to deduped warm WinRT OCR (`1.35 s`, zero dark-mode duplication) | `gui_annotate` auto-triggers OCR (`947 ms`, 48 boxes); `gui_ocr_find("搜索")` (`738 ms`); `gui_inspect_point` detects `ibeam` input area; File Transfer draft tested with both `unicode_type` (`81 ms`) and lossless `paste` (`771 ms`, clipboard restored) verified via region OCR (`354 ms`); unlabeled emoji icon matched by `gui_find_image` with **0 px error** (`score=0.9945`, `333 ms`) | **Pass** (full visual + input pipeline) |
| **Codex** (`ChatGPT.exe` / MSIX `OpenAI.Codex_2p2nqsd0c76g0!App`) | **80 UIA refs** (depth-29 prompt `textfield` found via `gui_find`) | Native `uia_text_pattern` (`789 ms`) | Launched via `shell:AppsFolder` (`codex` & `ChatGPT` both resolve); prompt box accepted **headless `uia_set_value`** (`clipboard_touched: false`) with Chinese + Emoji + exact `gui_get` readback & clean clear | **Pass** |
| **Clash Verge** (`clash-verge.exe`, Tauri + WebView2) | **30 UIA refs** at depth 14; headless background `gui_click` + cross-snapshot 8-LRU verified | Native `uia_text_pattern` in background (`539 ms` Home, `219 ms` Logs) | `clash-verge` & `clash verge` both resolve & filter cleanly; zero focus stealing required | **Pass** |
| **Antigravity** (`Antigravity.exe`, heavy Electron) | 3,300–5,068 nodes, raw depth 42; `gui_find` upgraded with `timeout_ms=12000` (max `60000`) + `first`/`limit` | Native `uia_text_pattern` (`truncated: true` accurate, 25 links extracted) | `gui_ocr_find` (`1.0 s`), `gui_list_windows(app="反重力")` & `launch_executable("反重力")` verified | **Pass** |
| **Task Manager** (Elevated Admin), **Notepad** (WinUI), **Calculator** (UWP), **Paint**, **Explorer**, **Edge / Chrome** | Full UIA Refs (DACL fixed) + UIPI elevation bypass | Warm UIA `TextPattern` & `uia_tree` (`288 ms` warm Calculator) | 10-step `gui_batch` (`launch` → `snap_left` → `snap_right` → `center` → `set_topmost` → `extract_text` → `keep_awake` → `close`) completed in **`2.02 s`** | **Pass** |

---

## 4. Performance Benchmarks (v1.0 Cold Subprocess vs v2.0 Warm Worker + In-Process)

| Operation | v1.0 Baseline | v2.0 Measured | Speedup |
| :--- | :---: | :---: | :---: |
| Dual-pass WinRT OCR (47 Chinese lines, normal + white_text) | ~1,500–2,000 ms (`934.6 ms` single-py) | **`152.3 ms`** | **6.1× – 10×** |
| Core Audio Master Volume (`get_volume`) | ~800–1,200 ms | **`20.1 ms`** | **~45×** |
| WMI Display Brightness (`get_brightness`) | ~650 ms | **`93.9 ms`** | **~7×** |
| Process List (`list_processes`) | ~550 ms | **`24.8 ms`** | **~22×** |
| Full-screen 2560×1600 → 1280px JPEG (`gui_screenshot(screen=True)`) | ~450–600 ms | **`86.3 ms`** (GDI `BitBlt`) | **~6×** |
| Cropped region capture (`gui_screenshot(screen=True, region=...)`) | ~400 ms | **`6.8 – 16.1 ms`** | **~30×** |
| Live daemon UIA text extraction (Calculator) | `723.5 ms` (cold) | **`288.3 ms`** (warm) | **2.5×** |
| Worker crash recovery (`taskkill /F` → transparent respawn) | N/A | **`493.1 ms`** auto-respawn | Zero error |

---

## 5. Automated Regression Suite

Run anytime after code changes:

```powershell
# Offline unit + integration + worker crash-recovery + mock RFC 6455 CDP server (20 tests, ~4.3s)
python -X utf8 tests/run_tests.py

# Include real headless Chrome/Edge CDP E2E (Shadow DOM + Chinese Input.insertText + trusted click)
python -X utf8 tests/run_tests.py --live-cdp
```

Latest verified result:
- **20/20 unit & integration tests**: `OK` (`4.272 s`)
- **Live headless Chrome CDP E2E** (`Chrome/158.0.8127.89`): `[PASS]` (Shadow DOM `#shadowBtn` matched, Chinese `Input.insertText` + trusted mouse click verified `GREET:中文CDP测试`, links & resource timings verified).
