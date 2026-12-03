[CmdletBinding()]
param(
    [int]$Port = 18765,
    [string]$TaskName = "AntigravityWindowsGuiMcp",
    [string]$PythonW = "",
    [string]$TargetUser = "",
    [string]$StartMenuDir = "",
    [switch]$Standard,
    [switch]$RotateToken,
    [switch]$ElevatedChild
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptsDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginRoot = Split-Path -Parent $ScriptsDir
$ServerScript = Join-Path $PluginRoot "skills\windows-gui\scripts\mcp_server.py"
$TokenFile = Join-Path $PluginRoot "http_token.txt"
$McpConfigFile = Join-Path $PluginRoot "mcp_config.json"
$McpBackupFile = Join-Path $PluginRoot "mcp_config.stdio.bak.json"
$LogFile = Join-Path $PluginRoot "install_service.log"
$ServerLogFile = Join-Path $PluginRoot "http_server.log"
$LogoIco = Join-Path $PluginRoot "assets\logo.ico"

function Resolve-PythonW([string]$Hint) {
    if ($Hint -and (Test-Path $Hint)) {
        return (Resolve-Path $Hint).Path
    }
    foreach ($cmd in @("pythonw", "python", "python3")) {
        $found = Get-Command $cmd -All -ErrorAction SilentlyContinue | Where-Object {
            $_.Source -and ($_.Source -notlike "*\WindowsApps\*") -and (Test-Path $_.Source)
        } | Select-Object -First 1
        if ($found) {
            if ($found.Source -like "*pythonw.exe") {
                return $found.Source
            }
            $sibling = Join-Path (Split-Path -Parent $found.Source) "pythonw.exe"
            if (Test-Path $sibling) {
                return $sibling
            }
            return $found.Source
        }
    }
    throw "Python runtime not found in PATH. Pass -PythonW 'C:\Path\to\pythonw.exe'."
}

if (-not $PythonW) {
    $PythonW = Resolve-PythonW ""
}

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

function New-DesktopShortcut {
    param(
        [string]$ShortcutPath,
        [string]$TargetPath,
        [string]$Arguments,
        [string]$WorkingDirectory,
        [string]$Description,
        [string]$IconLocation = "",
        [int]$WindowStyle = 7
    )
    $parent = Split-Path -Parent $ShortcutPath
    if ($parent -and (-not (Test-Path $parent))) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $ws = New-Object -ComObject WScript.Shell
    $sc = $ws.CreateShortcut($ShortcutPath)
    $sc.TargetPath = $TargetPath
    $sc.Arguments = $Arguments
    $sc.WorkingDirectory = $WorkingDirectory
    $sc.Description = $Description
    $sc.WindowStyle = $WindowStyle
    if ($IconLocation -and (Test-Path $IconLocation)) {
        $sc.IconLocation = "$IconLocation,0"
    }
    $sc.Save()
}

if ((-not $Standard) -and (-not (Test-IsAdmin))) {
    Write-Host "Requesting Administrator elevation via standard Windows UAC prompt..."
    if (Test-Path $LogFile) { Remove-Item $LogFile -Force -ErrorAction SilentlyContinue }
    $argList = @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", ('"{0}"' -f $PSCommandPath),
        "-Port", $Port,
        "-TaskName", ('"{0}"' -f $TaskName),
        "-PythonW", ('"{0}"' -f $PythonW),
        "-TargetUser", ('"{0}"' -f $TargetUser),
        "-StartMenuDir", ('"{0}"' -f $StartMenuDir),
        "-ElevatedChild"
    )
    if ($RotateToken) { $argList += "-RotateToken" }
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

    $modeLabel = if ($Standard) { "standard (non-UAC)" } else { "elevated" }
    Write-Log "Installing $modeLabel Windows GUI Streamable HTTP MCP daemon..."
    Write-Log "PluginRoot : $PluginRoot"
    Write-Log "TargetUser : $TargetUser"
    Write-Log "PythonW    : $PythonW"
    Write-Log "Endpoint   : http://127.0.0.1:$Port/mcp"

    if (-not (Test-Path $ServerScript)) {
        throw "mcp_server.py not found at: $ServerScript"
    }
    if (-not (Test-Path $PythonW)) {
        $fallbackPy = Join-Path (Split-Path -Parent $PythonW) "python.exe"
        if (Test-Path $fallbackPy) {
            $PythonW = $fallbackPy
            Write-Log "pythonw.exe not found; using fallback: $PythonW"
        } else {
            throw "Python runtime not found at: $PythonW"
        }
    }

    # 1. Generate or load URL-safe random Bearer token (>= 48 chars)
    $token = ""
    if ((-not $RotateToken) -and (Test-Path $TokenFile)) {
        $existing = ([System.IO.File]::ReadAllText($TokenFile, [System.Text.Encoding]::ASCII)).Trim()
        if ($existing.Length -ge 32 -and $existing -match '^[A-Za-z0-9\-_]+$') {
            $token = $existing
            Write-Log "Reusing existing bearer token in $TokenFile"
        }
    }
    if (-not $token) {
        $bytes = New-Object byte[] 36
        $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
        try {
            $rng.GetBytes($bytes)
        } finally {
            $rng.Dispose()
        }
        $token = [Convert]::ToBase64String($bytes).Replace('+', '-').Replace('/', '_').TrimEnd('=')
        [System.IO.File]::WriteAllText($TokenFile, $token, [System.Text.Encoding]::ASCII)
        Write-Log "Generated new 48-char bearer token at $TokenFile"
    }

    # Restrict token file NTFS permissions to TargetUser + Administrators + SYSTEM
    $null = & icacls $TokenFile /inheritance:r /grant:r "${TargetUser}:(F)" "SYSTEM:(F)" "Administrators:(F)" 2>&1

    # 2. Stop previous scheduled task and any stale HTTP daemon processes
    $existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existingTask) {
        try {
            Write-Log "Stopping existing scheduled task '$TaskName'..."
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            Start-Sleep -Milliseconds 400
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
        } catch {
            if (-not $Standard) { throw }
            Write-Log "Note: could not unregister prior elevated task in -Standard mode: $($_.Exception.Message)"
        }
    }

    $staleProcs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.CommandLine -and
        $_.CommandLine -like "*mcp_server.py*" -and
        $_.CommandLine -like "*streamable-http*"
    }
    foreach ($p in $staleProcs) {
        Write-Log "Stopping previous HTTP MCP process PID=$($p.ProcessId)..."
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 400

    # Clean up any leftover partial mcp_deps directory left behind after an uninstall while locked
    $staleDeps = Join-Path $PluginRoot "skills\windows-gui\scripts\mcp_deps"
    if ((Test-Path $staleDeps) -and (-not (Test-Path (Join-Path $staleDeps "mcp")))) {
        Remove-Item $staleDeps -Recurse -Force -ErrorAction SilentlyContinue
    }

    # 3. Register persistent daemon (AtLogOn Scheduled Task with all 4 reliability safeguards; Startup fallback in -Standard)
    $taskArgs = ('-X utf8 "{0}" --transport streamable-http --host 127.0.0.1 --port {1} --token-file "{2}"' -f $ServerScript, $Port, $TokenFile)
    $startupShortcut = Join-Path (Join-Path $StartMenuDir "Startup") "Windows GUI MCP.lnk"
    $startMenuShortcut = Join-Path $StartMenuDir "Windows GUI MCP.lnk"
    $usedScheduledTask = $false

    if (-not $Standard) {
        if (Test-Path $startupShortcut) { Remove-Item $startupShortcut -Force -ErrorAction SilentlyContinue }
        $action = New-ScheduledTaskAction -Execute $PythonW -Argument $taskArgs -WorkingDirectory $PluginRoot
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $TargetUser
        $principal = New-ScheduledTaskPrincipal -UserId $TargetUser -LogonType Interactive -RunLevel Highest
        $settings = New-ScheduledTaskSettingsSet `
            -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries `
            -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
            -RestartCount 3 `
            -RestartInterval (New-TimeSpan -Minutes 1) `
            -MultipleInstances IgnoreNew

        $null = Register-ScheduledTask `
            -TaskName $TaskName `
            -Action $action `
            -Trigger $trigger `
            -Principal $principal `
            -Settings $settings `
            -Description "Elevated Antigravity Windows GUI MCP Server (Streamable HTTP on WinSta0\Default)"

        Write-Log "Registered Scheduled Task '$TaskName' (AtLogOn, Interactive, RunLevel Highest, 4 safeguards)."
        Start-ScheduledTask -TaskName $TaskName
        $usedScheduledTask = $true
    } else {
        try {
            $action = New-ScheduledTaskAction -Execute $PythonW -Argument $taskArgs -WorkingDirectory $PluginRoot
            $trigger = New-ScheduledTaskTrigger -AtLogOn -User $TargetUser
            $principal = New-ScheduledTaskPrincipal -UserId $TargetUser -LogonType Interactive -RunLevel Limited
            $settings = New-ScheduledTaskSettingsSet `
                -AllowStartIfOnBatteries `
                -DontStopIfGoingOnBatteries `
                -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
                -RestartCount 3 `
                -RestartInterval (New-TimeSpan -Minutes 1) `
                -MultipleInstances IgnoreNew
            $null = Register-ScheduledTask `
                -TaskName $TaskName `
                -Action $action `
                -Trigger $trigger `
                -Principal $principal `
                -Settings $settings `
                -Description "Standard Antigravity Windows GUI MCP Server (Streamable HTTP on WinSta0\Default)" `
                -ErrorAction Stop
            if (Test-Path $startupShortcut) { Remove-Item $startupShortcut -Force -ErrorAction SilentlyContinue }
            Write-Log "Registered Scheduled Task '$TaskName' (AtLogOn, Interactive, RunLevel Limited, 4 safeguards)."
            Start-ScheduledTask -TaskName $TaskName
            $usedScheduledTask = $true
        } catch {
            Write-Log "Using Startup-folder auto-start for standard non-UAC mode..."
            New-DesktopShortcut `
                -ShortcutPath $startupShortcut `
                -TargetPath $PythonW `
                -Arguments $taskArgs `
                -WorkingDirectory $PluginRoot `
                -Description "Windows GUI MCP Persistent Background Service" `
                -IconLocation $LogoIco `
                -WindowStyle 7
            Start-Process -FilePath $PythonW -ArgumentList $taskArgs -WorkingDirectory $PluginRoot -WindowStyle Hidden
        }
    }

    Write-Log "Waiting for http://127.0.0.1:$Port/mcp ..."

    $endpoint = "http://127.0.0.1:$Port/mcp"
    $headers = @{
        "Authorization" = "Bearer $token"
        "Accept"        = "application/json, text/event-stream"
        "Content-Type"  = "application/json"
    }
    $doctorReq = @{
        jsonrpc = "2.0"
        id      = 1
        method  = "tools/call"
        params  = @{
            name      = "gui_doctor"
            arguments = @{}
        }
    } | ConvertTo-Json -Depth 5 -Compress

    $verified = $false
    $doctorData = $null
    $lastError = ""
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 500
        try {
            $resp = Invoke-RestMethod -Uri $endpoint -Method Post -Headers $headers -Body $doctorReq -TimeoutSec 10
            if ($resp -and $resp.PSObject.Properties["result"] -and $resp.result) {
                $resObj = $resp.result
                if ($resObj.PSObject.Properties["structuredContent"] -and $resObj.structuredContent) {
                    $doctorData = $resObj.structuredContent
                } elseif ($resObj.PSObject.Properties["content"] -and $resObj.content -and $resObj.content.Count -gt 0 -and $resObj.content[0].PSObject.Properties["text"]) {
                    $doctorData = $resObj.content[0].text | ConvertFrom-Json
                }
                if ($doctorData -and $doctorData.PSObject.Properties["Passed"] -and $doctorData.Passed) {
                    $verified = $true
                    break
                }
            }
        } catch {
            $lastError = $_.Exception.Message
        }
    }

    if (-not $verified) {
        Write-Log "ERROR: HTTP MCP daemon did not pass gui_doctor within 15s."
        if ($lastError) { Write-Log "Last HTTP error: $lastError" }
        if (Test-Path $ServerLogFile) {
            Write-Log "Tail of http_server.log:"
            Get-Content $ServerLogFile -Tail 20 | ForEach-Object { Write-Log "  $_" }
        }
        throw "Verification failed; mcp_config.json was NOT modified."
    }

    Write-Log ("Verified live! Desktop={0} Interactive={1} IsElevated={2} Transport={3} Windows={4} PID={5}" -f `
        $doctorData.Desktop, $doctorData.InteractiveDesktop, $doctorData.IsElevated, `
        $doctorData.Transport, $doctorData.WindowCount, $doctorData.PID)

    if ((-not $Standard) -and (-not $doctorData.IsElevated)) {
        Write-Log "WARNING: Daemon responded healthy, but IsElevated was false."
    }

    # 4. Create Start Menu shortcut so user can relaunch easily after quitting from tray icon
    try {
        if ($usedScheduledTask) {
            $psCmd = "try { Start-ScheduledTask -TaskName '$TaskName' -ErrorAction Stop } catch { Start-Process powershell.exe -Verb RunAs -WindowStyle Hidden -ArgumentList '-NoProfile -WindowStyle Hidden -Command Start-ScheduledTask -TaskName $TaskName' }"
            New-DesktopShortcut `
                -ShortcutPath $startMenuShortcut `
                -TargetPath "powershell.exe" `
                -Arguments "-NoProfile -WindowStyle Hidden -Command `"$psCmd`"" `
                -WorkingDirectory $PluginRoot `
                -Description "Start Windows GUI MCP Background Service" `
                -IconLocation $LogoIco `
                -WindowStyle 7
        } else {
            New-DesktopShortcut `
                -ShortcutPath $startMenuShortcut `
                -TargetPath $PythonW `
                -Arguments $taskArgs `
                -WorkingDirectory $PluginRoot `
                -Description "Start Windows GUI MCP Background Service" `
                -IconLocation $LogoIco `
                -WindowStyle 7
        }
        Write-Log "Created Start Menu shortcut: $startMenuShortcut"
    } catch {
        Write-Log "Note: could not create Start Menu shortcut: $($_.Exception.Message)"
    }

    # 5. Back up stdio config once and switch mcp_config.json to Streamable HTTP
    if ((Test-Path $McpConfigFile) -and (-not (Test-Path $McpBackupFile))) {
        Copy-Item $McpConfigFile $McpBackupFile -Force
        Write-Log "Backed up previous mcp_config.json to $McpBackupFile"
    }

    $mcpConfigObj = [ordered]@{
        mcpServers = [ordered]@{
            desktop = [ordered]@{
                serverUrl = $endpoint
                headers   = [ordered]@{
                    Authorization = "Bearer $token"
                }
            }
        }
    }
    $mcpJson = ($mcpConfigObj | ConvertTo-Json -Depth 6) + "`n"
    [System.IO.File]::WriteAllText($McpConfigFile, $mcpJson, [System.Text.UTF8Encoding]::new($false))
    $null = & icacls $McpConfigFile /inheritance:r /grant:r "${TargetUser}:(F)" "SYSTEM:(F)" "Administrators:(F)" 2>&1

    Write-Log "Updated $McpConfigFile to Streamable HTTP mode (system tray icon active)."
    Write-Log ""
    Write-Log "DONE! Next step in Antigravity:"
    Write-Log "  Open Customizations -> Installed -> MCP Servers -> click Restart on 'windows-gui_desktop'"
    Write-Log "  (or toggle the 'Windows GUI Automation' plugin off and back on)."
    Write-Log ""
    Write-Log "For other MCP clients (Claude Desktop / Cursor / Codex), copy mcp_config.json's serverUrl + Authorization header."
    Write-Log "To revert to Stdio mode at any time, run:"
    Write-Log ('  powershell -ExecutionPolicy Bypass -File "{0}"' -f (Join-Path $ScriptsDir "uninstall_elevated_service.ps1"))
    exit 0
} catch {
    Write-Log ("FAILED: {0}" -f $_.Exception.Message)
    exit 1
}
