# Windows GUI MCP 使用指南（v2.5.0）

> [English](USER_GUIDE.md) | **简体中文** · 返回 [项目首页](../README_zh.md)

本指南面向日常使用者与开发者，按**「安装上手 → 多客户端接入 → 浏览器轻扩展 → 胶囊/托盘/急停含义 → 核心能力速查 → 日常维护与排障」**的顺序梳理 `windows-gui-mcp` 的全部常用功能，帮助你 3 分钟内顺手用起来。

---

## 目录

1. [快速开始（3 种安装方式）](#一快速开始3-种安装方式)
2. [多客户端自动配置与技能同步](#二多客户端自动配置与技能同步)
3. [可选 Chrome / Edge 浏览器轻扩展安装](#三可选-chrome--edge-浏览器轻扩展安装免重启后台控网页)
4. [桌面胶囊、光晕、系统托盘与急停完全指南](#四桌面胶囊光晕系统托盘与急停完全指南)
5. [六大核心场景怎么用最顺手](#五六大核心场景怎么用最顺手)
6. [如何判断安装成功 & 日常维护](#六如何判断安装成功--日常维护)
7. [常见问题（FAQ）与安全红线](#七常见问题faq与安全红线)

---

## 一、快速开始（3 种安装方式）

### 环境要求
- **系统**：Windows 10 / 11（x64 或 ARM64）
- **Python**：3.10 及以上且已加入 `PATH`（命令行运行 `python --version` 可见版本号）
- **依赖**：极简零重依赖——仅需 `mcp<2` 与 `Pillow`（无需 GPU、OpenCV、NumPy、Playwright、Node 或第三方 Office 库）

### 运行模式怎么选？

| 运行模式 | 适用人群 | 是否有系统托盘 & 开机自启 | 能否操作管理员窗口 | 是否需要 UAC 弹窗 |
| :--- | :--- | :---: | :---: | :---: |
| **提权常驻模式（默认推荐）** | 日常主力用户（需操控任务管理器、安装程序、高权限软件） | ✅ 有 | ✅ 支持 | 仅安装时弹 1 次 |
| **免 UAC 常驻模式（`-Standard`）** | 不想弹管理员授权、只操作普通办公软件的用户 | ✅ 有 | ❌ 跳过 | 0 次 |
| **纯 Stdio 模式（`-StdioOnly` / `uvx`）** | 临时尝鲜或只需要单客户端随启随关 | ❌ 无 | ❌ 跳过 | 0 次 |

> 说明：即使选择**提权常驻模式**，当 AI 帮你自动打开 Chrome、微信、Office 等日常软件时，服务仍会通过 Windows 桌面 Shell 令牌**自动降权回普通用户权限（Medium Integrity）**，不会出现管理员软件无法拖拽文件或配置文件错位的问题。

### 方式 1：克隆仓库 + 一键脚本安装（推荐，支持常驻服务与多客户端）

```powershell
# 1. 克隆到任意顺手的目录
git clone https://github.com/ruol1/windows-gui-mcp.git "$env:USERPROFILE\windows-gui-mcp"
cd "$env:USERPROFILE\windows-gui-mcp"

# 2. 一键安装依赖、校验下载底层驱动、注册常驻服务，并自动配置本机已装 AI 客户端
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -AllClients
```

- 不想弹 UAC：在命令末尾加 `-Standard`；
- 不装后台服务：在命令末尾加 `-StdioOnly`；
- 只想先预览会改哪些文件而不真正写入：加 `-DryRun`。

### 方式 2：`uvx` 一行命令零配置拉起（适合快速试用）

如果电脑装了 `uv`（`uvx`），无需克隆仓库，直接把下面配置写入任意支持 MCP 的客户端即可；首次运行时会自动下载并校验 SHA-256 的底层驱动到 `%LOCALAPPDATA%\windows-gui-mcp\bin`：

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

### 方式 3：Antigravity 插件命令安装

```powershell
agy plugin install https://github.com/ruol1/windows-gui-mcp
cd "$env:USERPROFILE\.gemini\config\plugins\windows-gui"
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

---

## 二、多客户端自动配置与技能同步

`scripts/setup.ps1` 支持自动发现、备份并配置 **5 大主流 AI 客户端**，同时把操作攻略 `SKILL.md` 一并同步到对应技能目录，让不同客户端里的 AI 都能自动掌握避坑策略（如优先走 Office 后台通道、微信跳过 UIA、局部放大找小图标等）：

| 客户端 | 写入的 MCP 配置文件 | 同步的技能文档（`SKILL.md`） |
| :--- | :--- | :--- |
| **Antigravity** | `%USERPROFILE%\.gemini\config\mcp_config.json` | `%USERPROFILE%\.gemini\config\skills\windows-gui\SKILL.md` |
| **Codex** | `%USERPROFILE%\.codex\config.toml` | `%USERPROFILE%\.codex\skills\windows-gui\SKILL.md` |
| **Claude Desktop / Code** | `%APPDATA%\Claude\claude_desktop_config.json` | `%USERPROFILE%\.claude\skills\windows-gui\SKILL.md` |
| **Cursor** | `%USERPROFILE%\.cursor\mcp.json` | `%USERPROFILE%\.cursor\skills\windows-gui\SKILL.md` |
| **Windsurf** | `%USERPROFILE%\.codeium\windsurf\mcp_config.json` | `%USERPROFILE%\.codeium\windsurf\skills\windows-gui\SKILL.md` |

### 常用一键命令速查

```powershell
# 只预览，不改任何文件
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -AllClients -DryRun

# 指定只配置 Antigravity 和 Codex（若后台服务已装好，加 -ClientsOnly 1 秒完成且不弹 UAC）
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ClientsOnly -Clients antigravity,codex

# 体检修复依赖与驱动
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Repair

# 干净卸载（移除后台服务、所有客户端配置与 SKILL.md，不删原有其他 MCP 配置）
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Uninstall -AllClients

# 仅从某个客户端移除配置（保留后台服务）
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Uninstall -ClientsOnly -Clients antigravity
```

> **安全保护**：脚本在修改任意已存在的配置文件前，都会先在同目录下自动创建带时间戳的备份文件（例如 `config.toml.bak.20261209-012751`），并且采用增量合并写入，绝不覆盖你原有的其他 MCP 工具。如果 Antigravity 已以插件形式安装了 `windows-gui`，脚本会自动跳过重复写入全局 `SKILL.md` 并给出提示。

---

## 三、可选 Chrome / Edge 浏览器轻扩展安装（免重启后台控网页）

默认情况下不装任何浏览器扩展也能正常使用（自动走 UIA / OCR / 截屏）。但如果你希望 AI **不重启你日常已登录的 Chrome / Edge、不切到前台、不抢鼠标**，就能直接后台列出所有标签页、读取后台网页正文/超链接、穿透 Shadow DOM 点击填表，可以花 30 秒加载自带的极简 Manifest V3 扩展：

### 1. 加载扩展程序
1. 在 Chrome 地址栏输入 `chrome://extensions`（Edge 输入 `edge://extensions`）并回车；
2. 打开页面中的 **开发者模式（Developer mode）**；
3. 点击 **加载已解压的扩展程序（Load unpacked）**，选择仓库内的：
   ```text
   <仓库目录>\extensions\browser-bridge
   ```
4. 建议点击浏览器工具栏的拼图图标，把 **Windows GUI MCP Bridge** 固定到工具栏方便随时开关。

### 2. 复制本机口令并连接
在 PowerShell 里执行一行命令，把常驻服务自动生成的 48 位随机口令复制到剪贴板：
```powershell
(Get-Content "<仓库目录>\http_token.txt" -Raw).Trim() | Set-Clipboard
```
点击浏览器工具栏上的扩展图标，在弹窗中：
1. 勾选右上角 **`Enable`**；
2. 地址保持默认的 `http://127.0.0.1:18765`；
3. 在 **`Bearer Token`** 框内粘贴刚才复制的口令；
4. 点击 **`Save & Connect`**。

### 3. 连接状态与特性说明
- **绿色 `ON` 徽章 / 弹窗绿点**：已连通本机后台服务；可点 **`Test`** 按钮立即看到当前标签页数量。
- **红色 `!` 徽章 / 弹窗红点**：本机常驻 HTTP 服务未启动或口令不匹配（重启服务或重新粘贴口令即可）。
- **取消勾选 `Enable`**：立刻断开并通知服务端，AI 在 `<0.1 ms` 内无缝回落到 CDP / UIA / OCR，完全不报错。
- **休眠标签页自动唤醒**：如果 Chrome 内存节省程序把很久没看过的后台标签页休眠了（图标外带虚线圈），扩展会在后台静默重载唤醒后再读取，依然不抢焦点、不切标签。
- **安全边界**：扩展与本地 `/ext/*` 接口严格限定 `127.0.0.1` 回环与 Bearer Token 校验，拒绝所有普通网页来源请求；状态总览中自动剔除网址查询参数防泄露。

---

## 四、桌面胶囊、光晕、系统托盘与急停完全指南

所有浮层元素均启用了 Windows 原生 **`WDA_EXCLUDEFROMCAPTURE`** 与点击穿透属性——**人眼 100% 清晰可见，但截屏、OCR、图标匹配里 100% 隐形零干扰**，绝不会遮挡 AI 识别画面。

![五种桌面状态胶囊中英文图例](images/hud_pills_legend.png)

### 1. 五种胶囊状态一览

| 胶囊外观 | 触发场景 | 是否有四周微光 & 锁鼠标 | 停留与消失方式 | 你需要做什么 |
| :--- | :--- | :---: | :--- | :--- |
| **珠白呼吸点 · `AI 控制中 \| <任务名> \| [Esc] 停止`** | AI 正在真实操作你的鼠标、键盘或切换桌面窗口 | ✅ 暖金色柔光边缘 + 独占桌面租约 + 武装 Esc | 单次短操作结束约 2.2 秒淡出；多轮连续任务全程常亮不闪，结束时平滑淡出 | 放心观看；随时按 **`Esc`** 即可 `<1 ms` 立刻叫停接管 |
| **青蓝圆点 · `AI 正在后台操作 Chrome \| 不影响当前使用`** | AI 通过浏览器扩展/CDP 在后台打开、跳转、点击或填表（Edge 显示 `Edge`） | ❌ 无四周微光 · 不锁鼠标 · 不抢焦点 | **0.25s 淡入 → 3.25s 清晰停留 → 0.80s 柔和淡出**；同一软件连续操作期间（30 秒滑动冷却）只提示 **1 次** | 仅作知情告知，让你看到旁边浏览器变动时不意外，继续忙你的事即可 |
| **青蓝圆点 · `AI 正在后台编辑 Excel / Word / PowerPoint \| 不影响当前使用`** | AI 通过原生 COM 在后台修改你**桌面上已经打开**的 Office 文档 | ❌ 无四周微光 · 不锁鼠标 · 不抢焦点 | 同上（**4.3 秒一次轻提示后自动退场**；静默处理硬盘上未打开的文件时 0 弹窗） | 继续忙你的事即可；对已开窗口的改动默认不自动覆盖保存，留给你核对 |
| **琥珀圆点 · `已关闭控屏 \| [Ctrl+Alt+R] 开启`** | 你按了物理 `Esc`、触发物理甩鼠接管，或在托盘点了“关闭 AI 控屏” | 琥珀提示微光（短时提示后自动隐藏） | 物理 `Esc`/甩鼠触发 **6 秒自动复位拦截窗**（防当前任务继续乱点，6 秒后新任务自动恢复）；手动暂停则持续锁定 | 按 **`Ctrl+Alt+R`** 或在托盘里点“开启 AI 控屏”即可恢复 |
| **翡翠绿点 · `已开启控屏`** | 刚通过快捷键或托盘恢复 AI 控制权限 | 翡翠绿短时微光 | 提示后约 1.5 秒平滑淡出 | AI 已恢复待命 |

### 2. 物理急停与防误触设置
- **单击 `Esc`（默认）**：AI 控屏期间按下键盘物理 `Esc`，`<1 ms` 立即中断正在执行的脚本、宏、拖拽或等待，自动松开卡住的修饰键并隐藏浮层；AI 自己模拟发出的按键绝不会误触急停。
- **双击 `Esc`（适合重度中文输入法 / Vim 用户）**：600 ms 内连按两次 `Esc` 才急停，彻底避免打字选词按 `Esc` 误中断。
- **物理甩鼠接管（默认关闭，可在托盘开启）**：AI 控屏期间，你只要亲手较大幅度晃动鼠标（默认 180 像素），立即判定人类接管并叫停。
- **落点预判滑行**：默认开启约 200 ms 的平滑光标滑行 + 200 ms 落点停顿 + 30fps 点击涟漪，让你每次点击前都看清落点，随时能截停。

### 3. 系统托盘图标（常驻模式自动出现）
- **彩色图标**：服务运行中、允许 AI 控制；
- **灰化 + 琥珀角标**：已手动关闭 AI 控屏；
- **右键菜单**：一键开关 AI 控屏、开关物理甩鼠接管、切换「停止电脑操控」模式（单击 ESC / 双击 ESC / 无）、打开隐私脱敏操作日志（`audit.jsonl`，不记录输入正文/密码/剪贴板内容/网址参数）、退出后台服务。
- 退出后随时可从 Windows **开始菜单 → Windows GUI MCP** 一键重新拉起。

---

## 五、六大核心场景怎么用最顺手

你不需要记住 29 个底层工具名，只要用自然语言提需求即可；了解下面 6 个核心机制，能帮你写出更高效清晰的指令：

1. **原生 Office 后台读写（Excel / Word / PowerPoint）**
   - 直接说：*“把我现在开着的 Excel 预算表里 Q4 这一列求和填到最后一行，表头加粗标浅蓝底色，先别保存让我看一眼。”*
   - 全程在后台静默改完（连**尚未保存的新建文档**都能改），不抢焦点、不碰剪贴板，改完在表格里直接可见，你确认后再保存或撤回。
2. **复杂多步与翻页任务（受限沙箱脚本 `gui_script`）**
   - 遇到“边翻页边筛选数据”“如果弹出更新提示就点取消”这类带循环和分支的桌面任务，AI 会自动在本地受限 Python 沙箱里一轮跑完，变量还能跨轮保留，大幅减少来回思考和截屏 Token。
3. **无文字小图标精准定位（外置零遮挡标尺 + 中心点放大）**
   - 截图的四边坐标全部画在画面外部的深色相框里，**0 像素遮挡界面内容**；遇到密密麻麻的小图标或无字按钮，AI 会一键局部 2×～3× 高清放大后再点击，不再“盲猜点偏”。
4. **日常浏览器后台操控（可选轻扩展 / CDP）**
   - 装好轻扩展后可以直接说：*“在后台帮我看看 Chrome 里刚才开着的那篇文档说了什么，别切换我的窗口。”*
5. **多会话并发防打架（桌面租约 + 双槽智能焦点归还）**
   - 同时开着 Antigravity 和 Codex 两个窗口发指令时，只读查询互不阻塞；真正要动鼠标的任务会自动排队礼让，绝不互相抢光标。
   - 遇到需要等待外部安装程序/游戏校准或等你手动登录验证码的长任务，AI 会自动让出桌面和 `Esc` 钩子；等你中间切去回微信再回来，任务结束时也会智能回到你最后使用的窗口，且不会在你正在打字时粗暴抢焦点。
6. **微信 4.x / 重型 Electron / 系统控制**
   - 内置应用攻略会自动处理微信 4.x（跳过空 UIA 树、自动防中文丢字、发消息前强制核对聊天窗口标题防误发）、Windows 11 音量/亮度/虚拟桌面/无头通知清理以及富媒体剪贴板（支持文本、图片、文件、HTML、RTF 无损还原）。

---

## 六、如何判断安装成功 & 日常维护

### 3 步快速验真
1. **看托盘**：常驻模式下，Windows 右下角托盘出现 `Windows GUI MCP` 图标；
2. **看客户端工具数**：在 Antigravity（**Customizations → MCP Servers**）或 Codex / Cursor 里能看到 `windows-gui` 已连接（共 **29 个工具**）；
3. **发一句无害测试词**：
   > 用 windows-gui 帮我体检一下桌面状态，并列出当前打开的窗口，不要动我的鼠标。
   - 若顺利返回分辨率、当前窗口列表、已安装 Office 套件和浏览器扩展状态（`Passed: true`），说明链路 100% 打通。

### 开发者改完代码后怎么让修改生效？

| 修改了哪类文件 | 需要做什么 |
| :--- | :--- |
| **底层辅助模块**（浮层、Office、脚本沙箱、OCR、Worker 脚本等） | **不用重启服务！** 让 AI 调用一次自愈重载（`gui_recover`），后台常驻进程会自动热重载模块，所有客户端立刻生效 |
| **主入口 `mcp_server.py`**（改了路由、增删工具或改参数） | 右键托盘图标 → **退出后台服务** → 从开始菜单点 **Windows GUI MCP** 重启（或管理员 PowerShell 执行 `Stop-ScheduledTask -TaskName AntigravityWindowsGuiMcp; Start-ScheduledTask -TaskName AntigravityWindowsGuiMcp`）；若增删了工具，再刷新客户端 MCP 列表 |
| **浏览器轻扩展 `extensions/browser-bridge/`** | 在 `chrome://extensions` 里点一下该扩展卡片右下角的刷新按钮 `↻` |
| **攻略文档 `SKILL.md`** | 跑一行 `powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ClientsOnly -AllClients`，1 秒同步到所有客户端 |

---

## 七、常见问题（FAQ）与安全红线

- **Q：我在 Antigravity 的「插件（Plugins）」列表里看不到它了，是没装上吗？**
  - A：通过 `setup.ps1 -Clients antigravity` 安装的是**全局 MCP 服务 + 全局 Skill**，请到 **Customizations → MCP Servers** 和 **Customizations → Skills** 查看 `windows-gui`（与插件版能力完全一致，且不会出现双份重复工具）。
- **Q：提示找不到 `agent-desktop.exe` 或被杀毒软件误报怎么办？**
  - A：执行 `powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -ForceDownload` 重新从官方 GitHub Release 拉取并校验 SHA-256；若被 Windows Defender 隔离，请将 `skills\windows-gui\bin\agent-desktop.exe`（或 `%LOCALAPPDATA%\windows-gui-mcp\bin\agent-desktop.exe`）加入信任白名单。
- **Q：浏览器扩展连不上或显示红色 `!`？**
  - A：确认常驻 HTTP 服务正在运行（托盘有图标、监听 `127.0.0.1:18765`），并重新复制 `http_token.txt` 中的 48 位口令粘贴进扩展弹窗，点 **Save & Connect**。
- **Q：为什么遇到 UAC 弹窗、验证码、登录或支付页时 AI 会停下来？**
  - A：这是严格内置的人机协同（HITL）安全红线——AI 绝不尝试绕过系统安全桌面（UAC）、人机验证码（CAPTCHA）、账号 2FA 登录授权或付款确认，会主动暂停交给你亲自完成，你操作完告诉它继续即可。
- **Q：如何查看 AI 刚才动过电脑上的什么？**
  - A：右键托盘图标点击 **查看操作审计日志**，即可打开本地滚动日志 `audit.jsonl`（所有输入正文、剪贴板内容、密码与网址参数均已自动脱敏，仅保留操作摘要、耗时与结果）。
