<div align="center">
  <img src="assets/logo.png" alt="Windows GUI Automation 插件图标" width="108" />
  <h1>Windows GUI Automation（Antigravity / MCP 插件）</h1>
  <p>
    <strong>27 工具混合架构 Windows 全桌面自动化引擎</strong><br />
    Codex 级截屏隐形安全 HUD 与 Esc 急停 · 双槽智能焦点归还与间隙切窗追踪 · 极简系统托盘 · 四层感知路由 · 常驻 Worker（6–45×）· 纯 PIL 图标匹配 · 可选零依赖 CDP
  </p>
  <p>
    <a href="README.md">English</a> | <strong>简体中文</strong>
  </p>
  <p>
    <a href="https://github.com/ruol1/windows-gui-mcp/actions/workflows/ci.yml"><img src="https://github.com/ruol1/windows-gui-mcp/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
    <a href="https://github.com/ruol1/windows-gui-mcp/releases"><img src="https://img.shields.io/badge/version-2.3.0-2563EB?style=flat-square" alt="版本 2.3.0" /></a>
    <img src="https://img.shields.io/badge/MCP%20Tools-27-059669?style=flat-square" alt="27 个 MCP 工具" />
    <img src="https://img.shields.io/badge/platform-Windows%2010%2F11-0078D6?style=flat-square" alt="Windows 10/11" />
    <img src="https://img.shields.io/badge/deps-Python%203.10%2B%20%7C%20Pillow%20%7C%20mcp%3C2-4F46E5?style=flat-square" alt="极简依赖" />
    <img src="https://img.shields.io/badge/license-MIT-64748B?style=flat-square" alt="MIT 协议" />
  </p>
</div>

---

