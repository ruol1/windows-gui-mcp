param(
    [ValidateSet("list", "dismiss", "dismiss_all")]
    [string]$Action = "list",
    [int]$Limit = 20,
    [string]$AppFilter = "",
    [string]$TextFilter = "",
    [int]$Index = 0,
    [UInt32]$NotificationId = 0
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and
    $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-WinRT($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}

try {
    $null = [Windows.UI.Notifications.Management.UserNotificationListener, Windows.UI.Notifications, ContentType=WindowsRuntime]
    $null = [Windows.UI.Notifications.NotificationKinds, Windows.UI.Notifications, ContentType=WindowsRuntime]
    $null = [Windows.UI.Notifications.UserNotification, Windows.UI.Notifications, ContentType=WindowsRuntime]
    $null = [Windows.UI.Notifications.KnownNotificationBindings, Windows.UI.Notifications, ContentType=WindowsRuntime]

    $listener = [Windows.UI.Notifications.Management.UserNotificationListener]::Current
    $status = $listener.GetAccessStatus().ToString()
    if ($status -ne "Allowed") {
        @{ ok = $false; access_status = $status; error = "WinRT UserNotificationListener access status is '$status'." } | ConvertTo-Json -Compress
        exit 1
    }

    $listType = [System.Collections.Generic.IReadOnlyList[Windows.UI.Notifications.UserNotification]]
    $notifs = Await-WinRT ($listener.GetNotificationsAsync([Windows.UI.Notifications.NotificationKinds]::Toast)) $listType

    $items = New-Object System.Collections.Generic.List[object]
    foreach ($n in $notifs) {
        $appName = ""
        try { $appName = $n.AppInfo.DisplayInfo.DisplayName } catch {}
        if (-not $appName) {
            try { $appName = $n.AppInfo.AppUserModelId } catch {}
        }

        $texts = New-Object System.Collections.Generic.List[string]
        try {
            $binding = $n.Notification.Visual.GetBinding([Windows.UI.Notifications.KnownNotificationBindings]::ToastGeneric)
            if ($null -ne $binding) {
                foreach ($t in $binding.GetTextElements()) {
                    if ($t.Text) { $texts.Add($t.Text.Trim()) }
                }
            }
        } catch {}

        $title = if ($texts.Count -ge 1) { $texts[0] } else { "" }
        $body = if ($texts.Count -ge 2) { ($texts.GetRange(1, $texts.Count - 1) -join "`n") } else { "" }
        $fullText = ($texts -join " ")

        if ($AppFilter -and ($appName.ToLowerInvariant() -notlike "*$($AppFilter.ToLowerInvariant())*")) {
            continue
        }
        if ($TextFilter -and ($fullText.ToLowerInvariant() -notlike "*$($TextFilter.ToLowerInvariant())*")) {
            continue
        }

        $items.Add([ordered]@{
            id         = [uint32]$n.Id
            app        = $appName
            title      = $title
            body       = $body
            created_at = $n.CreationTime.ToString("o")
        })
    }

    # Newest first
    $ordered = @($items | Sort-Object -Property created_at -Descending)

    if ($Action -eq "list") {
        $capped = @($ordered | Select-Object -First $Limit)
        for ($i = 0; $i -lt $capped.Count; $i++) {
            $capped[$i]["index"] = $i + 1
        }
        @{
            ok            = $true
            method        = "winrt_headless"
            access_status = $status
            total_count   = $ordered.Count
            count         = $capped.Count
            notifications = $capped
        } | ConvertTo-Json -Depth 5 -Compress
        exit 0
    }

    if ($Action -eq "dismiss") {
        $targetId = $NotificationId
        if ($targetId -eq 0) {
            if ($Index -lt 1 -or $Index -gt $ordered.Count) {
                @{ ok = $false; error = "Notification index $Index out of range (total=$($ordered.Count))." } | ConvertTo-Json -Compress
                exit 1
            }
            $targetId = [uint32]$ordered[$Index - 1]["id"]
        }
        $listener.RemoveNotification($targetId)
        @{ ok = $true; method = "winrt_headless"; dismissed_id = $targetId } | ConvertTo-Json -Compress
        exit 0
    }

    if ($Action -eq "dismiss_all") {
        if (-not $AppFilter -and -not $TextFilter) {
            $listener.ClearNotifications()
            @{ ok = $true; method = "winrt_headless"; cleared_count = $ordered.Count } | ConvertTo-Json -Compress
            exit 0
        }
        $removed = 0
        foreach ($it in $ordered) {
            try {
                $listener.RemoveNotification([uint32]$it["id"])
                $removed++
            } catch {}
        }
        @{ ok = $true; method = "winrt_headless"; cleared_count = $removed } | ConvertTo-Json -Compress
        exit 0
    }
} catch {
    @{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress
    exit 1
}
