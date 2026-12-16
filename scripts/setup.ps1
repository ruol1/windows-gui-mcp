[CmdletBinding()]
param(
    [string]$PythonExe = "",
    [switch]$Standard,
    [switch]$StdioOnly,
    [switch]$Elevated,
    [switch]$ForceDownload,
    [switch]$SkipPip,
    [string[]]$Clients = @(),
    [switch]$AllClients,
    [switch]$UseUvx,
    [switch]$DryRun,
    [switch]$Repair,
    [switch]$Uninstall,
    [switch]$ClientsOnly,
    [switch]$SkipSkill,
    [string]$ClientConfigRoot = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptsDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginRoot = Split-Path -Parent $ScriptsDir
$ReqFile = Join-Path $PluginRoot "requirements.txt"
$DependencyCheck = "from importlib.metadata import version; from mcp.server.fastmcp import FastMCP; from mcp.server.transport_security import TransportSecuritySettings; from PIL import Image; m = tuple(map(int, version('mcp').split('.')[:2])); print('OK' if (1, 22) <= m < (2, 0) and int(version('Pillow').split('.')[0]) >= 10 else 'UPGRADE')"
$BinDir = Join-Path $PluginRoot "skills\windows-gui\bin"
$ExePath = Join-Path $BinDir "agent-desktop.exe"
$McpServerPy = Join-Path $PluginRoot "skills\windows-gui\scripts\mcp_server.py"
$SkillMdSrc = Join-Path $PluginRoot "skills\windows-gui\SKILL.md"
$TokenFile = Join-Path $PluginRoot "http_token.txt"

$AgentDesktopVersion = "1.3.1"
$Checksums = @{
    "AMD64" = @{
        Asset  = "agent-desktop-v1.3.1-x86_64-pc-windows-msvc.tar.gz"
        Sha256 = "6EE4B1E078F4E78792E79F16E32E4A78B9919464AA3C55629B7E27ED53A08C13"
    }
    "ARM64" = @{
        Asset  = "agent-desktop-v1.3.1-aarch64-pc-windows-msvc.tar.gz"
        Sha256 = "805F1F61890F9983FCEAF38CDA94A37A049C379435D65607DB5CEDD22C8EF97B"
    }
}

function Resolve-PythonExe([string]$Hint) {
    if ($Hint -and (Test-Path $Hint)) {
        return (Resolve-Path $Hint).Path
    }
    foreach ($cmd in @("python", "python3")) {
        $found = Get-Command $cmd -All -ErrorAction SilentlyContinue | Where-Object {
            $_.Source -and ($_.Source -notlike "*\WindowsApps\*") -and (Test-Path $_.Source)
        } | Select-Object -First 1
        if ($found) {
            return $found.Source
        }
    }
    throw "Python 3.10+ not found in PATH. Install Python (or pass -PythonExe 'C:\Path\to\python.exe')."
}

function Get-ClientCatalog([string]$RootOverride) {
    $homeBase = if ($RootOverride) { $RootOverride } else { $env:USERPROFILE }
    $roamingBase = if ($RootOverride) { Join-Path $RootOverride "AppData\Roaming" } else { $env:APPDATA }
    return @(
        [ordered]@{ id = "antigravity"; label = "Antigravity";    format = "json"; detect_dir = (Join-Path $homeBase ".gemini\config");             config_path = (Join-Path $homeBase ".gemini\config\mcp_config.json");         skill_dir = (Join-Path $homeBase ".gemini\config\skills\windows-gui") }
        [ordered]@{ id = "claude";      label = "Claude Desktop"; format = "json"; detect_dir = (Join-Path $roamingBase "Claude");                   config_path = (Join-Path $roamingBase "Claude\claude_desktop_config.json");    skill_dir = (Join-Path $homeBase ".claude\skills\windows-gui") }
        [ordered]@{ id = "cursor";      label = "Cursor";         format = "json"; detect_dir = (Join-Path $homeBase ".cursor");                     config_path = (Join-Path $homeBase ".cursor\mcp.json");                        skill_dir = (Join-Path $homeBase ".cursor\skills\windows-gui") }
        [ordered]@{ id = "windsurf";    label = "Windsurf";       format = "json"; detect_dir = (Join-Path $homeBase ".codeium\windsurf");           config_path = (Join-Path $homeBase ".codeium\windsurf\mcp_config.json");       skill_dir = (Join-Path $homeBase ".codeium\windsurf\skills\windows-gui") }
        [ordered]@{ id = "codex";       label = "Codex";          format = "toml"; detect_dir = (Join-Path $homeBase ".codex");                      config_path = (Join-Path $homeBase ".codex\config.toml");                      skill_dir = (Join-Path $homeBase ".codex\skills\windows-gui") }
    )
}

function Backup-ConfigFile([string]$Path, [bool]$IsDryRun) {
    if (-not (Test-Path -LiteralPath $Path)) { return $null }
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $source = (Get-Item -LiteralPath $Path -Force).FullName
    $base = "$source.bak.$stamp"
    $bakPath = $base
    $index = 0
    while ($true) {
        if ($IsDryRun) {
            if (-not (Test-Path -LiteralPath $bakPath)) { break }
        } else {
            try {
                [IO.File]::Copy($source, $bakPath, $false)
                break
            } catch [IO.IOException] {
                # Retry only ERROR_FILE_EXISTS and ERROR_ALREADY_EXISTS.
                if (($_.Exception.HResult -band 0xffff) -notin 80, 183) { throw }
            }
        }
        $index++
        $bakPath = "$base.$index"
    }
    if ($IsDryRun) {
        Write-Host "      [DRY-RUN] Would back up: $Path -> $bakPath"
    } else {
        Write-Host "      Backed up: $bakPath"
    }
    return $bakPath
}

function Resolve-LiveTokenFile {
    if (Test-Path -LiteralPath $TokenFile) {
        return $TokenFile
    }
    if (-not $ClientConfigRoot) {
        $installedTok = Join-Path $env:USERPROFILE ".gemini\config\plugins\windows-gui\http_token.txt"
        if (Test-Path -LiteralPath $installedTok) {
            return $installedTok
        }
    }
    return $null
}

function Build-ServerEntry([string]$PyExe, [bool]$PreferUvx, [bool]$PreferStdio) {
    $liveTokFile = Resolve-LiveTokenFile
    if ((-not $PreferStdio) -and (-not $PreferUvx) -and $liveTokFile) {
        $tok = (Get-Content -LiteralPath $liveTokFile -Raw).Trim()
        if ($tok.Length -ge 32) {
            return [ordered]@{
                mode    = "http"
                url     = "http://127.0.0.1:18765/mcp"
                headers = [ordered]@{ Authorization = "Bearer $tok" }
            }
        }
    }
    if ($PreferUvx) {
        return [ordered]@{
            mode    = "stdio"
            command = "uvx"
            args    = @("windows-gui-mcp")
        }
    }
    return [ordered]@{
        mode    = "stdio"
        command = $PyExe
        args    = @("-X", "utf8", $McpServerPy, "--transport", "stdio")
    }
}

function Write-JsonClientConfig([hashtable]$Client, [hashtable]$Entry, [bool]$RemoveMode, [bool]$IsDryRun) {
    $cfgPath = $Client.config_path
    $obj = [ordered]@{}
    if (Test-Path -LiteralPath $cfgPath) {
        $raw = Get-Content -LiteralPath $cfgPath -Raw -Encoding UTF8
        if ($raw -and $raw.Trim()) {
            $parsed = $raw | ConvertFrom-Json
            foreach ($prop in $parsed.PSObject.Properties) {
                $obj[$prop.Name] = $prop.Value
            }
        }
    }

    $servers = [ordered]@{}
    if ($obj.Contains("mcpServers") -and $null -ne $obj["mcpServers"]) {
        foreach ($prop in $obj["mcpServers"].PSObject.Properties) {
            $servers[$prop.Name] = $prop.Value
        }
    }

    if ($RemoveMode) {
        if (-not $servers.Contains("windows-gui")) {
            Write-Host "  [$($Client.label)] Not configured in $cfgPath (skipped)."
            return
        }
        $servers.Remove("windows-gui")
    } else {
        if ($Entry.mode -eq "http") {
            $servers["windows-gui"] = [ordered]@{
                serverUrl = $Entry.url
                url       = $Entry.url
                headers   = $Entry.headers
            }
        } else {
            $servers["windows-gui"] = [ordered]@{
                command = $Entry.command
                args    = $Entry.args
            }
        }
    }
    $obj["mcpServers"] = $servers

    Backup-ConfigFile $cfgPath $IsDryRun | Out-Null
    if ($IsDryRun) {
        $verb = if ($RemoveMode) { "remove 'windows-gui' from" } else { "write 'windows-gui' ($($Entry.mode)) into" }
        Write-Host "  [$($Client.label)] [DRY-RUN] Would $verb $cfgPath"
        return
    }
    $parent = Split-Path -Parent $cfgPath
    if (-not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $jsonOut = $obj | ConvertTo-Json -Depth 10
    [System.IO.File]::WriteAllText($cfgPath, $jsonOut + "`r`n", (New-Object System.Text.UTF8Encoding($false)))
    $doneVerb = if ($RemoveMode) { "Removed 'windows-gui' from" } else { "Configured 'windows-gui' ($($Entry.mode)) in" }
    Write-Host "  [$($Client.label)] $doneVerb $cfgPath"
    if ((-not $RemoveMode) -and ($Client.id -eq "antigravity")) {
        $plugManifest = Join-Path $Client.detect_dir "plugins\windows-gui\plugin.json"
        if (Test-Path -LiteralPath $plugManifest) {
            Write-Warning "  [Antigravity] 'windows-gui' plugin is also installed at plugins\windows-gui. Having both enabled registers duplicate toolsets (you can disable one or remove the global entry with -Uninstall -ClientsOnly -Clients antigravity)."
        }
    }
}

function Write-CodexTomlConfig([hashtable]$Client, [hashtable]$Entry, [bool]$RemoveMode, [bool]$IsDryRun) {
    $cfgPath = $Client.config_path
    $existing = if (Test-Path -LiteralPath $cfgPath) { Get-Content -LiteralPath $cfgPath -Raw -Encoding UTF8 } else { "" }
    # Remove any existing [mcp_servers.windows-gui] section (including sub-tables like .http_headers)
    $cleaned = [regex]::Replace(
        $existing,
        "(?ms)^\[mcp_servers\.windows-gui(?:\.[^\]]+)?\]\r?\n.*?(?=^\[|\z)",
        ""
    ).TrimEnd()

    $block = ""
    if (-not $RemoveMode) {
        if ($Entry.mode -eq "http") {
            $tokVal = [string]$Entry.headers.Authorization
            $block = @"
[mcp_servers.windows-gui]
url = "$($Entry.url)"

[mcp_servers.windows-gui.http_headers]
Authorization = "$tokVal"
"@
        } else {
            $cmdEsc = ([string]$Entry.command).Replace("\", "\\")
            $argsEsc = ($Entry.args | ForEach-Object { '"' + ([string]$_).Replace("\", "\\") + '"' }) -join ", "
            $block = @"
[mcp_servers.windows-gui]
command = "$cmdEsc"
args = [$argsEsc]
"@
        }
    }

    if ($RemoveMode -and $cleaned -eq $existing.TrimEnd()) {
        Write-Host "  [$($Client.label)] Not configured in $cfgPath (skipped)."
        return
    }
    Backup-ConfigFile $cfgPath $IsDryRun | Out-Null
    if ($IsDryRun) {
        $verb = if ($RemoveMode) { "remove [mcp_servers.windows-gui] from" } else { "write [mcp_servers.windows-gui] ($($Entry.mode)) into" }
        Write-Host "  [$($Client.label)] [DRY-RUN] Would $verb $cfgPath"
        return
    }
    $parent = Split-Path -Parent $cfgPath
    if (-not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $finalToml = if ($cleaned -and $block) { "$cleaned`r`n`r`n$block`r`n" } elseif ($block) { "$block`r`n" } else { "$cleaned`r`n" }
    [System.IO.File]::WriteAllText($cfgPath, $finalToml, (New-Object System.Text.UTF8Encoding($false)))
    $doneVerb = if ($RemoveMode) { "Removed [mcp_servers.windows-gui] from" } else { "Configured [mcp_servers.windows-gui] ($($Entry.mode)) in" }
    Write-Host "  [$($Client.label)] $doneVerb $cfgPath"
}

function Sync-ClientSkill([hashtable]$Client, [bool]$RemoveMode, [bool]$IsDryRun) {
    if ($SkipSkill) { return }
    $skillDir = $Client.skill_dir
    if (-not $skillDir) { return }
    $skillDest = Join-Path $skillDir "SKILL.md"

    if ($RemoveMode) {
        if (-not (Test-Path -LiteralPath $skillDest)) { return }
        if ($IsDryRun) {
            Write-Host "  [$($Client.label)] [DRY-RUN] Would remove SKILL.md at $skillDest"
            return
        }
        Remove-Item -LiteralPath $skillDest -Force -ErrorAction SilentlyContinue
        if ((Test-Path -LiteralPath $skillDir) -and ((Get-ChildItem -LiteralPath $skillDir -Force | Measure-Object).Count -eq 0)) {
            Remove-Item -LiteralPath $skillDir -Force -ErrorAction SilentlyContinue
        }
        Write-Host "  [$($Client.label)] Removed SKILL.md at $skillDest"
        return
    }

    if (-not (Test-Path -LiteralPath $SkillMdSrc)) {
        Write-Warning "  [$($Client.label)] Source SKILL.md not found at $SkillMdSrc (skipped)."
        return
    }
    if ($Client.id -eq "antigravity") {
        $plugManifest = Join-Path $Client.detect_dir "plugins\windows-gui\plugin.json"
        if (Test-Path -LiteralPath $plugManifest) {
            Write-Host "  [$($Client.label)] Skipped global SKILL.md (already provided by installed plugin at plugins\windows-gui)."
            return
        }
    }
    if ($IsDryRun) {
        Write-Host "  [$($Client.label)] [DRY-RUN] Would install SKILL.md -> $skillDest"
        return
    }
    if (-not (Test-Path -LiteralPath $skillDir)) {
        New-Item -ItemType Directory -Path $skillDir -Force | Out-Null
    }
    Copy-Item -LiteralPath $SkillMdSrc -Destination $skillDest -Force
    Write-Host "  [$($Client.label)] Installed SKILL.md -> $skillDest"
}

function Configure-McpClients([string]$PyExe, [bool]$RemoveMode) {
    $catalog = Get-ClientCatalog $ClientConfigRoot
    $validIds = @($catalog | ForEach-Object { $_.id })
    $targets = @()
    if ($Clients.Count -gt 0) {
        $wanted = @(
            $Clients |
                ForEach-Object { $_ -split "," } |
                ForEach-Object { $_.Trim().ToLowerInvariant() } |
                Where-Object { $_ }
        )
        $bad = @($wanted | Where-Object { $validIds -notcontains $_ })
        if ($bad.Count -gt 0) {
            throw "Unknown client(s): $($bad -join ', '). Supported: $($validIds -join ', ')."
        }
        $targets = @($catalog | Where-Object { $wanted -contains $_.id })
    } elseif ($AllClients -or $RemoveMode) {
        $targets = @($catalog | Where-Object { (Test-Path -LiteralPath $_.detect_dir) -or (Test-Path -LiteralPath $_.config_path) })
    } else {
        return
    }

    if ($targets.Count -eq 0) {
        Write-Host "[Clients] No matching installed MCP client directories found."
        return
    }

    $entry = Build-ServerEntry $PyExe ([bool]$UseUvx) ([bool]$StdioOnly)
    Write-Host "[Clients] Processing $($targets.Count) MCP client(s) (mode=$($entry.mode), dry_run=$([bool]$DryRun)):"
    foreach ($c in $targets) {
        if ($c.format -eq "toml") {
            Write-CodexTomlConfig $c $entry $RemoveMode ([bool]$DryRun)
        } else {
            Write-JsonClientConfig $c $entry $RemoveMode ([bool]$DryRun)
        }
        Sync-ClientSkill $c $RemoveMode ([bool]$DryRun)
    }
}

# --- Uninstall Mode ---
if ($Uninstall) {
    Write-Host "[Uninstall] Cleaning up windows-gui MCP entries..."
    if ((-not $ClientsOnly) -and (-not $ClientConfigRoot)) {
        $uninst = Join-Path $ScriptsDir "uninstall_elevated_service.ps1"
        if (Test-Path -LiteralPath $uninst) {
            if ($DryRun) {
                Write-Host "  [DRY-RUN] Would run $uninst"
            } else {
                & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $uninst
            }
        }
    } else {
        Write-Host "  Skipped background daemon uninstall (-ClientsOnly / -ClientConfigRoot)."
    }
    Configure-McpClients "" $true
    Write-Host "[Uninstall] Done."
    exit 0
}

$py = Resolve-PythonExe $PythonExe

# --- Clients-Only Mode (skip pip, binary download, and daemon install) ---
if ($ClientsOnly) {
    if ((-not $AllClients) -and ($Clients.Count -eq 0)) {
        throw "Specify -AllClients or -Clients <names> when using -ClientsOnly."
    }
    Configure-McpClients $py $false
    exit 0
}

# --- Repair Mode ---
if ($Repair) {
    Write-Host "[Repair] Verifying windows-gui installation using $py..."
    # Windows PowerShell 5.1 can surface redirected native stderr as a terminating
    # error when a clean environment has no SDK. Repair must still reach pip.
    $healthy = $false
    try {
        $depOk = & $py -c $DependencyCheck 2>$null
        $healthy = ($LASTEXITCODE -eq 0 -and $depOk -eq "OK")
    } catch { $healthy = $false }
    if (-not $healthy) {
        if ($DryRun) {
            Write-Host "  [DRY-RUN] Would reinstall Python dependencies from $ReqFile"
        } else {
            & $py -m pip install --upgrade --quiet -r $ReqFile
            if ($LASTEXITCODE -ne 0) { throw "Repair failed to install Python dependencies." }
            $verified = & $py -c $DependencyCheck
            if ($LASTEXITCODE -ne 0 -or $verified -ne "OK") { throw "Dependency repair verification failed." }
        }
    } else {
        Write-Host "  [OK] Python dependencies (mcp>=1.22,<2, Pillow>=10) healthy."
    }
    if (Test-Path -LiteralPath $ExePath) {
        Write-Host "  [OK] agent-desktop.exe present: $ExePath"
    } else {
        Write-Host "  [WARN] agent-desktop.exe missing (run setup.ps1 without -Repair or with -ForceDownload to install)."
    }
    if (-not $DryRun) {
        & $py -X utf8 $McpServerPy --self-test
        if ($LASTEXITCODE -ne 0) { throw "Repair self-test failed with exit code $LASTEXITCODE." }
    } else {
        Write-Host "  [DRY-RUN] Would run: $py -X utf8 $McpServerPy --self-test"
    }
    if ($AllClients -or $Clients.Count -gt 0) {
        Configure-McpClients $py $false
    }
    exit 0
}

# --- Standard / Full Install Mode ---
$hasClientStep = ($AllClients -or $Clients.Count -gt 0)
$totalSteps = 4
if ($StdioOnly) { $totalSteps = 3 }
if ($hasClientStep) { $totalSteps++ }
Write-Host "[1/$totalSteps] Using Python runtime: $py"

if (-not $SkipPip) {
    if ($DryRun) {
        Write-Host "[2/$totalSteps] [DRY-RUN] Would install Python dependencies from $ReqFile"
    } else {
        Write-Host "[2/$totalSteps] Installing Python dependencies (mcp>=1.22,<2, Pillow>=10)..."
        & $py -m pip install --upgrade --quiet -r $ReqFile
        if ($LASTEXITCODE -ne 0) {
            throw "pip install failed with exit code $LASTEXITCODE"
        }
        $ok = & $py -c $DependencyCheck
        if ($LASTEXITCODE -ne 0 -or $ok -ne "OK") {
            throw "Dependency verification failed: FastMCP (mcp>=1.22,<2) or Pillow could not be imported."
        }
        Write-Host "      Python dependencies verified."
    }
} else {
    Write-Host "[2/$totalSteps] Skipped pip install (-SkipPip)."
}

# Download and SHA-256 verify vercel-labs/agent-desktop v1.3.1
$arch = $env:PROCESSOR_ARCHITECTURE
if (-not $Checksums.ContainsKey($arch)) {
    Write-Warning "Unrecognized architecture '$arch'; defaulting to AMD64."
    $arch = "AMD64"
}
$meta = $Checksums[$arch]

if ((-not $ForceDownload) -and (Test-Path $ExePath)) {
    Write-Host "[3/$totalSteps] Found existing $ExePath (use -ForceDownload to re-download)."
} elseif ($DryRun) {
    Write-Host "[3/$totalSteps] [DRY-RUN] Would download agent-desktop v$AgentDesktopVersion ($arch) and verify SHA-256 $($meta.Sha256)"
} else {
    New-Item -ItemType Directory -Path $BinDir -Force | Out-Null
    $url = "https://github.com/vercel-labs/agent-desktop/releases/download/v$AgentDesktopVersion/$($meta.Asset)"
    $tmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("wgui_setup_" + [Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $tmpDir -Force | Out-Null
    $archivePath = Join-Path $tmpDir $meta.Asset

    try {
        Write-Host "[3/$totalSteps] Downloading agent-desktop v$AgentDesktopVersion ($arch) from GitHub Releases..."
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $url -OutFile $archivePath -UseBasicParsing

        $actualHash = (Get-FileHash -Path $archivePath -Algorithm SHA256).Hash.ToUpperInvariant()
        if ($actualHash -ne $meta.Sha256) {
            throw "SHA-256 mismatch for $($meta.Asset)! Expected $($meta.Sha256), got $actualHash"
        }
        Write-Host "      SHA-256 verified: $actualHash"

        Write-Host "      Extracting agent-desktop.exe..."
        & tar.exe -xzf $archivePath -C $tmpDir
        if ($LASTEXITCODE -ne 0) {
            throw "tar.exe extraction failed with exit code $LASTEXITCODE"
        }
        $extracted = Get-ChildItem -Path $tmpDir -Recurse -Filter "agent-desktop.exe" -File | Select-Object -First 1
        if (-not $extracted) {
            throw "agent-desktop.exe not found inside $($meta.Asset)"
        }
        Copy-Item -Path $extracted.FullName -Destination $ExePath -Force
        Write-Host "      Installed: $ExePath"
    } finally {
        if (Test-Path $tmpDir) {
            Remove-Item $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

$nextStep = 4
if (-not $StdioOnly) {
    if ($DryRun) {
        Write-Host "[$nextStep/$totalSteps] [DRY-RUN] Would install persistent local Streamable HTTP daemon (Standard=$([bool]($Standard -and -not $Elevated)))"
    } else {
        Write-Host "[$nextStep/$totalSteps] Installing persistent local Streamable HTTP daemon (Mode A: tray icon + auto-start + 4 reliability safeguards)..."
        $pyDir = Split-Path -Parent $py
        $pyw = Join-Path $pyDir "pythonw.exe"
        if (-not (Test-Path $pyw)) { $pyw = $py }
        $svcArgs = @(
            "-NoProfile",
            "-ExecutionPolicy", "Bypass",
            "-File", (Join-Path $ScriptsDir "install_elevated_service.ps1"),
            "-PythonW", $pyw
        )
        if ($Standard -and (-not $Elevated)) {
            $svcArgs += "-Standard"
        }
        & powershell.exe @svcArgs
        if ($LASTEXITCODE -ne 0) {
            throw "Persistent service setup exited with code $LASTEXITCODE (you can retry with -Standard for non-UAC mode, or -StdioOnly)."
        }
    }
    $nextStep++
}

if ($hasClientStep) {
    Write-Host "[$nextStep/$totalSteps] Auto-configuring selected MCP client(s)..."
    Configure-McpClients $py $false
}

if ($StdioOnly) {
    Write-Host ""
    Write-Host "Stdio-only setup complete! Quick verification:"
    Write-Host ('  & "{0}" -X utf8 "{1}"' -f $py, (Join-Path $PluginRoot "tests\run_tests.py"))
    Write-Host ""
    Write-Host "To upgrade later to the persistent HTTP daemon (system tray + auto-start + optional admin UIPI), run:"
    Write-Host ('  powershell -ExecutionPolicy Bypass -File "{0}"' -f (Join-Path $ScriptsDir "install_elevated_service.ps1"))
}
