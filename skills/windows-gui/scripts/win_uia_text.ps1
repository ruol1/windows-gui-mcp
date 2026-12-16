param(
    [Parameter(Mandatory = $true)]
    [Int64]$Hwnd,
    [int]$MaxChars = 30000,
    [int]$MaxNodes = 3000,
    [int]$TimeoutMs = 8000,
    [switch]$IncludeLinks,
    [switch]$IncludeChrome
)

$ErrorActionPreference = "Stop"
# The worker initializes SetProcessDpiAwarenessContext for both entry points.
. (Join-Path $PSScriptRoot "win_worker.ps1")
try {
    $result = Handle-UiaText @{
        hwnd=$Hwnd; max_chars=$MaxChars; max_nodes=$MaxNodes; timeout_ms=$TimeoutMs
        include_links=[bool]$IncludeLinks; include_chrome=[bool]$IncludeChrome
    }
} catch {
    $result = @{ ok=$false; error=$_.Exception.Message }
}
$result | ConvertTo-Json -Depth 8 -Compress
