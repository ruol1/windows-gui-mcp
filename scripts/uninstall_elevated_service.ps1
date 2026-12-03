[CmdletBinding()]
param(
    [string]$TaskName = "AntigravityWindowsGuiMcp",
    [string]$PythonExe = "python",
    [string]$TargetUser = "",
    [string]$StartMenuDir = "",
    [switch]$ElevatedChild
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptsDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginRoot = Split-Path -Parent $ScriptsDir
$McpConfigFile = Join-Path $PluginRoot "mcp_config.json"
$LogFile = Join-Path $PluginRoot "uninstall_service.log"

if (-not $TargetUser) {
    $TargetUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
}
if (-not $StartMenuDir) {
    $StartMenuDir = [Environment]::GetFolderPath("Programs")
}

function Test-IsAdmin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($id)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Write-Log([string]$Message) {
    $line = "[{0}] {1}" -f (Get-Date -Format "HH:mm:ss"), $Message
    Write-Host $line
    if ($ElevatedChild) {
        [System.IO.File]::AppendAllText($LogFile, $line + [Environment]::NewLine, [System.Text.UTF8Encoding]::new($false))
    }
}

$hasTask = $null -ne (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)
if ($hasTask -and (-not (Test-IsAdmin))) {
    Write-Host "Requesting Administrator elevation via standard Windows UAC prompt..."
    if (Test-Path $LogFile) { Remove-Item $LogFile -Force -ErrorAction SilentlyContinue }
    $argList = @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", ('"{0}"' -f $PSCommandPath),
        "-TaskName", ('"{0}"' -f $TaskName),
        "-PythonExe", ('"{0}"' -f $PythonExe),
        "-TargetUser", ('"{0}"' -f $TargetUser),
        "-StartMenuDir", ('"{0}"' -f $StartMenuDir),
        "-ElevatedChild"
    )
    $proc = Start-Process -FilePath "powershell.exe" -Verb RunAs -Wait -PassThru -ArgumentList $argList
    if (Test-Path $LogFile) {
        Get-Content $LogFile -Encoding UTF8 | ForEach-Object { Write-Host $_ }
    }
    exit $proc.ExitCode
}

try {
    if ($ElevatedChild -and (Test-Path $LogFile)) {
        Remove-Item $LogFile -Force -ErrorAction SilentlyContinue
    }

    Write-Log "Removing persistent Windows GUI Streamable HTTP MCP daemon..."

    $existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existingTask) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 300
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Log "Removed Scheduled Task '$TaskName'."
    } else {
        Write-Log "Scheduled Task '$TaskName' was not registered."
    }

    foreach ($lnk in @(
        (Join-Path $StartMenuDir "Windows GUI MCP.lnk"),
        (Join-Path (Join-Path $StartMenuDir "Startup") "Windows GUI MCP.lnk")
    )) {
        if (Test-Path $lnk) {
            Remove-Item $lnk -Force -ErrorAction SilentlyContinue
            Write-Log "Removed shortcut: $lnk"
        }
    }

    $staleProcs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.CommandLine -and
        $_.CommandLine -like "*mcp_server.py*" -and
        $_.CommandLine -like "*streamable-http*"
    }
    foreach ($p in $staleProcs) {
        Write-Log "Stopping HTTP MCP process PID=$($p.ProcessId)..."
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }

    $stdioConfig = [ordered]@{
        mcpServers = [ordered]@{
            desktop = [ordered]@{
                command = $PythonExe
                args    = @(
                    "-X",
                    "utf8",
                    '${PLUGIN_ROOT}/skills/windows-gui/scripts/mcp_server.py',
                    "--transport",
                    "stdio"
                )
            }
        }
    }
    $stdioJson = ($stdioConfig | ConvertTo-Json -Depth 6) + "`n"
    [System.IO.File]::WriteAllText($McpConfigFile, $stdioJson, [System.Text.UTF8Encoding]::new($false))
    Write-Log "Restored $McpConfigFile to Stdio mode."
    Write-Log "DONE! Restart 'windows-gui_desktop' in Antigravity MCP Servers to use Stdio mode."
    exit 0
} catch {
    Write-Log ("FAILED: {0}" -f $_.Exception.Message)
    exit 1
}