**`windows-gui`** 是一套面向 [Antigravity](https://antigravity.google) 及任意标准 MCP 客户端的生产级 **Windows 全桌面自动化引擎**。它让 AI Agent 以「语义优先、低 Token、低延迟」的方式可靠操作整个 Windows 桌面——覆盖常规 WinUI/UWP/Tauri/Electron 软件与日常已登录浏览器、无 UIA 控件树的自绘软件（如微信 4.x Qt5、HTML5 `<canvas>`）、Windows 11 原生系统控制、富媒体剪贴板，以及（可选的）管理员权限窗口。

全部 **27 个 MCP 工具** 均在 **零 GPU、零 OpenCV、零 NumPy、零 Playwright** 依赖下运行——仅需 Python 标准库、`Pillow`、`mcp<2`、Windows 原生 Win32/WinRT API 以及上游开源 Rust 引擎 [`vercel-labs/agent-desktop`](https://github.com/vercel-labs/agent-desktop)（由 `scripts/setup.ps1` 自动下载并校验 SHA-256）。

![Windows GUI MCP v2.0 四层感知路由与 6–45× 实测提速对比](docs/images/architecture_benchmarks.png)

---

## 与现有主流方案的核心差异

| 对比维度 | 纯视觉 Computer Use | OmniParser + SoM | Playwright / Browserbase | 原始桌面驱动 / 传统 RPA | **`windows-gui` v2.3（27 工具）** |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **控制边界** | 全桌面（纯像素盲点） | 全桌面 | **仅限浏览器内部** | 全桌面（普通权限） | **全桌面 + 可选管理员 UIPI + Win11 壳层/OS + 富剪贴板 + 可选 CDP** |
| **感知与定位路由** | 100% 原始像素猜坐标 | 额外 GPU YOLO + Caption 模型 | 原生 DOM / CDP | 仅 UIA 树（微信 4.x / Canvas 失效） | **四层路由**：可选 stdlib CDP（穿 Shadow DOM）→ UIA/`TextPattern` → 常驻双通道 OCR → 纯 PIL 3 阶段 NCC 图标匹配与像素探针 |
| **执行延迟与编排** | 1 步 = 1 轮 LLM + 盲 `sleep` | 1 步 = 1 轮 LLM + 视觉推理 | 网页内极快 | 每次冷起子进程（500–2000 ms） | **In-Process + 常驻 PS Worker（6–45× 提速）+ `gui_batch` 单轮最多 25 步宏** |
| **中文 IME 与剪贴板** | 敲键极易被中文输入法搅乱 | 同左 | 网页内原生填值 | 覆盖用户原有剪贴板 | **无头 UIA 直填 → 全格式无损粘贴（含截图/HTML/RTF）→ CJK 自动节流 `KEYEVENTF_UNICODE`** |
| **权限隔离** | 被 UIPI 拦截 | 被 UIPI 拦截 | 不适用 | 被 UIPI 拦截，或提权污染子进程 | **控制面提权（突破 UIPI）+ Win32 Shell 令牌降权（日常软件以普通权限干净启动）** |

![竞品定位象限与三层权限 / HITL 边界](docs/images/comparison_privilege.jpg)

---

## 快速开始

### 环境要求
- **Windows 10 / 11**（x64 或 ARM64）
- **Python 3.10+** 且已加入 `PATH`（`python --version`）
- Windows 自带 PowerShell 5.1+

### 1. 安装插件或独立 MCP 服务

**方式 A — Antigravity CLI 一键安装（Antigravity 用户推荐）：**
```powershell
agy plugin install https://github.com/ruol1/windows-gui-mcp
```

**方式 B — 手动克隆（Antigravity 桌面端 / IDE / 任意 MCP 客户端）：**
```powershell
git clone https://github.com/ruol1/windows-gui-mcp.git "$env:USERPROFILE\.gemini\config\plugins\windows-gui"
```

### 2. 运行一键初始化脚本（默认启用模式 A 常驻后台服务 + 系统托盘）

> 为保持仓库轻量与透明安全，第三方二进制 `agent-desktop.exe` **未直接提交进仓库**。`scripts/setup.ps1` 会自动安装 `mcp<2` 和 `Pillow`，从 `vercel-labs/agent-desktop` 官方 GitHub Release 下载 `v1.3.1` 并校验 SHA-256，随后直接配置**模式 A 常驻本地 HTTP 服务**（含开机登录自启、断电/永不超时、崩溃自动重启四重保障、极简系统托盘图标与开始菜单快捷启动）。

```powershell
cd "$env:USERPROFILE\.gemini\config\plugins\windows-gui"

# 默认（推荐）：提权常驻模式 A（弹一次 UAC；支持管理员窗口 + 系统托盘 + 四重自愈）
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1

# 可选：免 UAC 标准常驻模式 A（不弹 UAC；同样拥有系统托盘与开机自启，不操作管理员窗口）
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Standard

# 可选：纯 Stdio 模式 B（不装后台常驻服务与托盘图标）
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -StdioOnly
```

- 仅监听本地回环 **`127.0.0.1:18765/mcp`**，自动生成 48 位随机 Bearer Token（NTFS 权限仅限当前用户、`Administrators` 与 `SYSTEM`），并拒绝浏览器 `Origin` 防 CSRF；
- 默认通过 Windows 计划任务注册 **4 重可靠保障**（`AtLogOn` 登录自启、`ExecutionTimeLimit=0` 永不超时、`DontStopIfGoingOnBatteries` 拔电不断、`RestartCount=3` 崩溃自动重启），常驻时自带纯 Win32 **极简系统托盘图标**（一键关闭/开启 AI 控屏、切换 Esc 与物理甩鼠模式、查看脱敏操作审计日志、退出后台服务，也可随时从开始菜单重新开启）；
- 提权状态下自动拉起 Chrome、微信、Office、微软商店 UWP 等日常软件时，会通过 Win32 **`CreateProcessWithTokenW`** 借用桌面 Shell 令牌**自动降权回 Medium Integrity（普通权限）**，防止拖拽失效或配置错位；
- 安装完成后在 Antigravity 的 **Customizations → Installed → MCP Servers** 中启用或重启 **Windows GUI Automation** 即可。随时可运行 `.\scripts\uninstall_elevated_service.ps1` 卸载常驻服务并切回 Stdio 模式。

### 通用 MCP 客户端接入（Claude Desktop / Claude Code / Cursor / Codex / Windsurf）

本项目底层是**完全通用的标准 MCP Server**，并不绑定 Antigravity。任何支持 MCP 的 AI 客户端都可以直接连接 `mcp_config.json` 中生成的本地 Streamable HTTP 地址（`http://127.0.0.1:18765/mcp` + `Authorization: Bearer <token>`），或以 Stdio 方式拉起：

```json
{
  "mcpServers": {
    "windows-gui": {
      "command": "python",
      "args": [
        "-X",
        "utf8",
        "C:/path/to/windows-gui-mcp/skills/windows-gui/scripts/mcp_server.py",
        "--transport",
        "stdio"
      ]
    }
  }
}
```

> 小贴士：将仓库中的 `skills/windows-gui/SKILL.md` 一并放进你所用客户端的 Skills / Rules 目录，可让 Agent 自动遵循四层感知路由、宏观 HUD 任务标题与微信/Electron 等应用最佳实践。

---

## 核心能力与实测性能基准

### v1.0 冷启动 vs v2.0 常驻加速实测（Windows 11 · 2560×1600 @ 150% DPI）

v2.0 将 `gui_assist` 改为 **In-Process 进程内直调**（砍掉每次 ~250–350 ms 的 `python.exe` 冷启动），共享具备崩溃自动拉起能力的**常驻热身 PowerShell JSON-RPC Worker**（`win_worker.ps1` / `ps_worker.py`），并用 **Win32 GDI `BitBlt`** 直接拷屏：

| 实测操作 | v1.0 冷子进程基线 | v2.0 常驻 / 进程内实测 | 实测提速 |
| :--- | :---: | :---: | :---: |
| **双通道 WinRT OCR（47 行中文，原图 + 白字掩码）** | ~1,500–2,000 ms | **`152.3 ms`** | **6.1× – 10×** |
| **Core Audio 系统主音量读取（`get_volume`）** | ~800–1,200 ms | **`20.1 ms`** | **~45×** |
| **系统进程快照（`list_processes`）** | ~550 ms | **`24.8 ms`** | **~22×** |
| **WMI 屏幕亮度读取（`get_brightness`）** | ~650 ms | **`93.9 ms`** | **~7×** |
| **全屏 2560×1600 → 1280px JPEG（`screen=True`）** | ~450–600 ms | **`86.3 ms`** (GDI `BitBlt`) | **~6×** |
| **前台窗口裁剪 + 四边标尺 JPEG（`win32_gdi_window`）** | ~1,200 ms | **`191.3 ms`** (GDI 窗口直截) | **~6×** |
| **局部区域截取（弹窗 / 输入框 `region`）** | ~400 ms | **`6.8 – 16.1 ms`** | **~30×** |
| **UIA 文档文本提取（计算器实测）** | `723.5 ms` | **`288.3 ms`** | **2.5×** |
| **Worker 强杀崩溃自愈（`taskkill /F` → 透明重拉）** | N/A | **`493.1 ms`** | **零报错** |

### 全部 27 个 MCP 工具一览（`windows-gui_desktop`）

| 模块分类 | 工具清单 | 核心能力 |
| :--- | :--- | :--- |
| **安全 HUD、托盘与审计** | `gui_control` | Codex 风格截屏隐形（`WDA_EXCLUDEFROMCAPTURE`）磨砂宏观任务胶囊（`start_task`/`suspend_task`/`end_task`/`set_task`）、柔和边缘光晕、平滑光标滑行、**双槽智能焦点归还**（挂起间隙零轮询监听真人切窗、忽略程序弹窗、区分外部等待/用户协助模式、尊重最小化与防打字抢焦）、常驻极简系统托盘、硬件级 `Esc`/`double_esc`/甩鼠急停、持久化偏好与脱敏 `audit_log` |
| **诊断与自愈** | `gui_doctor`, `gui_recover` | 检测 `WinSta0\Default`、权限、DPI、`SnapshotOK`、`PowerShellWorker` 与 `SafetyOverlay`；清理僵死子进程、重启 Worker、两步加固状态目录 DACL、热重载全部模块并完整保留进行中/挂起态双槽焦点会话 |
| **窗口与冷启动** | `gui_list_windows`, `gui_window_action` | 中英文全自动发现（注册表 / 开始菜单 `.lnk` / 商店 UWP / URI）+ **Toolhelp32 子进程树追踪**（支持 30 秒等待与冷启动宽限）；Win32 极速直连 `focus`（游戏/提权窗口在前台亦毫秒切换）；DWM 边框补偿分屏与 `set_topmost` |
| **四层感知路由** | `gui_browser_cdp`, `gui_extract_text`, `gui_snapshot`, `gui_find`, `gui_get`, `gui_annotate`, `gui_ocr_find`, `gui_screenshot`, `gui_find_image`, `gui_inspect_point` | 可选 stdlib RFC 6455 CDP（直穿 Shadow DOM）；UIA `TextPattern` + `WM_GETOBJECT` 唤醒 + 正文裁剪去重 OCR；8 快照 LRU 缓存；纯 PIL 3 阶段 NCC 图标匹配；像素 RGB/光标/插入符探针；前台窗口 GDI 直截（`win32_gdi_window` 兼拍弹窗）+ 四边全屏物理标尺 |
| **全功能 Win32 输入** | `gui_click`, `gui_check`, `gui_interact`, `gui_press`, `gui_mouse_click`, `gui_scroll`, `gui_drag`, `gui_smart_input` | 严格 40B x64 `SendInput` ABI：中键/`x1`/`x2` + 修饰键点击、**点击目标窗口激活护栏**（默认先激活失焦普通窗口防 Qt/Electron 吞首击，跳过弹窗/菜单/壳层）、水平 `HWHEEL`、`Ctrl+滚轮`、多航点折线拖拽 `path`、UIA 直填、无损粘贴、CJK 自动节流 `KEYEVENTF_UNICODE` |
| **条件等待与单轮宏** | `gui_wait`, `gui_batch` | 全模态等待（`title_changed` 0.3ms、`dialog_appear`、`element_appear`/`gone`、`ocr_appear`/`gone`、`visual_changed`/`stable`）；单轮串联 1–25 步，支持**原生 `ocr_click`/`wait_ocr_click`**、`keep_session`/`suspend_task`/`end_task`、批内合并剪贴板备份与 `screenshot_scope="auto"` 自动裁剪窗口标尺图 |
| **OS 控制与富剪贴板** | `gui_system`, `gui_clipboard` | 中英文 Win11 壳层表面、无闪烁无头 WinRT 通知、音量、亮度、虚拟桌面、防休眠、进程与多屏；全格式剪贴板（文本、`PNG`/`CF_DIB` 图像、`CF_HDROP` 文件、`CF_HTML`、`CF_RTF`） |

---

## 实战压测与自动化回归测试

v2.0 已通过**零 UIA / 零文字 / 禁用粘贴 HTML5 `<canvas>` 地狱压测台（`CanvasLab`）**及 **6 类异构桌面技术栈**（微信 4.x Qt 5.15、Codex MSIX/UWP、Clash Verge Tauri/WebView2、Antigravity 5,000+ 节点重型 Electron、Chrome 158 CDP、高权限系统工具）全链路实机验证，完整报告见 [docs/TEST_REPORT_v2.md](docs/TEST_REPORT_v2.md)。

![v2.0 实战压测与六类异构桌面栈验收矩阵](docs/images/eval_matrix.png)

随时可运行零外部测试依赖的自动化回归套件（**40/40 测试约 16 秒全绿**，含 Google Antigravity 插件 Schema 与 `PLUGIN_DATA` 严格合规校验、`WDA_EXCLUDEFROMCAPTURE` 多轮连续控屏会话 HUD 与看门狗、双槽智能焦点归还与挂起间隙真人切窗追踪/防抢焦、批内 `ocr_click`/`wait_ocr_click`、点击激活护栏、子进程树启动与极速聚焦、200ms 平滑光标滑行与落点停顿、中/英双语纯 Win32 系统托盘、隐私脱敏审计日志轮转、物理/注入 `Esc`/`double_esc`/`mouse_override` 钩子、CJK 自动节流、Worker 强杀自愈与内置 Mock RFC 6455 CDP 服务器）：

```powershell
# 离线单元测试 + 集成测试 + Worker 强杀自愈 + Mock RFC 6455 CDP 验证
python -X utf8 tests/run_tests.py

# 追加真实无头 Chrome/Edge CDP 端到端测试（直穿 Shadow DOM + 中文 Input.insertText）
python -X utf8 tests/run_tests.py --live-cdp
```

---

## 安全机制与人机协同（HITL）红线

- **强锁本地回环与鉴权**：可选 Streamable HTTP 服务（`127.0.0.1:18765`）与 `gui_browser_cdp` 均严格限制本机回环地址，HTTP 层启用 48 位 Bearer Token 并拦截跨站 `Origin`。
- **防止权限扩散**：提权守护进程拉起普通应用时主动通过 Win32 Shell 令牌降权至 `Medium Integrity`，并对私有状态目录执行两步 NTFS DACL 加固。
- **严守人机接管墙**：内置 Agent 规范（`skills/windows-gui/SKILL.md`）明确禁止绕过 Windows UAC 安全桌面、验证码（CAPTCHA）、账号 2FA 登录及支付确认页面，遇到上述边界立即暂停交还人类操作。

---

## 开源协议与致谢

- **开源协议**：[MIT License](LICENSE) — Copyright (c) 2026 [Ye Qiu / 邱野 (`ruol1`)](https://github.com/ruol1)。
- **上游致谢**：底层桌面无障碍驱动基于 [`vercel-labs/agent-desktop`](https://github.com/vercel-labs/agent-desktop)（**Apache-2.0** 协议），由 `scripts/setup.ps1` 直接从官方 Release 拉取并校验。
- 完整版本演进日志请见 [CHANGELOG.md](CHANGELOG.md)。
