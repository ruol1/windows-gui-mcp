# Windows GUI MCP 使用文档（v2.5.0）

> [English](USER_GUIDE.md) | **简体中文** · 返回 [README](../README_zh.md)

本文档说明 `windows-gui-mcp` 的安装部署、多客户端接入、可选浏览器桥接扩展、状态浮层与中断机制、核心能力以及日常维护方法。

---

## 目录

1. [快速开始](#一快速开始)
2. [多客户端配置与技能同步](#二多客户端配置与技能同步)
3. [可选 Chrome / Edge 浏览器桥接扩展](#三可选-chrome--edge-浏览器桥接扩展)
4. [状态提示胶囊、系统托盘与中断机制](#四状态提示胶囊系统托盘与中断机制)
5. [核心能力与典型场景](#五核心能力与典型场景)
6. [安装验证与本地维护](#六安装验证与本地维护)
7. [常见问题与安全边界](#七常见问题与安全边界)

---

## 一、快速开始

### 环境要求
- **操作系统**：Windows 10 / 11（x64 或 ARM64）
- **Python**：3.10 及以上（已加入 `PATH`，可执行 `python --version`）
- **运行时依赖**：仅 `mcp<2` 与 `Pillow`（不依赖 GPU、OpenCV、NumPy、Playwright、Node 或第三方 Office 解析库）

### 运行模式对比

| 模式 | 适用场景 | 系统托盘与开机自启 | 管理员窗口操作 | UAC 授权 |
| :--- | :--- | :---: | :---: | :---: |
| **提权常驻模式（默认）** | 需操作任务管理器、安装器等高权限窗口 | 支持 | 支持 | 安装时 1 次 |
| **标准常驻模式（`-Standard`）** | 常规桌面与办公软件操作，不需要提权 | 支持 | 不支持 | 无 |
| **纯 Stdio 模式（`-StdioOnly` / `uvx`）** | 单客户端按需拉起，不驻留后台进程 | 不支持 | 不支持 | 无 |

> 在提权常驻模式下，通过 `gui_window_action(action="launch")` 启动 Chrome、Office、微信等常规应用，以及附着普通权限 Office 窗口时，服务端会通过桌面 Shell 令牌降权至 `Medium Integrity`，避免高权限进程引发拖拽失效或配置目录隔离。

### 安装方式 1：源码克隆 + 初始化脚本（推荐）

```powershell
git clone https://github.com/ruol1/windows-gui-mcp.git "$env:USERPROFILE\windows-gui-mcp"
cd "$env:USERPROFILE\windows-gui-mcp"

# 安装 Python 依赖、校验下载 agent-desktop.exe、注册本地 HTTP 常驻服务并配置已检测到的 MCP 客户端
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -AllClients
```

常用参数：
- `-Standard`：安装非提权常驻服务（无 UAC 弹窗）
- `-StdioOnly`：仅安装依赖与驱动，不注册后台常驻服务
- `-DryRun`：仅输出拟执行操作，不修改任何文件

### 安装方式 2：`uvx` 直接启动

在已安装 `uv` 的环境中，无需克隆仓库，直接在 MCP 客户端配置中声明以下条目。首次启动时会自动从官方 Release 拉取并校验 SHA-256 的 `agent-desktop.exe` 至 `%LOCALAPPDATA%\windows-gui-mcp\bin`：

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

### 安装方式 3：Antigravity 插件安装

```powershell
agy plugin install https://github.com/ruol1/windows-gui-mcp
cd "$env:USERPROFILE\.gemini\config\plugins\windows-gui"
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

---

## 二、多客户端配置与技能同步

`scripts/setup.ps1` 支持自动扫描本机已安装的 MCP 客户端，完成服务注册并同步 `skills/windows-gui/SKILL.md`：

| 客户端 | MCP 配置文件路径 | `SKILL.md` 同步路径 |
| :--- | :--- | :--- |
| **Antigravity** | `%USERPROFILE%\.gemini\config\mcp_config.json` | `%USERPROFILE%\.gemini\config\skills\windows-gui\SKILL.md` |
| **Codex** | `%USERPROFILE%\.codex\config.toml` | `%USERPROFILE%\.codex\skills\windows-gui\SKILL.md` |
| **Claude Desktop / Code** | `%APPDATA%\Claude\claude_desktop_config.json` | `%USERPROFILE%\.claude\skills\windows-gui\SKILL.md` |
| **Cursor** | `%USERPROFILE%\.cursor\mcp.json` | `%USERPROFILE%\.cursor\skills\windows-gui\SKILL.md` |
| **Windsurf** | `%USERPROFILE%\.codeium\windsurf\mcp_config.json` | `%USERPROFILE%\.codeium\windsurf\skills\windows-gui\SKILL.md` |

### 常用配置命令

```powershell
# 预览目标路径与操作，不写入文件
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -AllClients -DryRun

# 仅更新指定客户端配置与 SKILL.md（跳过依赖、驱动及后台服务安装）
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ClientsOnly -Clients antigravity,codex

# 跳过 SKILL.md 同步，仅写入 MCP 配置
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ClientsOnly -AllClients -SkipSkill

# 校验依赖与驱动状态并执行自检
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Repair

# 完整卸载（移除后台服务、各客户端 windows-gui 条目及已同步的 SKILL.md）
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Uninstall -AllClients

# 仅移除指定客户端条目，保留本地后台服务
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Uninstall -ClientsOnly -Clients antigravity
```

> **配置保护**：修改任何既有配置文件前，脚本会在同目录生成带时间戳的备份（如 `config.toml.bak.20261209-012751`），并采用增量合并策略，保留原有其他 MCP 服务配置。若检测到 Antigravity 已安装插件版 `windows-gui`，脚本会自动跳过重复写入全局 `SKILL.md` 并输出提示。

---

## 三、可选 Chrome / Edge 浏览器桥接扩展

未安装浏览器扩展时，所有桌面能力照常运行（自动使用 CDP / UIA / OCR）。如需在不带 `--remote-debugging-port` 重启日常浏览器的前提下进行后台标签页读写与 DOM 操作，可加载项目内置的 Manifest V3 扩展。

### 安装步骤
1. 打开 `chrome://extensions`（Edge 为 `edge://extensions`），开启**开发者模式**。
2. 点击**加载已解压的扩展程序**，选择 `<仓库目录>\extensions\browser-bridge`。
3. 复制常驻服务生成的 48 位本地 Bearer Token 至剪贴板：
   ```powershell
   (Get-Content "<仓库目录>\http_token.txt" -Raw).Trim() | Set-Clipboard
   ```
4. 点击扩展图标打开配置弹窗：
   - 勾选右上角 **`Enable`**；
   - `Local MCP Daemon URL` 保持默认 `http://127.0.0.1:18765`；
   - 将口令粘贴至 **`Bearer Token`**；
   - 点击 **`Save & Connect`**。

### 状态指示与行为特性
- **绿色 `ON` 徽章**：与本地常驻服务连接正常；可点击 **`Test`** 验证连通性与当前标签页数量。
- **红色 `!` 徽章**：本地 HTTP 服务未运行或 Token 校验失败。
- **断开回落**：取消勾选 `Enable` 或卸载扩展后，`gui_browser_cdp` 在 `<0.1 ms` 内自动回落至 CDP / UIA / OCR，不产生阻塞或报错。
- **休眠标签页自动唤醒**：访问被 Chrome 内存节省程序置为休眠态（`discarded`）的后台标签页时，扩展会自动在后台重载唤醒后再执行读取或交互，不切换活动标签页且不抢占前台焦点。
- **回环鉴权边界**：服务端 `/ext/*` 接口严格限定 `127.0.0.1`、Bearer Token 与 `chrome-extension://` / `extension://` 来源，拒绝所有网页 `Origin` 请求；态势总览接口自动剔除 URL 查询参数。

---

## 四、状态提示胶囊、系统托盘与中断机制

全部屏幕浮层（顶部胶囊、屏幕边缘微光与点击涟漪）均启用了 Win32 `WDA_EXCLUDEFROMCAPTURE` 与点击穿透标志（`WS_EX_TRANSPARENT | WS_EX_NOACTIVATE`）：人眼可见，在 `BitBlt` / `PrintWindow` 截屏、OCR 与图像匹配中完全不可见。

![桌面状态胶囊中英文对照图例](images/hud_pills_legend.png)

### 1. 胶囊状态说明

| 胶囊样式 | 触发条件 | 边缘微光与桌面租约 | 显示周期 |
| :--- | :--- | :---: | :--- |
| **珠白点 · `AI 控制中 \| <任务> \| [Esc] 停止`** | 执行物理鼠标、键盘或前台窗口操控 | 暖金色边缘微光 + FIFO 桌面租约 + 武装物理 `Esc` 钩子 | 单步操作结束约 2.2 s 淡出；连续多轮会话期间常亮，调用 `end_task` 时平滑淡出 |
| **青蓝点 · `AI 正在后台操作 Chrome \| 不影响当前使用`** | 通过浏览器扩展或 CDP 执行后台写操作（Edge 显示 `Edge`） | 无边缘微光、不占桌面租约、不挂键盘钩子 | `0.25 s` 淡入 → `3.25 s` 停留 → `0.80 s` 淡出；按应用 30 s 滑动冷却，单次连续流程仅提示 1 次 |
| **青蓝点 · `AI 正在后台编辑 Excel / Word / PowerPoint \| 不影响当前使用`** | 通过原生 Office COM 修改桌面上**已打开**的 Office 文档 | 无边缘微光、不占桌面租约、不挂键盘钩子 | 同上（4.3 s 一次性提示；后台静默读写未打开的本地磁盘文件时不弹出提示） |
| **琥珀点 · `已关闭控屏 \| [Ctrl+Alt+R] 开启`** | 物理 `Esc`、物理甩鼠接管或托盘手动关闭控屏 | 琥珀色短时提示微光 | 物理 `Esc`/甩鼠触发 6 s 自动复位拦截窗；手动暂停保持锁定直至显式恢复 |
| **翡翠绿点 · `已开启控屏`** | 通过 `Ctrl+Alt+R`、托盘菜单或 `gui_control(action="resume")` 恢复 | 翡翠绿短时提示微光 | 约 1.5 s 后淡出 |

### 2. 硬件级中断与接管机制
- **物理 `Esc` 急停**：低级键盘钩子严格校验 `LLKHF_INJECTED == 0`，仅响应物理按键，不受 AI 模拟输入干扰。触发后 `<1 ms` 中断正在执行的等待、宏、脚本与拖拽，自动释放按住的修饰键。
- **防误触模式**：支持 `esc`（默认单击）、`double_esc`（600 ms 双击，适配中文 IME / Vim 场景）与 `off`，可通过托盘菜单或 `gui_control(action="configure")` 持久化修改。
- **物理甩鼠接管**：可选开启 `mouse_override`，控屏期间物理鼠标移动超过阈值（默认 180 px）即刻中断。
- **平滑滑行与点击反馈**：物理点击默认采用 200 ms ease-out 滑行 + 200 ms 可中断停顿 + 30 fps 落点涟漪。

### 3. 系统托盘（常驻 HTTP 模式）
- **图标状态**：彩色表示服务正常且允许操控；去饱和灰化并带琥珀角标表示已暂停操控。
- **右键菜单**：提供启停控屏、物理甩鼠开关、「停止电脑操控」单选子菜单、打开脱敏审计日志（`audit.jsonl`）以及退出后台服务。
- **快捷重启**：退出后可通过 Windows 开始菜单中的 **Windows GUI MCP** 快捷方式重新启动。

---

## 五、核心能力与典型场景

1. **原生 Office 后台结构化通道（`gui_office` / `gui.office.*`）**
   - 基于 Windows 原生 COM，无需安装 Office Add-in 或第三方库，直接读写、格式化已打开（含未保存）或磁盘上的 Excel、Word、PowerPoint 文件。
   - 全程不抢占前台焦点、不触碰系统剪贴板、不阻塞桌面鼠标租约；已打开窗口的修改默认保留在窗口内待审阅，磁盘文件静默写入模式在完成后自动保存并释放 COM 进程。
2. **有状态受限脚本编排（`gui_script`）与容错批处理（`gui_batch`）**
   - `gui_script` 在按会话隔离的受限 Python 沙箱内执行条件分支、翻页循环、坐标运算与本地数据筛选，仅返回精简 JSON 结果，变量跨轮持久保留，内置 `timeout_s`、`max_actions` 与 `<10 ms` `Esc` 中断守卫。
   - `gui_batch` 支持 1–25 步声明式连招、单步 `on_error="continue"`、`$prev` 坐标/引用传递及原生 `ocr_click` / `wait_ocr_click`。
3. **外置零遮挡标尺与局部放大（`gui_screenshot` / `gui_annotate`）**
   - `grid=True` 在图像外围扩展深色四边坐标框，原 UI 画面 0 像素遮挡，坐标与物理像素 1:1 映射（支持负坐标多屏）。
   - `gui_screenshot(center=[x, y])` 通过 Win32 GDI `BitBlt` 在 ~15–30 ms 内输出 2×–4× 局部放大图；`gui_annotate` 支持真 IoU 去重与 `D1/D2` 密集图标区放大自解簇。
4. **多会话桌面租约与双槽焦点归还**
   - 只读感知工具通过线程池并发执行，互不阻塞；桌面写操作按 `session_id` FIFO 排队获取独占租约，超时返回结构化 `DESKTOP_BUSY`。
   - 调用 `suspend_task` 挂起长耗时外部任务或人工验证时立即释放租约并卸载 `Esc` 钩子，零轮询监听间隙内真实用户切窗，任务结束时优先回归用户最新活动窗口（尊重最小化窗口，用户 800 ms 内正在键鼠输入时主动让路）。
5. **跨技术栈适配与系统控制（`gui_system` / `gui_clipboard`）**
   - 覆盖 WinUI、UWP/Store、Tauri/WebView2、重型 Electron、Qt 自绘（如微信 4.x）及无 UIA Canvas；提供系统音量、亮度、虚拟桌面、防休眠、无头 WinRT 通知及多格式无损剪贴板（文本、PNG/DIB、文件、HTML、RTF）。

---

## 六、安装验证与本地维护

### 安装验证清单
1. **常驻服务状态**：确认系统托盘出现 `Windows GUI MCP` 图标（或 Stdio 模式下跳过此项）。
2. **客户端工具挂载**：在 Antigravity（`Customizations -> MCP Servers`）、Codex 或其他客户端中确认 `windows-gui` 已连接并暴露 **29 个工具**。
3. **健康检查调用**：在客户端中调用 `gui_doctor` 或 `gui_list_windows(include_context=True)`，确认返回 `Passed: true`、显示器分辨率、已安装 Office 套件及 `BrowserExtension` 连接状态。

### 本地代码修改后的生效方式

| 修改范围 | 生效操作 |
| :--- | :--- |
| 辅助模块与脚本（`gui_overlay.py`、`win_office.py`、`gui_script.py`、`gui_assist.py`、`win_worker.ps1` 等） | 调用 `gui_recover(reload_scope=True)` 即可在进程内热重载模块并回收 Worker，无需重启后台服务 |
| 主入口 `mcp_server.py` | 托盘右键退出后台服务后从开始菜单重启（或管理员 PowerShell 执行 `Stop-ScheduledTask -TaskName AntigravityWindowsGuiMcp; Start-ScheduledTask -TaskName AntigravityWindowsGuiMcp`）；若增删工具或修改 Schema，同步刷新客户端 MCP 列表 |
| 浏览器扩展 `extensions/browser-bridge/` | 在 `chrome://extensions` 点击该扩展卡片的刷新按钮 |
| 技能文档 `skills/windows-gui/SKILL.md` | 执行 `powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ClientsOnly -AllClients` 同步至已配置客户端 |

---

## 七、常见问题与安全边界

- **运行 `setup.ps1 -Clients antigravity` 后，Antigravity 的 Plugins 列表中未显示该项**
  - `setup.ps1` 将其注册为全局 MCP 服务（`~/.gemini/config/mcp_config.json`）与全局 Skill（`~/.gemini/config/skills/windows-gui/SKILL.md`），需在 **Customizations → MCP Servers** 与 **Skills** 中查看，与插件模式功能一致。
- **`agent-desktop.exe` 缺失或被安全软件拦截**
  - 运行 `.\scripts\setup.ps1 -ForceDownload` 重新拉取并校验 SHA-256；若被杀毒软件隔离，可将 `skills\windows-gui\bin\agent-desktop.exe` 或 `%LOCALAPPDATA%\windows-gui-mcp\bin\agent-desktop.exe` 加入信任目录。
- **浏览器扩展显示红色 `!` 无法连接**
  - 确认本地常驻 HTTP 服务已启动（`127.0.0.1:18765`），并核对扩展弹窗内填写的 Bearer Token 与当前 `http_token.txt` 一致。
- **安全与人机协同（HITL）边界**
  - HTTP 与浏览器桥接严格绑定本机回环并启用 48 位随机 Bearer Token，状态目录自动执行两步 NTFS DACL 加固；
  - `SKILL.md` 明确约束禁止绕过 Windows UAC 安全桌面、CAPTCHA 验证码、账号 2FA 登录及支付确认页，触及上述边界须暂停交由人工完成；
  - 所有变更类操作记录至 `<state_dir>/audit.jsonl`（满 1 MB 自动轮转），输入正文、剪贴板内容、密码及 URL 查询参数均自动脱敏。
