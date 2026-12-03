[CmdletBinding()]
param(
    [string]$PythonExe = "",
    [switch]$Standard,
    [switch]$StdioOnly,
    [switch]$Elevated,
    [switch]$ForceDownload,
    [switch]$SkipPip
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptsDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginRoot = Split-Path -Parent $ScriptsDir
$ReqFile = Join-Path $PluginRoot "requirements.txt"
$BinDir = Join-Path $PluginRoot "skills\windows-gui\bin"
$ExePath = Join-Path $BinDir "agent-desktop.exe"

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

$py = Resolve-PythonExe $PythonExe
$totalSteps = if ($StdioOnly) { 3 } else { 4 }
Write-Host "[1/$totalSteps] Using Python runtime: $py"

if (-not $SkipPip) {
    Write-Host "[2/$totalSteps] Installing Python dependencies (mcp<2, Pillow)..."
    & $py -m pip install --upgrade --quiet -r $ReqFile
    if ($LASTEXITCODE -ne 0) {
        throw "pip install failed with exit code $LASTEXITCODE"
    }
    $ok = & $py -c "from mcp.server.fastmcp import FastMCP; import PIL; print('OK')"
    if ($ok -ne "OK") {
        throw "Dependency verification failed: FastMCP (mcp<2) or Pillow could not be imported."
    }
    Write-Host "      Python dependencies verified."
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

if ($StdioOnly) {
    Write-Host ""
    Write-Host "Stdio-only setup complete! Quick verification:"
    Write-Host ('  & "{0}" -X utf8 "{1}"' -f $py, (Join-Path $PluginRoot "tests\run_tests.py"))
    Write-Host ""
    Write-Host "To upgrade later to the persistent HTTP daemon (system tray + auto-start + optional admin UIPI), run:"
    Write-Host ('  powershell -ExecutionPolicy Bypass -File "{0}"' -f (Join-Path $ScriptsDir "install_elevated_service.ps1"))
    exit 0
}

Write-Host "[4/$totalSteps] Installing persistent local Streamable HTTP daemon (Mode A: tray icon + auto-start + 4 reliability safeguards)..."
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
