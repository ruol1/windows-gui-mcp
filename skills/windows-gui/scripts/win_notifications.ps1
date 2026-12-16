param(
    [ValidateSet("list", "dismiss", "dismiss_all")]
    [string]$Action = "list",
    [int]$Limit = 20,
    [string]$AppFilter = "",
    [string]$TextFilter = "",
    [int]$Index = 0,
    [UInt32]$NotificationId = 0
)

# Both the warm worker and the standalone shell use exactly the same selection.
function Invoke-WinNotifications($p, $method) {
    try {
        $listener = [Windows.UI.Notifications.Management.UserNotificationListener]::Current
        $status = $listener.GetAccessStatus().ToString()
        if ($status -ne "Allowed") {
            return [ordered]@{ ok = $false; access_status = $status; error = "WinRT UserNotificationListener access status is '$status'." }
        }
        $listType = [System.Collections.Generic.IReadOnlyList[Windows.UI.Notifications.UserNotification]]
        $notifs = Await-WinRT ($listener.GetNotificationsAsync([Windows.UI.Notifications.NotificationKinds]::Toast)) $listType
        $bindingName = [Windows.UI.Notifications.KnownNotificationBindings]::ToastGeneric
    } catch {
        return @{ ok=$false; error_code="NOTIFICATIONS_NOT_READY"; error=$_.Exception.Message }
    }
    return Invoke-NotificationSelection $p $method $listener $notifs $bindingName
}

function Invoke-NotificationSelection($p, $method, $listener, $notifs, $bindingName) {
    $act = if ($p.action) { [string]$p.action } else { "list" }
    $limit = if ($p.limit) { [int]$p.limit } else { 20 }
    $appFilter = if ($p.app_filter) { [string]$p.app_filter } else { "" }
    $textFilter = if ($p.text_filter) { [string]$p.text_filter } else { "" }
    $idx = if ($p.index) { [int]$p.index } else { 0 }
    $notifId = if ($p.notification_id) { [uint32]$p.notification_id } else { [uint32]0 }

    # Sort the typed timestamps before projecting into ordered dictionaries.
    # A fixed tie break keeps 1-based indices stable across enumerations.
    if ($act -eq 'list' -or ($act -eq 'dismiss' -and !$notifId)) {
        $notifs = @($notifs | Sort-Object -Property CreationTime,Id -Descending)
    }
    $items = New-Object System.Collections.Generic.List[object]
    foreach ($n in $notifs) {
        if ($act -eq 'dismiss' -and $notifId -and $n.Id -ne $notifId) { continue }
        [string]$appName = ""
        try { $appName = $n.AppInfo.DisplayInfo.DisplayName } catch {}
        if (!$appName) { try { $appName = $n.AppInfo.AppUserModelId } catch {} }
        if ($appFilter -and $appName.IndexOf($appFilter, [StringComparison]::OrdinalIgnoreCase) -lt 0) { continue }
        $texts = New-Object System.Collections.Generic.List[string]
        try {
            $binding = $n.Notification.Visual.GetBinding($bindingName)
            if ($null -ne $binding) {
                foreach ($t in $binding.GetTextElements()) {
                    if ($t.Text) { $texts.Add($t.Text.Trim()) }
                }
            }
        } catch {}
        $title = if ($texts.Count -ge 1) { $texts[0] } else { "" }
        $body = if ($texts.Count -ge 2) { ($texts.GetRange(1, $texts.Count - 1) -join "`n") } else { "" }
        $fullText = ($texts -join " ")
        if ($textFilter -and $fullText.IndexOf($textFilter, [StringComparison]::OrdinalIgnoreCase) -lt 0) { continue }
        $items.Add([ordered]@{
            id = [uint32]$n.Id; app = $appName; title = $title; body = $body
            created_at = $n.CreationTime.ToString("o")
        })
    }
    if ($act -eq "list") {
        $capped = @($items | Select-Object -First $limit)
        for ($i = 0; $i -lt $capped.Count; $i++) { $capped[$i]["index"] = $i + 1 }
        return [ordered]@{
            ok = $true; method = $method; access_status = 'Allowed'
            total_count = $items.Count; count = $capped.Count; notifications = $capped
        }
    }
    $uncertain = @{ok=$false; method=$method; error_code='ACTION_UNCERTAIN'; do_not_retry=$true
                   error='Notification removal was not confirmed. Check the current list before retrying.'}
    if ($act -eq "dismiss") {
        if ($notifId) { $idx = 1 }
        if ($idx -lt 1 -or $idx -gt $items.Count) {
            return @{ok=$false; error_code="NOTIFICATION_NOT_FOUND"; error="Notification not in the current list."}
        }
        $targetId = $items[$idx - 1]["id"]
        try { $listener.RemoveNotification($targetId) } catch { return $uncertain }
        return [ordered]@{ ok=$true; method=$method; dismissed_id=$targetId }
    }
    if ($act -eq "dismiss_all") {
        if (!$appFilter -and !$textFilter) {
            try { $listener.ClearNotifications() } catch { return $uncertain }
            return [ordered]@{ ok=$true; method=$method; cleared_count=$items.Count }
        }
        $removed = 0
        foreach ($it in $items) {
            try { $listener.RemoveNotification($it["id"]); $removed++ } catch { continue }
        }
        if ($removed -ne $items.Count) {
            $uncertain.cleared_count = $removed
            $uncertain.failed_count = $items.Count - $removed
            return $uncertain
        }
        return [ordered]@{ ok=$true; method=$method; cleared_count=$removed }
    }
    return @{ok=$false; error="Unknown notifications action: $act"}
}
if ($MyInvocation.InvocationName -eq '.') { return }

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

function Await-WinRT($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}

try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime

    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and
        $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]
    $null = [Windows.UI.Notifications.Management.UserNotificationListener, Windows.UI.Notifications, ContentType=WindowsRuntime]
    $null = [Windows.UI.Notifications.NotificationKinds, Windows.UI.Notifications, ContentType=WindowsRuntime]
    $null = [Windows.UI.Notifications.UserNotification, Windows.UI.Notifications, ContentType=WindowsRuntime]
    $null = [Windows.UI.Notifications.KnownNotificationBindings, Windows.UI.Notifications, ContentType=WindowsRuntime]
} catch {
    @{ok=$false; error_code='NOTIFICATIONS_NOT_READY'; error=$_.Exception.Message} | ConvertTo-Json -Compress
    exit 1
}

try {
    $params = @{action=$Action; limit=$Limit; app_filter=$AppFilter; text_filter=$TextFilter
                index=$Index; notification_id=$NotificationId}
    $result = Invoke-WinNotifications $params 'winrt_headless'
    $result | ConvertTo-Json -Depth 5 -Compress
    if (!$result.ok) { exit 1 }
} catch {
    @{ok=$false; error=$_.Exception.Message} | ConvertTo-Json -Compress
    exit 1
}
