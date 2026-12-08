# Persistent JSON-RPC-over-stdio (or authenticated loopback socket for Medium-Integrity Office COM)
# PowerShell Worker for windows-gui MCP server.
# Pre-loads WinRT OCR, UIAutomationClient, UserNotificationListener, Core Audio COM, and native Office COM.

param(
    [switch]$OfficeOnly,
    [int]$ConnectPort = 0,
    [string]$AuthFile = ""
)

$ErrorActionPreference = "Stop"
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$script:AudioReady = $false
$script:OcrEngines = @{}

if (-not $OfficeOnly) {
# One-time assembly loads
Add-Type -AssemblyName System.Runtime.WindowsRuntime
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes

$script:AsTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and
    $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-WinRT($WinRtTask, $ResultType) {
    $asTask = $script:AsTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}

# Pre-load WinRT types once
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]
try {
    $null = [Windows.UI.Notifications.Management.UserNotificationListener, Windows.UI.Notifications, ContentType=WindowsRuntime]
    $null = [Windows.UI.Notifications.NotificationKinds, Windows.UI.Notifications, ContentType=WindowsRuntime]
    $null = [Windows.UI.Notifications.UserNotification, Windows.UI.Notifications, ContentType=WindowsRuntime]
    $null = [Windows.UI.Notifications.KnownNotificationBindings, Windows.UI.Notifications, ContentType=WindowsRuntime]
} catch {}

# One-time Core Audio COM interop compile
try {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

namespace WinGuiWorkerAudio {
    [Guid("5CDF2C82-841E-4546-9722-0CF74078229A"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAudioEndpointVolume {
        int RegisterControlChangeNotify(IntPtr pNotify);
        int UnregisterControlChangeNotify(IntPtr pNotify);
        int GetChannelCount(out uint pnChannelCount);
        int SetMasterVolumeLevel(float fLevelDB, ref Guid pguidEventContext);
        int SetMasterVolumeLevelScalar(float fLevel, ref Guid pguidEventContext);
        int GetMasterVolumeLevel(out float pfLevelDB);
        int GetMasterVolumeLevelScalar(out float pfLevel);
        int SetChannelVolumeLevel(uint nChannel, float fLevelDB, ref Guid pguidEventContext);
        int SetChannelVolumeLevelScalar(uint nChannel, float fLevel, ref Guid pguidEventContext);
        int GetChannelVolumeLevel(uint nChannel, out float pfLevelDB);
        int GetChannelVolumeLevelScalar(uint nChannel, out float pfLevel);
        int SetMute([MarshalAs(UnmanagedType.Bool)] bool bMute, ref Guid pguidEventContext);
        int GetMute([MarshalAs(UnmanagedType.Bool)] out bool pbMute);
    }

    [Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IMMDevice {
        int Activate(ref Guid id, int clsCtx, IntPtr activationParams, [MarshalAs(UnmanagedType.IUnknown)] out object interfacePointer);
    }

    [Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IMMDeviceEnumerator {
        int EnumAudioEndpoints(int dataFlow, int stateMask, out IntPtr devices);
        int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice endpoint);
    }

    [ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")]
    class MMDeviceEnumeratorComObject {}

    public static class MasterVolume {
        private static IAudioEndpointVolume GetEndpoint() {
            var enumerator = (IMMDeviceEnumerator)(new MMDeviceEnumeratorComObject());
            IMMDevice dev;
            Marshal.ThrowExceptionForHR(enumerator.GetDefaultAudioEndpoint(0, 1, out dev));
            Guid iid = typeof(IAudioEndpointVolume).GUID;
            object obj;
            Marshal.ThrowExceptionForHR(dev.Activate(ref iid, 23, IntPtr.Zero, out obj));
            return (IAudioEndpointVolume)obj;
        }

        public static string GetState() {
            var ep = GetEndpoint();
            float scalar;
            bool muted;
            Marshal.ThrowExceptionForHR(ep.GetMasterVolumeLevelScalar(out scalar));
            Marshal.ThrowExceptionForHR(ep.GetMute(out muted));
            return string.Format(System.Globalization.CultureInfo.InvariantCulture, "{0:F0}|{1}", Math.Round(scalar * 100.0), muted ? "true" : "false");
        }

        public static string SetState(int level, int muteFlag) {
            var ep = GetEndpoint();
            Guid ctx = Guid.Empty;
            if (level >= 0 && level <= 100) {
                Marshal.ThrowExceptionForHR(ep.SetMasterVolumeLevelScalar(level / 100.0f, ref ctx));
            }
            if (muteFlag == 0 || muteFlag == 1) {
                Marshal.ThrowExceptionForHR(ep.SetMute(muteFlag == 1, ref ctx));
            }
            return GetState();
        }
    }
}
'@
    $script:AudioReady = $true
} catch {
    $script:AudioReady = $false
}

# Cached UIA constants
$script:UiaWalker   = [System.Windows.Automation.TreeWalker]::ContentViewWalker
$script:CT_Document = [System.Windows.Automation.ControlType]::Document
$script:CT_Text     = [System.Windows.Automation.ControlType]::Text
$script:CT_Edit     = [System.Windows.Automation.ControlType]::Edit
$script:CT_Hyperlink= [System.Windows.Automation.ControlType]::Hyperlink
$script:CT_ListItem = [System.Windows.Automation.ControlType]::ListItem
$script:CT_TreeItem = [System.Windows.Automation.ControlType]::TreeItem
$script:CT_DataItem = [System.Windows.Automation.ControlType]::DataItem
$script:CT_Header   = [System.Windows.Automation.ControlType]::HeaderItem
$script:CT_TitleBar = [System.Windows.Automation.ControlType]::TitleBar
$script:CT_MenuBar  = [System.Windows.Automation.ControlType]::MenuBar
$script:CT_ToolBar  = [System.Windows.Automation.ControlType]::ToolBar
$script:CT_Tab      = [System.Windows.Automation.ControlType]::Tab
$script:CT_TabItem  = [System.Windows.Automation.ControlType]::TabItem
$script:CT_ScrollBar= [System.Windows.Automation.ControlType]::ScrollBar
$script:TextPat     = [System.Windows.Automation.TextPattern]::Pattern
$script:ValuePat    = [System.Windows.Automation.ValuePattern]::Pattern
$script:ChromeAids  = @("Minimize", "Maximize", "Close", "Minimize-Restore", "Maximize-Restore", "TitleBar", "SystemMenuBar")
}

function Get-CachedOcrEngine([string]$Lang) {
    $key = if ($Lang) { $Lang } else { "auto" }
    if ($script:OcrEngines.ContainsKey($key)) {
        return $script:OcrEngines[$key]
    }
    $engine = $null
    if ($Lang -and $Lang -ne "auto") {
        $langObj = [Windows.Globalization.Language]::new($Lang)
        if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($langObj)) {
            $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langObj)
        }
    }
    if ($null -eq $engine) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    }
    if ($null -eq $engine) {
        throw "No supported Windows OCR engine found for language '$Lang'."
    }
    $script:OcrEngines[$key] = $engine
    return $engine
}

function Get-ElTextPattern($el, [int]$limit) {
    try {
        $pat = $null
        if ($el.TryGetCurrentPattern($script:TextPat, [ref]$pat) -and $pat -ne $null) {
            $range = $pat.DocumentRange
            if ($range -ne $null) {
                $txt = $range.GetText($limit)
                if ($null -ne $txt) { return $txt }
            }
        }
    } catch {}
    return $null
}

function Get-ElValue($el) {
    try {
        $pat = $null
        if ($el.TryGetCurrentPattern($script:ValuePat, [ref]$pat) -and $pat -ne $null) {
            return $pat.Current.Value
        }
    } catch {}
    return $null
}

function Handle-Ocr($p) {
    $imagePath = [string]$p.image_path
    $lang = if ($p.lang) { [string]$p.lang } else { "zh-Hans-CN" }
    $fullPath = (Resolve-Path -LiteralPath $imagePath).Path
    $file = Await-WinRT ([Windows.Storage.StorageFile]::GetFileFromPathAsync($fullPath)) ([Windows.Storage.StorageFile])
    $stream = Await-WinRT ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $bitmap = $null
    try {
        $decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $engine = Get-CachedOcrEngine $lang
        $ocrResult = Await-WinRT ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])

        $linesOut = New-Object System.Collections.Generic.List[object]
        foreach ($line in $ocrResult.Lines) {
            $wordsOut = New-Object System.Collections.Generic.List[object]
            $minX = [double]::PositiveInfinity
            $minY = [double]::PositiveInfinity
            $maxX = [double]::NegativeInfinity
            $maxY = [double]::NegativeInfinity
            foreach ($w in $line.Words) {
                $r = $w.BoundingRect
                if ($r.X -lt $minX) { $minX = $r.X }
                if ($r.Y -lt $minY) { $minY = $r.Y }
                if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
                if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
                $wordsOut.Add([ordered]@{
                    text = $w.Text
                    x    = [math]::Round($r.X, 1)
                    y    = [math]::Round($r.Y, 1)
                    w    = [math]::Round($r.Width, 1)
                    h    = [math]::Round($r.Height, 1)
                })
            }
            if ($wordsOut.Count -gt 0) {
                $linesOut.Add([ordered]@{
                    text  = $line.Text
                    x     = [math]::Round($minX, 1)
                    y     = [math]::Round($minY, 1)
                    w     = [math]::Round($maxX - $minX, 1)
                    h     = [math]::Round($maxY - $minY, 1)
                    words = $wordsOut.ToArray()
                })
            }
        }
        return [ordered]@{
            ok           = $true
            lang         = $engine.RecognizerLanguage.LanguageTag
            image_width  = $bitmap.PixelWidth
            image_height = $bitmap.PixelHeight
            text         = $ocrResult.Text
            lines        = $linesOut.ToArray()
        }
    } finally {
        if ($null -ne $bitmap) { try { $bitmap.Dispose() } catch {} }
        $stream.Dispose()
    }
}

function Handle-UiaText($p) {
    $hwnd = [Int64]$p.hwnd
    $maxChars = if ($p.max_chars) { [int]$p.max_chars } else { 30000 }
    $maxNodes = if ($p.max_nodes) { [int]$p.max_nodes } else { 3000 }
    $timeoutMs = if ($p.timeout_ms) { [int]$p.timeout_ms } else { 8000 }
    $includeLinks = [bool]$p.include_links
    $includeChrome = [bool]$p.include_chrome

    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$hwnd)
    if ($null -eq $root) {
        return [ordered]@{ ok = $false; error = "AutomationElement.FromHandle returned null for HWND $hwnd" }
    }
    $title = ""
    try { $title = $root.Current.Name } catch {}

    # Find Document roots (BFS)
    $docList = New-Object System.Collections.Generic.List[object]
    if (-not $includeChrome) {
        $queue = New-Object System.Collections.Generic.Queue[object]
        $queue.Enqueue(@($root, 0))
        $visited = 0
        while ($queue.Count -gt 0 -and $visited -lt 1200 -and $sw.ElapsedMilliseconds -lt ($timeoutMs / 2)) {
            $pair = $queue.Dequeue()
            $cur = $pair[0]
            $depth = $pair[1]
            $visited++
            try {
                $ct = $cur.Current.ControlType
                if ($ct -eq $script:CT_Document) {
                    if (-not $cur.Current.IsOffscreen) {
                        $docList.Add($cur)
                        continue
                    }
                }
                if ($ct -eq $script:CT_TitleBar -or $ct -eq $script:CT_MenuBar -or $ct -eq $script:CT_ToolBar -or $ct -eq $script:CT_Tab -or $ct -eq $script:CT_TabItem -or $ct -eq $script:CT_ScrollBar) {
                    continue
                }
                if ($depth -lt 12) {
                    $child = $script:UiaWalker.GetFirstChild($cur)
                    while ($null -ne $child -and $visited -lt 1200) {
                        $queue.Enqueue(@($child, $depth + 1))
                        $child = $script:UiaWalker.GetNextSibling($child)
                    }
                }
            } catch {}
        }
    }

    $docBounds = $null
    $bestArea = 0
    foreach ($d in $docList) {
        try {
            $r = $d.Current.BoundingRectangle
            if ($null -ne $r -and -not [Double]::IsInfinity($r.Width) -and -not [Double]::IsInfinity($r.Height) -and -not [Double]::IsNaN($r.Width) -and -not [Double]::IsNaN($r.Height)) {
                $w = [int][Math]::Round($r.Width)
                $h = [int][Math]::Round($r.Height)
                if ($w -ge 80 -and $h -ge 80) {
                    $area = $w * $h
                    if ($area -gt $bestArea) {
                        $bestArea = $area
                        $docBounds = @([int][Math]::Round($r.X), [int][Math]::Round($r.Y), $w, $h)
                    }
                }
            }
        } catch {}
    }

    $scanRoots = if ($docList.Count -gt 0) { $docList.ToArray() } else { @($root) }
    $sourceScope = if ($docList.Count -gt 0) { "document" } else { "window" }

    $textPatternChunks = New-Object System.Collections.Generic.List[string]
    $walkChunks = New-Object System.Collections.Generic.List[string]
    $links = New-Object System.Collections.Generic.List[object]
    $seenLinks = New-Object System.Collections.Generic.HashSet[string]
    $seenLines = New-Object System.Collections.Generic.HashSet[string]
    $seenTp = New-Object System.Collections.Generic.HashSet[string]
    $nodesVisited = 0
    $budgetHit = $false

    foreach ($sr in $scanRoots) {
        $tpText = Get-ElTextPattern $sr ($maxChars + 2000)
        if ($tpText -and $tpText.Trim().Length -gt 0) {
            if ($seenTp.Add($tpText.Trim())) {
                $textPatternChunks.Add($tpText)
            }
        }
    }

    $needTextWalk = ($textPatternChunks.Count -eq 0)
    $needWalk = $needTextWalk -or $includeLinks

    if ($needWalk) {
        foreach ($sr in $scanRoots) {
            $stack = New-Object System.Collections.Generic.Stack[object]
            $stack.Push(@($sr, 0))
            while ($stack.Count -gt 0) {
                if ($nodesVisited -ge $maxNodes -or $sw.ElapsedMilliseconds -ge $timeoutMs) {
                    $budgetHit = $true
                    break
                }
                $pair = $stack.Pop()
                $el = $pair[0]
                $depth = $pair[1]
                $nodesVisited++
                try {
                    $ct = $el.Current.ControlType
                    if (-not $includeChrome -and $sourceScope -eq "window") {
                        if ($ct -eq $script:CT_TitleBar -or $ct -eq $script:CT_MenuBar -or $ct -eq $script:CT_ScrollBar) {
                            continue
                        }
                        $aid = $el.Current.AutomationId
                        if ($aid -and ($script:ChromeAids -contains $aid)) {
                            continue
                        }
                    }

                    if ($includeLinks -and $ct -eq $script:CT_Hyperlink) {
                        $lname = ($el.Current.Name -as [string])
                        if ($null -eq $lname) { $lname = "" }
                        $lname = $lname.Trim()
                        $lurl = Get-ElValue $el
                        if ($null -ne $lurl) { $lurl = $lurl.Trim() } else { $lurl = "" }
                        if ($lname.Length -gt 0 -or $lurl.Length -gt 0) {
                            $lkey = "$lname||$lurl"
                            if ($seenLinks.Add($lkey)) {
                                $links.Add([ordered]@{ text = $lname; url = $lurl })
                            }
                        }
                    }

                    if ($needTextWalk) {
                        if ($ct -eq $script:CT_Edit -or $ct -eq $script:CT_Document) {
                            $etp = Get-ElTextPattern $el ($maxChars + 2000)
                            if ($etp -and $etp.Trim().Length -gt 0) {
                                if ($seenTp.Add($etp.Trim())) { $textPatternChunks.Add($etp) }
                                if (-not $includeLinks) { continue }
                            } else {
                                $eval = Get-ElValue $el
                                if ($eval -and $eval.Trim().Length -gt 0) {
                                    $vclean = $eval.Trim()
                                    if ($seenLines.Add("V:" + $vclean)) { $walkChunks.Add($vclean) }
                                }
                            }
                        } elseif ($ct -eq $script:CT_Text -or $ct -eq $script:CT_Hyperlink -or $ct -eq $script:CT_Header) {
                            $nm = ($el.Current.Name -as [string])
                            if ($nm -and $nm.Trim().Length -gt 0) { $walkChunks.Add($nm.Trim()) }
                        } elseif ($ct -eq $script:CT_ListItem -or $ct -eq $script:CT_TreeItem -or $ct -eq $script:CT_DataItem) {
                            $nm = ($el.Current.Name -as [string])
                            if ($nm -and $nm.Trim().Length -gt 0) {
                                $firstC = $null
                                try { $firstC = $script:UiaWalker.GetFirstChild($el) } catch {}
                                if ($null -eq $firstC) { $walkChunks.Add($nm.Trim()) }
                            }
                        }
                    }

                    if ($depth -lt 25) {
                        $children = New-Object System.Collections.Generic.List[object]
                        $c = $script:UiaWalker.GetFirstChild($el)
                        while ($null -ne $c -and ($nodesVisited + $children.Count) -lt ($maxNodes + 200)) {
                            $children.Add($c)
                            $c = $script:UiaWalker.GetNextSibling($c)
                        }
                        for ($i = $children.Count - 1; $i -ge 0; $i--) {
                            $stack.Push(@($children[$i], $depth + 1))
                        }
                    }
                } catch {}
            }
            if ($budgetHit) { break }
        }
    }

    $method = "uia_tree"
    $rawText = ""
    $tpJoined = ($textPatternChunks -join "`n").Trim()
    $walkJoined = ($walkChunks -join "`n").Trim()
    if ($tpJoined.Length -gt 0 -and ($tpJoined.Length -ge $walkJoined.Length -or $walkJoined.Length -lt 40)) {
        $method = "uia_text_pattern"
        $rawText = $tpJoined
    } elseif ($walkJoined.Length -gt 0) {
        $method = "uia_tree"
        $rawText = $walkJoined
    }

    if ($rawText.Length -gt 0) {
        $rawText = $rawText.Replace([char]0xFFFC, " ")
        $rawText = $rawText -replace "`r`n", "`n"
        $rawText = $rawText -replace "`r", "`n"
        $rawText = $rawText -replace "[ `t]+`n", "`n"
        $rawText = $rawText -replace "`n{3,}", "`n`n"
        $rawText = $rawText.Trim()
    }

    $totalChars = $rawText.Length
    $truncated = $false
    if ($totalChars -gt $maxChars) {
        $rawText = $rawText.Substring(0, $maxChars)
        $truncated = $true
    }

    return [ordered]@{
        ok              = $true
        method          = $method
        scope           = $sourceScope
        document_count  = $docList.Count
        document_bounds = $docBounds
        window_title    = $title
        elapsed_ms      = [Math]::Round($sw.Elapsed.TotalMilliseconds, 1)
        nodes_visited   = $nodesVisited
        budget_hit      = $budgetHit
        char_count      = $rawText.Length
        total_chars     = $totalChars
        truncated       = $truncated
        text            = $rawText
        link_count      = $links.Count
        links           = $links.ToArray()
    }
}

function Handle-Notifications($p) {
    $act = if ($p.action) { [string]$p.action } else { "list" }
    $limit = if ($p.limit) { [int]$p.limit } else { 20 }
    $appFilter = if ($p.app_filter) { [string]$p.app_filter } else { "" }
    $textFilter = if ($p.text_filter) { [string]$p.text_filter } else { "" }
    $idx = if ($p.index) { [int]$p.index } else { 0 }
    $notifId = if ($p.notification_id) { [uint32]$p.notification_id } else { [uint32]0 }

    $listener = [Windows.UI.Notifications.Management.UserNotificationListener]::Current
    $status = $listener.GetAccessStatus().ToString()
    if ($status -ne "Allowed") {
        return [ordered]@{ ok = $false; access_status = $status; error = "WinRT UserNotificationListener access status is '$status'." }
    }
    $listType = [System.Collections.Generic.IReadOnlyList[Windows.UI.Notifications.UserNotification]]
    $notifs = Await-WinRT ($listener.GetNotificationsAsync([Windows.UI.Notifications.NotificationKinds]::Toast)) $listType
    $items = New-Object System.Collections.Generic.List[object]
    foreach ($n in $notifs) {
        $appName = ""
        try { $appName = $n.AppInfo.DisplayInfo.DisplayName } catch {}
        if (-not $appName) { try { $appName = $n.AppInfo.AppUserModelId } catch {} }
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
        if ($appFilter -and ($appName.ToLowerInvariant() -notlike "*$($appFilter.ToLowerInvariant())*")) { continue }
        if ($textFilter -and ($fullText.ToLowerInvariant() -notlike "*$($textFilter.ToLowerInvariant())*")) { continue }
        $items.Add([ordered]@{
            id         = [uint32]$n.Id
            app        = $appName
            title      = $title
            body       = $body
            created_at = $n.CreationTime.ToString("o")
        })
    }
    $ordered = @($items | Sort-Object -Property created_at -Descending)
    if ($act -eq "list") {
        $capped = @($ordered | Select-Object -First $limit)
        for ($i = 0; $i -lt $capped.Count; $i++) { $capped[$i]["index"] = $i + 1 }
        return [ordered]@{
            ok            = $true
            method        = "winrt_headless_worker"
            access_status = $status
            total_count   = $ordered.Count
            count         = $capped.Count
            notifications = $capped
        }
    }
    if ($act -eq "dismiss") {
        $targetId = $notifId
        if ($targetId -eq 0) {
            if ($idx -lt 1 -or $idx -gt $ordered.Count) {
                return [ordered]@{ ok = $false; error = "Notification index $idx out of range (total=$($ordered.Count))." }
            }
            $targetId = [uint32]$ordered[$idx - 1]["id"]
        }
        $listener.RemoveNotification($targetId)
        return [ordered]@{ ok = $true; method = "winrt_headless_worker"; dismissed_id = $targetId }
    }
    if ($act -eq "dismiss_all") {
        if (-not $appFilter -and -not $textFilter) {
            $listener.ClearNotifications()
            return [ordered]@{ ok = $true; method = "winrt_headless_worker"; cleared_count = $ordered.Count }
        }
        $removed = 0
        foreach ($it in $ordered) {
            try { $listener.RemoveNotification([uint32]$it["id"]); $removed++ } catch {}
        }
        return [ordered]@{ ok = $true; method = "winrt_headless_worker"; cleared_count = $removed }
    }
    return [ordered]@{ ok = $false; error = "Unknown notifications action: $act" }
}

function Handle-Volume($p) {
    if (-not $script:AudioReady) {
        return [ordered]@{ ok = $false; error = "Core Audio COM interop failed to initialize." }
    }
    $op = if ($p.op) { [string]$p.op } else { "get" }
    if ($op -eq "set") {
        $lvl = if ($null -ne $p.level) { [int]$p.level } else { -1 }
        $mflag = if ($null -eq $p.mute) { -1 } elseif ([bool]$p.mute) { 1 } else { 0 }
        $st = [WinGuiWorkerAudio.MasterVolume]::SetState($lvl, $mflag).Split('|')
    } else {
        $st = [WinGuiWorkerAudio.MasterVolume]::GetState().Split('|')
    }
    return [ordered]@{ ok = $true; volume = [int]$st[0]; muted = ($st[1] -eq "true") }
}

function Handle-Brightness($p) {
    $op = if ($p.op) { [string]$p.op } else { "get" }
    if ($op -eq "set") {
        $lvl = [byte]$p.level
        $m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop | Select-Object -First 1
        $null = Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness -Arguments @{ Brightness = $lvl; Timeout = [uint32]1 }
        return [ordered]@{ ok = $true; brightness = [int]$lvl }
    }
    $b = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop | Select-Object -First 1
    return [ordered]@{ ok = $true; brightness = [int]$b.CurrentBrightness; levels = @($b.Level) }
}

function Handle-Processes($p) {
    $limit = if ($p.limit) { [int]$p.limit } else { 50 }
    $name = if ($p.name) { [string]$p.name } else { "" }
    $procs = Get-Process -ErrorAction SilentlyContinue
    if ($name) {
        $procs = $procs | Where-Object { $_.ProcessName -like "*$name*" }
    }
    $list = @($procs | Sort-Object WorkingSet64 -Descending | Select-Object -First $limit | ForEach-Object {
        [ordered]@{
            pid       = $_.Id
            name      = $_.ProcessName
            memory_mb = [math]::Round($_.WorkingSet64 / 1MB, 1)
            title     = $_.MainWindowTitle
        }
    })
    return [ordered]@{ ok = $true; count = $list.Count; processes = $list }
}

function Handle-StartApps() {
    $apps = @(Get-StartApps | Select-Object Name, AppID | ForEach-Object {
        [ordered]@{ Name = $_.Name; AppID = $_.AppID }
    })
    return [ordered]@{ ok = $true; count = $apps.Count; apps = $apps }
}

# ---------------------------------------------------------------------------
# Native Windows Office COM Channel (Excel / Word / PowerPoint + WPS detect)
# ---------------------------------------------------------------------------
function Test-OfficeProgId([string]$ProgId) {
    try { return ($null -ne [Type]::GetTypeFromProgID($ProgId)) } catch { return $false }
}

function Release-ComSafe($Obj) {
    if ($null -ne $Obj) {
        try { [void][System.Runtime.InteropServices.Marshal]::FinalReleaseComObject($Obj) } catch {}
    }
}

function Convert-HexToOfficeColor([string]$Hex) {
    if (-not $Hex) { return $null }
    $clean = $Hex.Trim().TrimStart('#')
    if ($clean.Length -eq 3) {
        $clean = "$($clean[0])$($clean[0])$($clean[1])$($clean[1])$($clean[2])$($clean[2])"
    }
    if ($clean.Length -ne 6) {
        throw "Invalid hex color '$Hex'; expected '#RRGGBB'."
    }
    $r = [Convert]::ToInt32($clean.Substring(0, 2), 16)
    $g = [Convert]::ToInt32($clean.Substring(2, 2), 16)
    $b = [Convert]::ToInt32($clean.Substring(4, 2), 16)
    # Office COM uses Win32 COLORREF (0x00BBGGRR)
    return [int]($r + ($g * 256) + ($b * 65536))
}

function Format-OfficeComError($ErrRecord, [string]$AppLabel) {
    $ex = $ErrRecord.Exception
    $hr = 0
    try { $hr = [int]$ex.HResult } catch {}
    $msg = if ($ex -and $ex.Message) { [string]$ex.Message } else { [string]$ErrRecord }
    # 0x800AC472 (-2146777998) = Excel cell-editing mode; 0x80010001 (-2147418111) = RPC_E_CALL_REJECTED
    if ($hr -eq -2146777998 -or $hr -eq -2147418111 -or $msg -like "*0x800AC472*" -or $msg -like "*0x80010001*") {
        return [ordered]@{
            ok         = $false
            error_code = "OFFICE_BUSY_EDITING"
            error      = "$AppLabel is currently in cell/text editing mode or showing a modal dialog. Finish editing or press Esc, then retry."
        }
    }
    if ($msg -like "*OFFICE_UNSAVED_NEEDS_SAVE_AS*") {
        return [ordered]@{
            ok         = $false
            error_code = "OFFICE_UNSAVED_NEEDS_SAVE_AS"
            error      = $msg
        }
    }
    if ($msg -like "*Protected View*" -or $msg -like "*受保护*" -or $msg -like "*ProtectedView*") {
        return [ordered]@{
            ok             = $false
            protected_view = $true
            error_code     = "OFFICE_PROTECTED_VIEW"
            error          = "$AppLabel document is open in Protected View (read-only sandbox). Enable editing in $AppLabel first."
        }
    }
    return [ordered]@{
        ok         = $false
        error_code = "OFFICE_COM_ERROR"
        hresult    = ("0x{0:X8}" -f ($hr -band 0xFFFFFFFF))
        error      = $msg
    }
}

function Get-ActiveOfficeApp([string[]]$ProgIds) {
    foreach ($pidName in $ProgIds) {
        if (-not (Test-OfficeProgId $pidName)) { continue }
        try {
            $app = [System.Runtime.InteropServices.Marshal]::GetActiveObject($pidName)
            if ($null -ne $app) {
                return [ordered]@{
                    app     = $app
                    prog_id = $pidName
                    is_wps  = ($pidName -notlike "Excel.*" -and $pidName -notlike "Word.*" -and $pidName -notlike "PowerPoint.*")
                }
            }
        } catch {}
    }
    return $null
}

function Get-AvailableOfficeProgId([string[]]$ProgIds) {
    foreach ($pidName in $ProgIds) {
        if (Test-OfficeProgId $pidName) {
            return [ordered]@{
                prog_id = $pidName
                is_wps  = ($pidName -notlike "Excel.*" -and $pidName -notlike "Word.*" -and $pidName -notlike "PowerPoint.*")
            }
        }
    }
    return $null
}

function Convert-ExcelCellVal($v) {
    if ($null -eq $v -or $v -is [System.DBNull]) { return $null }
    if ($v -is [bool] -or $v -is [int] -or $v -is [long] -or $v -is [double] -or $v -is [decimal] -or $v -is [float]) {
        return $v
    }
    if ($v -is [DateTime]) { return $v.ToString("yyyy-MM-dd HH:mm:ss") }
    return [string]$v
}

function Convert-ExcelRangeToMatrix($rawVal, [int]$maxRows, [int]$maxCols) {
    $rowsOut = New-Object System.Collections.Generic.List[object]
    $truncated = $false
    if ($null -eq $rawVal) {
        return [ordered]@{ data = @(); rows = 0; cols = 0; total_rows = 0; total_cols = 0; truncated = $false }
    }
    if ($rawVal -is [System.Array] -and $rawVal.Rank -eq 2) {
        $rLo = $rawVal.GetLowerBound(0)
        $rHi = $rawVal.GetUpperBound(0)
        $cLo = $rawVal.GetLowerBound(1)
        $cHi = $rawVal.GetUpperBound(1)
        $totR = $rHi - $rLo + 1
        $totC = $cHi - $cLo + 1
        $useR = [Math]::Min($totR, $maxRows)
        $useC = [Math]::Min($totC, $maxCols)
        if ($totR -gt $maxRows -or $totC -gt $maxCols) { $truncated = $true }
        for ($r = 0; $r -lt $useR; $r++) {
            $rowList = New-Object System.Collections.Generic.List[object]
            for ($c = 0; $c -lt $useC; $c++) {
                $rowList.Add((Convert-ExcelCellVal $rawVal.GetValue($rLo + $r, $cLo + $c)))
            }
            $rowsOut.Add($rowList.ToArray())
        }
        return [ordered]@{ data = $rowsOut.ToArray(); rows = $useR; cols = $useC; total_rows = $totR; total_cols = $totC; truncated = $truncated }
    }
    $singleRow = New-Object System.Collections.Generic.List[object]
    $singleRow.Add((Convert-ExcelCellVal $rawVal))
    $rowsOut.Add($singleRow.ToArray())
    return [ordered]@{ data = $rowsOut.ToArray(); rows = 1; cols = 1; total_rows = 1; total_cols = 1; truncated = $false }
}

function Get-OfficeStatus($p) {
    $excelPids = @("Excel.Application", "Ket.Application", "ET.Application")
    $wordPids  = @("Word.Application", "KWps.Application", "WPS.Application")
    $pptPids   = @("PowerPoint.Application", "KWpp.Application", "WPP.Application")

    $exAvail = Get-AvailableOfficeProgId $excelPids
    $wdAvail = Get-AvailableOfficeProgId $wordPids
    $ppAvail = Get-AvailableOfficeProgId $pptPids

    $excelDocs = New-Object System.Collections.Generic.List[object]
    $wordDocs  = New-Object System.Collections.Generic.List[object]
    $pptDocs   = New-Object System.Collections.Generic.List[object]
    $pvItems   = New-Object System.Collections.Generic.List[object]

    $exRunning = $false
    $wdRunning = $false
    $ppRunning = $false

    $exAct = Get-ActiveOfficeApp $excelPids
    if ($null -ne $exAct) {
        $exRunning = $true
        $app = $exAct.app
        try {
            foreach ($wb in $app.Workbooks) {
                $sheets = New-Object System.Collections.Generic.List[string]
                try { foreach ($sh in $wb.Worksheets) { $sheets.Add([string]$sh.Name) } } catch {}
                $activeSh = ""
                try { $activeSh = [string]$wb.ActiveSheet.Name } catch {}
                $excelDocs.Add([ordered]@{
                    name         = [string]$wb.Name
                    full_path    = [string]$wb.FullName
                    saved        = [bool]$wb.Saved
                    read_only    = [bool]$wb.ReadOnly
                    active_sheet = $activeSh
                    sheets       = $sheets.ToArray()
                })
            }
            try {
                for ($i = 1; $i -le $app.ProtectedViewWindows.Count; $i++) {
                    $pvw = $app.ProtectedViewWindows.Item($i)
                    $pvItems.Add([ordered]@{ app = "excel"; caption = [string]$pvw.Caption; source = [string]$pvw.SourceName })
                }
            } catch {}
        } catch {} finally { Release-ComSafe $app }
    }

    $wdAct = Get-ActiveOfficeApp $wordPids
    if ($null -ne $wdAct) {
        $wdRunning = $true
        $app = $wdAct.app
        try {
            foreach ($doc in $app.Documents) {
                $pCnt = 0; $tCnt = 0
                try { $pCnt = [int]$doc.Paragraphs.Count } catch {}
                try { $tCnt = [int]$doc.Tables.Count } catch {}
                $wordDocs.Add([ordered]@{
                    name            = [string]$doc.Name
                    full_path       = [string]$doc.FullName
                    saved           = [bool]$doc.Saved
                    read_only       = [bool]$doc.ReadOnly
                    paragraph_count = $pCnt
                    table_count     = $tCnt
                })
            }
            try {
                for ($i = 1; $i -le $app.ProtectedViewWindows.Count; $i++) {
                    $pvw = $app.ProtectedViewWindows.Item($i)
                    $pvItems.Add([ordered]@{ app = "word"; caption = [string]$pvw.Caption; source = [string]$pvw.SourceName })
                }
            } catch {}
        } catch {} finally { Release-ComSafe $app }
    }

    $ppAct = Get-ActiveOfficeApp $pptPids
    if ($null -ne $ppAct) {
        $ppRunning = $true
        $app = $ppAct.app
        try {
            foreach ($pres in $app.Presentations) {
                $sCnt = 0
                try { $sCnt = [int]$pres.Slides.Count } catch {}
                $pptDocs.Add([ordered]@{
                    name        = [string]$pres.Name
                    full_path   = [string]$pres.FullName
                    saved       = ([int]$pres.Saved -ne 0)
                    read_only   = ([int]$pres.ReadOnly -ne 0)
                    slide_count = $sCnt
                })
            }
            try {
                for ($i = 1; $i -le $app.ProtectedViewWindows.Count; $i++) {
                    $pvw = $app.ProtectedViewWindows.Item($i)
                    $pvItems.Add([ordered]@{ app = "powerpoint"; caption = [string]$pvw.Caption; source = [string]$pvw.SourceName })
                }
            } catch {}
        } catch {} finally { Release-ComSafe $app }
    }

    $installedAny = ($null -ne $exAvail) -or ($null -ne $wdAvail) -or ($null -ne $ppAvail)
    $wpsDetected = (($null -ne $exAvail -and $exAvail.is_wps) -or ($null -ne $wdAvail -and $wdAvail.is_wps) -or ($null -ne $ppAvail -and $ppAvail.is_wps))
    $res = [ordered]@{
        ok             = $true
        available      = $installedAny
        running        = ($exRunning -or $wdRunning -or $ppRunning)
        wps_mode       = $wpsDetected
        installed      = [ordered]@{
            excel      = if ($null -ne $exAvail) { $exAvail.prog_id } else { $null }
            word       = if ($null -ne $wdAvail) { $wdAvail.prog_id } else { $null }
            powerpoint = if ($null -ne $ppAvail) { $ppAvail.prog_id } else { $null }
        }
        excel          = $excelDocs.ToArray()
        word           = $wordDocs.ToArray()
        powerpoint     = $pptDocs.ToArray()
        protected_view = $pvItems.ToArray()
    }
    if ($wpsDetected) {
        $res["wps_note"] = "WPS Office COM ProgID detected. WPS Personal/Free editions may restrict VBA/COM automation; if COM calls fail, fall back to UIA/OCR or install Microsoft Office."
    }
    return $res
}

function Acquire-ExcelWorkbook($p, [bool]$ReadOnlyOpen) {
    $progIds = @("Excel.Application", "Ket.Application", "ET.Application")
    $avail = Get-AvailableOfficeProgId $progIds
    if ($null -eq $avail) {
        return [ordered]@{ ok = $false; office_available = $false; error_code = "OFFICE_NOT_INSTALLED"; error = "Microsoft Excel (or WPS Spreadsheets COM) is not installed on this machine." }
    }
    $filePath = if ($p.file_path) { [string]$p.file_path } else { "" }
    $wbFilter = if ($p.workbook) { [string]$p.workbook } else { "" }
    $visible  = if ($null -ne $p.visible) { [bool]$p.visible } else { $false }

    $act = Get-ActiveOfficeApp $progIds
    $launchedApp = $false
    $openedDoc = $false
    $app = $null
    if ($null -ne $act) {
        $app = $act.app
    } elseif ($filePath) {
        $app = New-Object -ComObject $avail.prog_id
        $app.Visible = $visible
        try { $app.DisplayAlerts = $false } catch {}
        $launchedApp = $true
    } else {
        return [ordered]@{ ok = $false; running = $false; error_code = "OFFICE_NOT_RUNNING"; error = "Excel is not currently running. Open a workbook or pass file_path='...' to open a file." }
    }

    $wb = $null
    $resolvedPath = ""
    if ($filePath) {
        if (Test-Path -LiteralPath $filePath) {
            $resolvedPath = (Resolve-Path -LiteralPath $filePath).Path
        } else {
            if ($launchedApp) { try { $app.Quit() } catch {}; Release-ComSafe $app }
            return [ordered]@{ ok = $false; error_code = "FILE_NOT_FOUND"; error = "Excel file not found: $filePath" }
        }
        # Reuse already-open workbook if matching path or filename
        foreach ($cand in $app.Workbooks) {
            if (([string]$cand.FullName).Equals($resolvedPath, [StringComparison]::OrdinalIgnoreCase) -or
                ([string]$cand.Name).Equals([System.IO.Path]::GetFileName($resolvedPath), [StringComparison]::OrdinalIgnoreCase)) {
                $wb = $cand
                break
            }
        }
        if ($null -eq $wb) {
            $wb = $app.Workbooks.Open($resolvedPath, 0, $ReadOnlyOpen)
            $openedDoc = $true
        }
    } else {
        if ($app.Workbooks.Count -eq 0) {
            $pvCount = 0
            try { $pvCount = [int]$app.ProtectedViewWindows.Count } catch {}
            Release-ComSafe $app
            if ($pvCount -gt 0) {
                return [ordered]@{ ok = $false; protected_view = $true; error_code = "OFFICE_PROTECTED_VIEW"; error = "Excel has $pvCount workbook(s) in Protected View (read-only sandbox). Click 'Enable Editing' in Excel first." }
            }
            return [ordered]@{ ok = $false; error_code = "OFFICE_NO_DOCUMENT"; error = "Excel is running but has no open workbook. Open one or pass file_path='...'." }
        }
        if ($wbFilter) {
            foreach ($cand in $app.Workbooks) {
                if (([string]$cand.Name).IndexOf($wbFilter, [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
                    ([string]$cand.FullName).IndexOf($wbFilter, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
                    $wb = $cand
                    break
                }
            }
            if ($null -eq $wb) {
                Release-ComSafe $app
                return [ordered]@{ ok = $false; error_code = "OFFICE_DOC_NOT_FOUND"; error = "No open Excel workbook matched '$wbFilter'." }
            }
        } else {
            $wb = $app.ActiveWorkbook
            if ($null -eq $wb) { $wb = $app.Workbooks.Item(1) }
        }
    }
    return [ordered]@{ ok = $true; app = $app; wb = $wb; launched_app = $launchedApp; opened_doc = $openedDoc; is_wps = $avail.is_wps }
}

function Resolve-ExcelSheet($wb, $sheetSpec, [bool]$CreateIfMissing) {
    if ($null -eq $sheetSpec -or ([string]$sheetSpec).Trim() -eq "") {
        $sh = $wb.ActiveSheet
        if ($null -eq $sh) { $sh = $wb.Worksheets.Item(1) }
        return $sh
    }
    if ($sheetSpec -is [int] -or $sheetSpec -is [long] -or ([string]$sheetSpec -match '^\d+$')) {
        $idx = [int]$sheetSpec
        if ($idx -ge 1 -and $idx -le $wb.Worksheets.Count) {
            return $wb.Worksheets.Item($idx)
        }
    }
    $sName = [string]$sheetSpec
    foreach ($cand in $wb.Worksheets) {
        if (([string]$cand.Name).Equals($sName, [StringComparison]::OrdinalIgnoreCase)) {
            return $cand
        }
    }
    if ($CreateIfMissing) {
        $last = $wb.Worksheets.Item($wb.Worksheets.Count)
        $newSh = $wb.Worksheets.Add([System.Type]::Missing, $last)
        $newSh.Name = $sName
        return $newSh
    }
    throw "Worksheet '$sName' not found in workbook '$($wb.Name)'."
}

function Save-OfficeDoc($app, $doc, [string]$kind, [string]$saveAs) {
    if (-not $saveAs) {
        $docPath = ""
        try { $docPath = [string]$doc.Path } catch {}
        if (-not $docPath) {
            throw "OFFICE_UNSAVED_NEEDS_SAVE_AS: Document has never been saved to disk. Pass save_as='<absolute path>' to save without triggering a modal Save As dialog."
        }
        $doc.Save()
        return
    }
    $prevAlerts = $null
    if ($kind -eq "excel") {
        try { $prevAlerts = $app.DisplayAlerts; $app.DisplayAlerts = $false } catch {}
        try { $doc.SaveAs($saveAs) } finally { if ($null -ne $prevAlerts) { try { $app.DisplayAlerts = $prevAlerts } catch {} } }
    } elseif ($kind -eq "word") {
        try { $prevAlerts = $app.DisplayAlerts; $app.DisplayAlerts = 0 } catch {}
        try { $doc.SaveAs2($saveAs) } finally { if ($null -ne $prevAlerts) { try { $app.DisplayAlerts = $prevAlerts } catch {} } }
    } else {
        $doc.SaveAs($saveAs)
    }
}

function Cleanup-OfficeSession($ctx, [bool]$KeepOpen) {
    if ($null -eq $ctx) { return }
    $launched = [bool]$ctx.launched_app
    $opened = [bool]$ctx.opened_doc
    $app = $ctx.app
    $doc = $null
    if ($ctx.Contains("wb")) { $doc = $ctx.wb }
    elseif ($ctx.Contains("doc")) { $doc = $ctx.doc }
    elseif ($ctx.Contains("pres")) { $doc = $ctx.pres }
    if (-not $KeepOpen) {
        if ($opened -and $null -ne $doc) {
            try {
                if ($ctx.Contains("wb")) { $doc.Close($false) }
                elseif ($ctx.Contains("doc")) { $doc.Close(0) }
                elseif ($ctx.Contains("pres")) { $doc.Close() }
            } catch {}
        }
        if ($launched -and $null -ne $app) {
            try { $app.Quit() } catch {}
        }
    }
    Release-ComSafe $doc
    Release-ComSafe $app
}

function Ensure-ExcelComHelper {
    if (-not ("WindowsGuiExcelComHelper" -as [type])) {
        Add-Type -TypeDefinition @"
using System;
using System.Globalization;
using System.Reflection;
public static class WindowsGuiExcelComHelper {
    public static void SetProp(object target, string prop, object value) {
        target.GetType().InvokeMember(
            prop, BindingFlags.SetProperty, null, target,
            new object[] { value }, CultureInfo.GetCultureInfo(1033));
    }
}
"@
    }
}

function Resolve-ShouldSave($p, $ctx, [bool]$KeepOpen) {
    if ($p.save_as) { return $true }
    # Closed disk files opened silently via `file_path` (`opened_doc=True`) that will close at end of call
    # ALWAYS save automatically so edits are never silently discarded.
    # Already-open desktop windows (`opened_doc=False`) or `keep_open=True` stay unsaved until explicit `*_save` or `save_as`.
    return ([bool]$ctx.opened_doc -and -not $KeepOpen)
}

function Get-ExcelRangeAddress($rng) {
    try { return ([string]$rng.Address($false, $false)).Replace('$', '') } catch {}
    try { return ([string]$rng.Address()).Replace('$', '') } catch {}
    try { return ([string]$rng.Address).Replace('$', '') } catch {}
    return ""
}

function Handle-Excel($action, $p) {
    if ($action -eq "excel_list") {
        $st = Get-OfficeStatus $p
        return [ordered]@{
            ok             = $true
            available      = ($null -ne $st.installed.excel)
            prog_id        = $st.installed.excel
            workbooks      = $st.excel
            count          = $st.excel.Count
            protected_view = @($st.protected_view | Where-Object { $_.app -eq "excel" })
        }
    }
    $isRead = ($action -eq "excel_read")
    $keepOpen = [bool]$p.visible
    $ctx = $null
    try {
        $ctx = Acquire-ExcelWorkbook $p $isRead
        if (-not $ctx.ok) { return $ctx }
        $wb = $ctx.wb
        $app = $ctx.app

        if ($action -eq "excel_read") {
            $sh = Resolve-ExcelSheet $wb $p.sheet $false
            $addr = if ($p.range) { [string]$p.range } else { "" }
            $maxRows = if ($p.max_rows) { [int]$p.max_rows } else { 200 }
            $maxCols = if ($p.max_cols) { [int]$p.max_cols } else { 40 }
            $incForm = [bool]$p.include_formulas
            if ($addr) { $rng = $sh.Range($addr) } else { $rng = $sh.UsedRange }
            $valMat = Convert-ExcelRangeToMatrix ($rng.Value2) $maxRows $maxCols
            $out = [ordered]@{
                ok         = $true
                workbook   = [string]$wb.Name
                full_path  = [string]$wb.FullName
                saved      = [bool]$wb.Saved
                sheet      = [string]$sh.Name
                address    = (Get-ExcelRangeAddress $rng)
                rows       = $valMat.rows
                cols       = $valMat.cols
                total_rows = $valMat.total_rows
                total_cols = $valMat.total_cols
                truncated  = $valMat.truncated
                values     = $valMat.data
            }
            if ($incForm) {
                $fMat = Convert-ExcelRangeToMatrix ($rng.Formula) $maxRows $maxCols
                $out["formulas"] = $fMat.data
            }
            return $out
        }

        if ($action -eq "excel_write") {
            $sh = Resolve-ExcelSheet $wb $p.sheet ([bool]$p.create_sheet)
            $startAddr = if ($p.range) { [string]$p.range } else { "A1" }
            $rawVals = $p.values
            if ($null -eq $rawVals) { throw "excel_write requires `values` (2D list or scalar)." }
            # Normalize scalar or 1D list into 2D rows
            $rowsList = New-Object System.Collections.Generic.List[object]
            if ($rawVals -is [System.Collections.IEnumerable] -and -not ($rawVals -is [string])) {
                $arr = @($rawVals)
                if ($arr.Count -eq 0) { throw "excel_write `values` cannot be empty." }
                $firstIsRow = ($arr[0] -is [System.Collections.IEnumerable] -and -not ($arr[0] -is [string]))
                if ($firstIsRow) {
                    foreach ($row in $arr) { $rowsList.Add(@($row)) }
                } else {
                    $rowsList.Add($arr)
                }
            } else {
                $rowsList.Add(@($rawVals))
            }
            $rCnt = $rowsList.Count
            $cCnt = 0
            foreach ($r in $rowsList) { if ($r.Count -gt $cCnt) { $cCnt = $r.Count } }
            if ($rCnt -le 0 -or $cCnt -le 0) { throw "excel_write requires non-empty rows and columns." }

            $topLeft = $sh.Range($startAddr).Cells.Item(1, 1)
            # If caller passed a 1D list (rCnt=1, cCnt>1) AND explicitly specified a single-column multi-row range (e.g. 'D2:D4'),
            # orient the 1D list vertically so it fills D2:D4 instead of spilling horizontally across D2:F2!
            if ($rCnt -eq 1 -and $cCnt -gt 1 -and $startAddr.Contains(":")) {
                try {
                    $specRng = $sh.Range($startAddr)
                    if ([int]$specRng.Columns.Count -eq 1 -and [int]$specRng.Rows.Count -ge 2) {
                        $vertList = New-Object System.Collections.Generic.List[object]
                        foreach ($item in $rowsList[0]) { $vertList.Add(@($item)) }
                        $rowsList = $vertList
                        $rCnt = $rowsList.Count
                        $cCnt = 1
                    }
                } catch {}
            }
            $target = $topLeft.Resize($rCnt, $cCnt)
            Ensure-ExcelComHelper
            if ($rCnt -eq 1 -and $cCnt -eq 1) {
                $v0 = $rowsList[0][0]
                if ($v0 -is [string] -and $v0.StartsWith("=")) {
                    [WindowsGuiExcelComHelper]::SetProp($target, "Formula", $v0)
                } else {
                    [WindowsGuiExcelComHelper]::SetProp($target, "Value2", $v0)
                }
            } else {
                $mat = New-Object 'object[,]' $rCnt, $cCnt
                $hasFormula = $false
                for ($r = 0; $r -lt $rCnt; $r++) {
                    $rowArr = $rowsList[$r]
                    for ($c = 0; $c -lt $cCnt; $c++) {
                        $cellVal = if ($c -lt $rowArr.Count) { $rowArr[$c] } else { $null }
                        if ($cellVal -is [string] -and $cellVal.StartsWith("=")) { $hasFormula = $true }
                        $mat[$r, $c] = $cellVal
                    }
                }
                if ($hasFormula) {
                    [WindowsGuiExcelComHelper]::SetProp($target, "Formula", $mat)
                } else {
                    [WindowsGuiExcelComHelper]::SetProp($target, "Value2", $mat)
                }
            }
            if ([bool]$p.autofit) {
                try { [void]$target.EntireColumn.AutoFit() } catch {}
            }
            $savedNow = $false
            if (Resolve-ShouldSave $p $ctx $keepOpen) {
                Save-OfficeDoc $app $wb "excel" ([string]$p.save_as)
                $savedNow = $true
            }
            return [ordered]@{
                ok             = $true
                workbook       = [string]$wb.Name
                sheet          = [string]$sh.Name
                written_range  = (Get-ExcelRangeAddress $target)
                rows_written   = $rCnt
                cols_written   = $cCnt
                saved          = if ($savedNow) { $true } else { [bool]$wb.Saved }
            }
        }

        if ($action -eq "excel_format") {
            $sh = Resolve-ExcelSheet $wb $p.sheet $false
            $addr = if ($p.range) { [string]$p.range } else { "" }
            if (-not $addr) { throw "excel_format requires `range` (e.g. 'A1:E1')." }
            $rng = $sh.Range($addr)
            $applied = New-Object System.Collections.Generic.List[string]
            if ($null -ne $p.bold) { $rng.Font.Bold = [bool]$p.bold; $applied.Add("bold") }
            if ($null -ne $p.italic) { $rng.Font.Italic = [bool]$p.italic; $applied.Add("italic") }
            if ($null -ne $p.font_size) { $rng.Font.Size = [double]$p.font_size; $applied.Add("font_size") }
            if ($p.font_color) { $rng.Font.Color = Convert-HexToOfficeColor ([string]$p.font_color); $applied.Add("font_color") }
            if ($p.bg_color) { $rng.Interior.Color = Convert-HexToOfficeColor ([string]$p.bg_color); $applied.Add("bg_color") }
            if ($p.number_format) { $rng.NumberFormat = [string]$p.number_format; $applied.Add("number_format") }
            if ([bool]$p.autofit) { [void]$rng.EntireColumn.AutoFit(); $applied.Add("autofit") }
            $savedNow = $false
            if (Resolve-ShouldSave $p $ctx $keepOpen) {
                Save-OfficeDoc $app $wb "excel" ([string]$p.save_as)
                $savedNow = $true
            }
            return [ordered]@{
                ok        = $true
                workbook  = [string]$wb.Name
                sheet     = [string]$sh.Name
                range     = (Get-ExcelRangeAddress $rng)
                applied   = $applied.ToArray()
                saved     = if ($savedNow) { $true } else { [bool]$wb.Saved }
            }
        }

        if ($action -eq "excel_save") {
            Save-OfficeDoc $app $wb "excel" ([string]$p.save_as)
            return [ordered]@{ ok = $true; workbook = [string]$wb.Name; full_path = [string]$wb.FullName; saved = [bool]$wb.Saved }
        }
        return [ordered]@{ ok = $false; error = "Unknown Excel action: $action" }
    } catch {
        return Format-OfficeComError $_ "Excel"
    } finally {
        Cleanup-OfficeSession $ctx $keepOpen
    }
}

function Acquire-WordDocument($p, [bool]$ReadOnlyOpen) {
    $progIds = @("Word.Application", "KWps.Application", "WPS.Application")
    $avail = Get-AvailableOfficeProgId $progIds
    if ($null -eq $avail) {
        return [ordered]@{ ok = $false; office_available = $false; error_code = "OFFICE_NOT_INSTALLED"; error = "Microsoft Word (or WPS Writer COM) is not installed on this machine." }
    }
    $filePath = if ($p.file_path) { [string]$p.file_path } else { "" }
    $docFilter = if ($p.document) { [string]$p.document } else { "" }
    $visible = if ($null -ne $p.visible) { [bool]$p.visible } else { $false }

    $act = Get-ActiveOfficeApp $progIds
    $launchedApp = $false
    $openedDoc = $false
    $app = $null
    if ($null -ne $act) {
        $app = $act.app
    } elseif ($filePath) {
        $app = New-Object -ComObject $avail.prog_id
        $app.Visible = $visible
        try { $app.DisplayAlerts = 0 } catch {}
        $launchedApp = $true
    } else {
        return [ordered]@{ ok = $false; running = $false; error_code = "OFFICE_NOT_RUNNING"; error = "Word is not currently running. Open a document or pass file_path='...' to open a file." }
    }

    $doc = $null
    if ($filePath) {
        if (-not (Test-Path -LiteralPath $filePath)) {
            if ($launchedApp) { try { $app.Quit() } catch {}; Release-ComSafe $app }
            return [ordered]@{ ok = $false; error_code = "FILE_NOT_FOUND"; error = "Word file not found: $filePath" }
        }
        $resolvedPath = (Resolve-Path -LiteralPath $filePath).Path
        foreach ($cand in $app.Documents) {
            if (([string]$cand.FullName).Equals($resolvedPath, [StringComparison]::OrdinalIgnoreCase) -or
                ([string]$cand.Name).Equals([System.IO.Path]::GetFileName($resolvedPath), [StringComparison]::OrdinalIgnoreCase)) {
                $doc = $cand
                break
            }
        }
        if ($null -eq $doc) {
            $doc = $app.Documents.Open($resolvedPath, $false, $ReadOnlyOpen)
            $openedDoc = $true
        }
    } else {
        if ($app.Documents.Count -eq 0) {
            $pvCount = 0
            try { $pvCount = [int]$app.ProtectedViewWindows.Count } catch {}
            Release-ComSafe $app
            if ($pvCount -gt 0) {
                return [ordered]@{ ok = $false; protected_view = $true; error_code = "OFFICE_PROTECTED_VIEW"; error = "Word has $pvCount document(s) in Protected View. Click 'Enable Editing' in Word first." }
            }
            return [ordered]@{ ok = $false; error_code = "OFFICE_NO_DOCUMENT"; error = "Word is running but has no open document. Open one or pass file_path='...'." }
        }
        if ($docFilter) {
            foreach ($cand in $app.Documents) {
                if (([string]$cand.Name).IndexOf($docFilter, [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
                    ([string]$cand.FullName).IndexOf($docFilter, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
                    $doc = $cand
                    break
                }
            }
            if ($null -eq $doc) {
                Release-ComSafe $app
                return [ordered]@{ ok = $false; error_code = "OFFICE_DOC_NOT_FOUND"; error = "No open Word document matched '$docFilter'." }
            }
        } else {
            $doc = $app.ActiveDocument
            if ($null -eq $doc) { $doc = $app.Documents.Item(1) }
        }
    }
    return [ordered]@{ ok = $true; app = $app; doc = $doc; launched_app = $launchedApp; opened_doc = $openedDoc; is_wps = $avail.is_wps }
}

function Clean-WordText([string]$Raw) {
    if ($null -eq $Raw) { return "" }
    return ($Raw.Replace("`r`a", "").Replace("`a", "").Replace("`r", "`n").TrimEnd("`n", " "))
}

function Handle-Word($action, $p) {
    if ($action -eq "word_list") {
        $st = Get-OfficeStatus $p
        return [ordered]@{
            ok             = $true
            available      = ($null -ne $st.installed.word)
            prog_id        = $st.installed.word
            documents      = $st.word
            count          = $st.word.Count
            protected_view = @($st.protected_view | Where-Object { $_.app -eq "word" })
        }
    }
    $isRead = ($action -eq "word_read")
    $keepOpen = [bool]$p.visible
    $ctx = $null
    try {
        $ctx = Acquire-WordDocument $p $isRead
        if (-not $ctx.ok) { return $ctx }
        $doc = $ctx.doc

        if ($action -eq "word_read") {
            $maxParas = if ($p.max_paragraphs) { [int]$p.max_paragraphs } else { 300 }
            $maxChars = if ($p.max_chars) { [int]$p.max_chars } else { 30000 }
            $incTables = if ($null -ne $p.include_tables) { [bool]$p.include_tables } else { $true }

            $parasOut = New-Object System.Collections.Generic.List[object]
            $charCount = 0
            $truncated = $false
            $totalParas = [int]$doc.Paragraphs.Count
            for ($i = 1; $i -le $totalParas; $i++) {
                if ($parasOut.Count -ge $maxParas -or $charCount -ge $maxChars) {
                    $truncated = $true
                    break
                }
                $para = $doc.Paragraphs.Item($i)
                if ($incTables) {
                    $inTbl = $false
                    try { $inTbl = [bool]$para.Range.Information(12) } catch {}  # wdWithInTable = 12
                    if ($inTbl) { continue }
                }
                $txt = Clean-WordText ([string]$para.Range.Text)
                if ($txt.Length -eq 0) { continue }
                $styleName = ""
                try { $styleName = [string]$para.Style.NameLocal } catch {}
                if (($charCount + $txt.Length) -gt $maxChars) {
                    $rem = [Math]::Max(0, $maxChars - $charCount)
                    $txt = $txt.Substring(0, $rem)
                    $truncated = $true
                }
                $charCount += $txt.Length
                $parasOut.Add([ordered]@{ index = $i; style = $styleName; text = $txt })
            }

            $tablesOut = New-Object System.Collections.Generic.List[object]
            $totalTables = [int]$doc.Tables.Count
            if ($incTables -and $totalTables -gt 0) {
                $tCap = [Math]::Min($totalTables, 20)
                for ($ti = 1; $ti -le $tCap; $ti++) {
                    $tbl = $doc.Tables.Item($ti)
                    $rCnt = [Math]::Min([int]$tbl.Rows.Count, 100)
                    $cCnt = [Math]::Min([int]$tbl.Columns.Count, 20)
                    $tRows = New-Object System.Collections.Generic.List[object]
                    for ($r = 1; $r -le $rCnt; $r++) {
                        $rowArr = New-Object System.Collections.Generic.List[string]
                        for ($c = 1; $c -le $cCnt; $c++) {
                            $cellTxt = ""
                            try { $cellTxt = Clean-WordText ([string]$tbl.Cell($r, $c).Range.Text) } catch {}
                            $rowArr.Add($cellTxt)
                        }
                        $tRows.Add($rowArr.ToArray())
                    }
                    $tablesOut.Add([ordered]@{ table_index = $ti; rows = [int]$tbl.Rows.Count; cols = [int]$tbl.Columns.Count; data = $tRows.ToArray() })
                }
            }
            return [ordered]@{
                ok               = $true
                document         = [string]$doc.Name
                full_path        = [string]$doc.FullName
                saved            = [bool]$doc.Saved
                total_paragraphs = $totalParas
                total_tables     = $totalTables
                truncated        = $truncated
                paragraphs       = $parasOut.ToArray()
                tables           = $tablesOut.ToArray()
            }
        }

        if ($action -eq "word_replace") {
            $findTxt = [string]$p.find_text
            $repTxt  = if ($null -ne $p.replace_text) { [string]$p.replace_text } else { "" }
            if (-not $findTxt) { throw "word_replace requires non-empty `find_text`." }
            $matchCase = [bool]$p.match_case
            $replaceAll = if ($null -ne $p.replace_all) { [bool]$p.replace_all } else { $true }

            $rng = $doc.Content
            $find = $rng.Find
            $find.ClearFormatting()
            $find.Replacement.ClearFormatting()
            $find.Text = $findTxt
            $find.Replacement.Text = $repTxt
            $find.Forward = $true
            $find.Wrap = 0  # wdFindStop
            $find.MatchCase = $matchCase
            $find.MatchWholeWord = $false
            $find.MatchWildcards = $false

            $count = 0
            $cap = if ($replaceAll) { 500 } else { 1 }
            while ($count -lt $cap) {
                $hit = $find.Execute()
                if (-not $hit) { break }
                $rng.Text = $repTxt
                $rng.Collapse(0)  # wdCollapseEnd
                $rng.End = $doc.Content.End
                $count++
            }
            $savedNow = $false
            if (Resolve-ShouldSave $p $ctx $keepOpen) {
                Save-OfficeDoc $ctx.app $doc "word" ([string]$p.save_as)
                $savedNow = $true
            }
            return [ordered]@{
                ok             = $true
                document       = [string]$doc.Name
                replaced_count = $count
                saved          = if ($savedNow) { $true } else { [bool]$doc.Saved }
            }
        }

        if ($action -eq "word_insert") {
            $pos = if ($p.position) { ([string]$p.position).ToLowerInvariant() } else { "end" }
            $anchor = if ($p.anchor_text) { [string]$p.anchor_text } else { "" }
            $rng = $doc.Content
            if ($pos -eq "start") {
                $rng.Collapse(1)  # wdCollapseStart
            } elseif (($pos -eq "after_text" -or $pos -eq "before_text") -and $anchor) {
                $f = $rng.Find
                $f.ClearFormatting()
                $f.Text = $anchor
                $f.Forward = $true
                $f.Wrap = 0
                if (-not $f.Execute()) {
                    return [ordered]@{ ok = $false; error_code = "ANCHOR_NOT_FOUND"; error = "Anchor text '$anchor' not found in Word document." }
                }
                if ($pos -eq "after_text") { $rng.Collapse(0) } else { $rng.Collapse(1) }
            } else {
                $rng.Collapse(0)  # wdCollapseEnd
            }

            $insertedKind = "paragraph"
            if ($null -ne $p.table_data) {
                $rows = @($p.table_data)
                if ($rows.Count -eq 0) { throw "word_insert `table_data` cannot be empty." }
                $rCnt = $rows.Count
                $cCnt = 0
                foreach ($row in $rows) { $a = @($row); if ($a.Count -gt $cCnt) { $cCnt = $a.Count } }
                if ($pos -ne "start") { $rng.InsertParagraphAfter(); $rng.Collapse(0) }
                $tbl = $doc.Tables.Add($rng, $rCnt, $cCnt)
                try { $tbl.Borders.Enable = 1 } catch {}
                for ($r = 0; $r -lt $rCnt; $r++) {
                    $rowArr = @($rows[$r])
                    for ($c = 0; $c -lt $cCnt; $c++) {
                        $val = if ($c -lt $rowArr.Count -and $null -ne $rowArr[$c]) { [string]$rowArr[$c] } else { "" }
                        $tbl.Cell($r + 1, $c + 1).Range.Text = $val
                    }
                }
                if ($null -eq $p.bold_header -or [bool]$p.bold_header) {
                    try { $tbl.Rows.Item(1).Range.Font.Bold = 1 } catch {}
                }
                $insertedKind = "table"
            } else {
                $txt = if ($null -ne $p.text) { [string]$p.text } else { "" }
                if (-not $txt) { throw "word_insert requires `text` or `table_data`." }
                if ($pos -eq "start") {
                    $rng.InsertBefore($txt + "`r")
                    $paraRng = $doc.Paragraphs.Item(1).Range
                } else {
                    if ($doc.Content.Text.Trim().Length -gt 0) {
                        $rng.InsertParagraphAfter()
                        $rng.Collapse(0)
                    }
                    $rng.Text = $txt
                    $paraRng = $rng
                }
                if ($p.style) {
                    $stSpec = [string]$p.style
                    $styled = $false
                    try { $paraRng.Style = $stSpec; $styled = $true } catch {}
                    if (-not $styled) {
                        $builtinMap = @{ "heading 1" = -2; "heading 2" = -3; "heading 3" = -4; "title" = -63; "normal" = -1 }
                        $lowSt = $stSpec.Trim().ToLowerInvariant()
                        if ($builtinMap.ContainsKey($lowSt)) {
                            try { $paraRng.Style = [int]$builtinMap[$lowSt] } catch {}
                        }
                    }
                }
            }

            $savedNow = $false
            if (Resolve-ShouldSave $p $ctx $keepOpen) {
                Save-OfficeDoc $ctx.app $doc "word" ([string]$p.save_as)
                $savedNow = $true
            }
            return [ordered]@{
                ok              = $true
                document        = [string]$doc.Name
                inserted        = $insertedKind
                position        = $pos
                paragraph_count = [int]$doc.Paragraphs.Count
                table_count     = [int]$doc.Tables.Count
                saved           = if ($savedNow) { $true } else { [bool]$doc.Saved }
            }
        }

        if ($action -eq "word_save") {
            Save-OfficeDoc $ctx.app $doc "word" ([string]$p.save_as)
            return [ordered]@{ ok = $true; document = [string]$doc.Name; full_path = [string]$doc.FullName; saved = [bool]$doc.Saved }
        }
        return [ordered]@{ ok = $false; error = "Unknown Word action: $action" }
    } catch {
        return Format-OfficeComError $_ "Word"
    } finally {
        Cleanup-OfficeSession $ctx $keepOpen
    }
}

function Acquire-PptPresentation($p, [bool]$ReadOnlyOpen) {
    $progIds = @("PowerPoint.Application", "KWpp.Application", "WPP.Application")
    $avail = Get-AvailableOfficeProgId $progIds
    if ($null -eq $avail) {
        return [ordered]@{ ok = $false; office_available = $false; error_code = "OFFICE_NOT_INSTALLED"; error = "Microsoft PowerPoint (or WPS Presentation COM) is not installed on this machine." }
    }
    $filePath = if ($p.file_path) { [string]$p.file_path } else { "" }
    $presFilter = if ($p.presentation) { [string]$p.presentation } else { "" }
    $visible = if ($null -ne $p.visible) { [bool]$p.visible } else { $false }

    $act = Get-ActiveOfficeApp $progIds
    $launchedApp = $false
    $openedDoc = $false
    $app = $null
    if ($null -ne $act) {
        $app = $act.app
    } elseif ($filePath) {
        $app = New-Object -ComObject $avail.prog_id
        $launchedApp = $true
    } else {
        return [ordered]@{ ok = $false; running = $false; error_code = "OFFICE_NOT_RUNNING"; error = "PowerPoint is not currently running. Open a presentation or pass file_path='...' to open a file." }
    }

    $pres = $null
    if ($filePath) {
        if (-not (Test-Path -LiteralPath $filePath)) {
            if ($launchedApp) { try { $app.Quit() } catch {}; Release-ComSafe $app }
            return [ordered]@{ ok = $false; error_code = "FILE_NOT_FOUND"; error = "PowerPoint file not found: $filePath" }
        }
        $resolvedPath = (Resolve-Path -LiteralPath $filePath).Path
        foreach ($cand in $app.Presentations) {
            if (([string]$cand.FullName).Equals($resolvedPath, [StringComparison]::OrdinalIgnoreCase) -or
                ([string]$cand.Name).Equals([System.IO.Path]::GetFileName($resolvedPath), [StringComparison]::OrdinalIgnoreCase)) {
                $pres = $cand
                break
            }
        }
        if ($null -eq $pres) {
            $roFlag = if ($ReadOnlyOpen) { -1 } else { 0 }  # msoTrue=-1, msoFalse=0
            $withWin = if ($visible) { -1 } else { 0 }
            $pres = $app.Presentations.Open($resolvedPath, $roFlag, 0, $withWin)
            $openedDoc = $true
        }
    } else {
        if ($app.Presentations.Count -eq 0) {
            $pvCount = 0
            try { $pvCount = [int]$app.ProtectedViewWindows.Count } catch {}
            Release-ComSafe $app
            if ($pvCount -gt 0) {
                return [ordered]@{ ok = $false; protected_view = $true; error_code = "OFFICE_PROTECTED_VIEW"; error = "PowerPoint has $pvCount presentation(s) in Protected View. Click 'Enable Editing' first." }
            }
            return [ordered]@{ ok = $false; error_code = "OFFICE_NO_DOCUMENT"; error = "PowerPoint is running but has no open presentation. Open one or pass file_path='...'." }
        }
        if ($presFilter) {
            foreach ($cand in $app.Presentations) {
                if (([string]$cand.Name).IndexOf($presFilter, [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
                    ([string]$cand.FullName).IndexOf($presFilter, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
                    $pres = $cand
                    break
                }
            }
            if ($null -eq $pres) {
                Release-ComSafe $app
                return [ordered]@{ ok = $false; error_code = "OFFICE_DOC_NOT_FOUND"; error = "No open PowerPoint presentation matched '$presFilter'." }
            }
        } else {
            try { $pres = $app.ActivePresentation } catch {}
            if ($null -eq $pres) { $pres = $app.Presentations.Item(1) }
        }
    }
    return [ordered]@{ ok = $true; app = $app; pres = $pres; launched_app = $launchedApp; opened_doc = $openedDoc; is_wps = $avail.is_wps }
}

function Get-PptNotesShape($slide) {
    try {
        $notesShapes = $slide.NotesPage.Shapes
        foreach ($sh in $notesShapes) {
            try {
                if ($sh.Type -eq 14 -and $sh.PlaceholderFormat.Type -eq 2) { return $sh }  # msoPlaceholder=14, ppPlaceholderBody=2
            } catch {}
        }
        if ($notesShapes.Count -ge 2) {
            $cand = $notesShapes.Item(2)
            if ($cand.HasTextFrame -ne 0) { return $cand }
        }
    } catch {}
    return $null
}

function Read-PptSlideInfo($slide, [int]$idx) {
    $title = ""
    try {
        if ($slide.Shapes.HasTitle -ne 0 -and $slide.Shapes.Title.HasTextFrame -ne 0) {
            $title = Clean-WordText ([string]$slide.Shapes.Title.TextFrame.TextRange.Text)
        }
    } catch {}
    $texts = New-Object System.Collections.Generic.List[object]
    $sCnt = [int]$slide.Shapes.Count
    for ($si = 1; $si -le $sCnt; $si++) {
        $sh = $slide.Shapes.Item($si)
        $txt = ""
        try {
            if ($sh.HasTextFrame -ne 0 -and $sh.TextFrame.HasText -ne 0) {
                $txt = Clean-WordText ([string]$sh.TextFrame.TextRange.Text)
            }
        } catch {}
        if ($txt.Length -gt 0) {
            $texts.Add([ordered]@{ shape_index = $si; shape_name = [string]$sh.Name; text = $txt })
        }
    }
    $notes = ""
    $nsh = Get-PptNotesShape $slide
    if ($null -ne $nsh) {
        try {
            if ($nsh.HasTextFrame -ne 0 -and $nsh.TextFrame.HasText -ne 0) {
                $notes = Clean-WordText ([string]$nsh.TextFrame.TextRange.Text)
            }
        } catch {}
    }
    return [ordered]@{
        index       = $idx
        title       = $title
        shape_count = $sCnt
        texts       = $texts.ToArray()
        notes       = $notes
    }
}

function Handle-Ppt($action, $p) {
    if ($action -eq "ppt_list") {
        $st = Get-OfficeStatus $p
        return [ordered]@{
            ok             = $true
            available      = ($null -ne $st.installed.powerpoint)
            prog_id        = $st.installed.powerpoint
            presentations  = $st.powerpoint
            count          = $st.powerpoint.Count
            protected_view = @($st.protected_view | Where-Object { $_.app -eq "powerpoint" })
        }
    }
    $isRead = ($action -eq "ppt_read")
    $keepOpen = [bool]$p.visible
    $ctx = $null
    try {
        $ctx = Acquire-PptPresentation $p $isRead
        if (-not $ctx.ok) { return $ctx }
        $pres = $ctx.pres

        if ($action -eq "ppt_read") {
            $totalSlides = [int]$pres.Slides.Count
            $slidesOut = New-Object System.Collections.Generic.List[object]
            if ($null -ne $p.slide_index) {
                $idx = [int]$p.slide_index
                if ($idx -lt 1 -or $idx -gt $totalSlides) {
                    return [ordered]@{ ok = $false; error_code = "SLIDE_OUT_OF_RANGE"; error = "slide_index $idx out of range (1..$totalSlides)." }
                }
                $slidesOut.Add((Read-PptSlideInfo ($pres.Slides.Item($idx)) $idx))
            } else {
                $cap = [Math]::Min($totalSlides, 60)
                for ($i = 1; $i -le $cap; $i++) {
                    $slidesOut.Add((Read-PptSlideInfo ($pres.Slides.Item($i)) $i))
                }
            }
            return [ordered]@{
                ok           = $true
                presentation = [string]$pres.Name
                full_path    = [string]$pres.FullName
                saved        = ([int]$pres.Saved -ne 0)
                slide_count  = $totalSlides
                slides       = $slidesOut.ToArray()
            }
        }

        if ($action -eq "ppt_write") {
            $totalSlides = [int]$pres.Slides.Count
            $idx = if ($null -ne $p.slide_index) { [int]$p.slide_index } else { 1 }
            if ($idx -lt 1 -or $idx -gt $totalSlides) {
                return [ordered]@{ ok = $false; error_code = "SLIDE_OUT_OF_RANGE"; error = "slide_index $idx out of range (1..$totalSlides)." }
            }
            $slide = $pres.Slides.Item($idx)
            $target = if ($p.target) { ([string]$p.target).ToLowerInvariant() } else { "" }
            $updated = ""

            if ($p.find_text) {
                $ft = [string]$p.find_text
                $rt = if ($null -ne $p.replace_text) { [string]$p.replace_text } else { "" }
                $repCnt = 0
                foreach ($sh in $slide.Shapes) {
                    try {
                        if ($sh.HasTextFrame -ne 0 -and $sh.TextFrame.HasText -ne 0) {
                            $cur = [string]$sh.TextFrame.TextRange.Text
                            if ($cur.Contains($ft)) {
                                $sh.TextFrame.TextRange.Text = $cur.Replace($ft, $rt)
                                $repCnt++
                            }
                        }
                    } catch {}
                }
                $updated = "replaced_in_${repCnt}_shapes"
            } elseif ($target -eq "notes") {
                $nsh = Get-PptNotesShape $slide
                if ($null -eq $nsh) { throw "Could not locate speaker notes placeholder on slide $idx." }
                $nsh.TextFrame.TextRange.Text = [string]$p.text
                $updated = "notes"
            } elseif ($target -eq "title") {
                if ($slide.Shapes.HasTitle -eq 0) { throw "Slide $idx has no title shape." }
                $slide.Shapes.Title.TextFrame.TextRange.Text = [string]$p.text
                $updated = "title"
            } elseif ($null -ne $p.shape_index) {
                $si = [int]$p.shape_index
                if ($si -lt 1 -or $si -gt $slide.Shapes.Count) { throw "shape_index $si out of range on slide $idx." }
                $slide.Shapes.Item($si).TextFrame.TextRange.Text = [string]$p.text
                $updated = "shape_$si"
            } elseif ($p.shape_name) {
                $sn = [string]$p.shape_name
                $found = $null
                foreach ($sh in $slide.Shapes) {
                    if (([string]$sh.Name).Equals($sn, [StringComparison]::OrdinalIgnoreCase)) { $found = $sh; break }
                }
                if ($null -eq $found) { throw "Shape '$sn' not found on slide $idx." }
                $found.TextFrame.TextRange.Text = [string]$p.text
                $updated = $sn
            } else {
                # Default: body placeholder (first non-title text shape)
                $bodySh = $null
                $titleName = ""
                try { if ($slide.Shapes.HasTitle -ne 0) { $titleName = [string]$slide.Shapes.Title.Name } } catch {}
                foreach ($sh in $slide.Shapes) {
                    try {
                        if ($sh.HasTextFrame -ne 0 -and ([string]$sh.Name -ne $titleName)) { $bodySh = $sh; break }
                    } catch {}
                }
                if ($null -eq $bodySh) { throw "No body text shape found on slide $idx; specify shape_index, shape_name, or target='title'|'notes'." }
                $bodySh.TextFrame.TextRange.Text = [string]$p.text
                $updated = [string]$bodySh.Name
            }

            $savedNow = $false
            if (Resolve-ShouldSave $p $ctx $keepOpen) {
                Save-OfficeDoc $ctx.app $pres "ppt" ([string]$p.save_as)
                $savedNow = $true
            }
            return [ordered]@{
                ok           = $true
                presentation = [string]$pres.Name
                slide_index  = $idx
                updated      = $updated
                saved        = if ($savedNow) { $true } else { ([int]$pres.Saved -ne 0) }
            }
        }

        if ($action -eq "ppt_add_slide") {
            $layout = if ($null -ne $p.layout) { [int]$p.layout } else { 2 }  # ppLayoutText = 2 (Title + Content)
            $posIdx = if ($null -ne $p.position) { [Math]::Max(1, [Math]::Min([int]$pres.Slides.Count + 1, [int]$p.position)) } else { [int]$pres.Slides.Count + 1 }
            $newSlide = $pres.Slides.Add($posIdx, $layout)
            if ($p.title) {
                try {
                    if ($newSlide.Shapes.HasTitle -ne 0) {
                        $newSlide.Shapes.Title.TextFrame.TextRange.Text = [string]$p.title
                    }
                } catch {}
            }
            if ($p.body) {
                $titleName = ""
                try { if ($newSlide.Shapes.HasTitle -ne 0) { $titleName = [string]$newSlide.Shapes.Title.Name } } catch {}
                $bodySh = $null
                foreach ($sh in $newSlide.Shapes) {
                    try {
                        if ($sh.HasTextFrame -ne 0 -and ([string]$sh.Name -ne $titleName)) { $bodySh = $sh; break }
                    } catch {}
                }
                if ($null -ne $bodySh) { $bodySh.TextFrame.TextRange.Text = [string]$p.body }
            }
            if ($p.notes) {
                $nsh = Get-PptNotesShape $newSlide
                if ($null -ne $nsh) { try { $nsh.TextFrame.TextRange.Text = [string]$p.notes } catch {} }
            }
            $savedNow = $false
            if (Resolve-ShouldSave $p $ctx $keepOpen) {
                Save-OfficeDoc $ctx.app $pres "ppt" ([string]$p.save_as)
                $savedNow = $true
            }
            return [ordered]@{
                ok           = $true
                presentation = [string]$pres.Name
                slide_index  = $posIdx
                slide_count  = [int]$pres.Slides.Count
                saved        = if ($savedNow) { $true } else { ([int]$pres.Saved -ne 0) }
            }
        }

        if ($action -eq "ppt_save") {
            Save-OfficeDoc $ctx.app $pres "ppt" ([string]$p.save_as)
            return [ordered]@{ ok = $true; presentation = [string]$pres.Name; full_path = [string]$pres.FullName; saved = ([int]$pres.Saved -ne 0) }
        }
        return [ordered]@{ ok = $false; error = "Unknown PowerPoint action: $action" }
    } catch {
        return Format-OfficeComError $_ "PowerPoint"
    } finally {
        Cleanup-OfficeSession $ctx $keepOpen
    }
}

function Handle-Office($p) {
    $act = if ($p.action) { ([string]$p.action).Trim().ToLowerInvariant() } else { "status" }
    $out = $null
    if ($act -eq "status" -or $act -eq "list") { $out = Get-OfficeStatus $p }
    elseif ($act.StartsWith("excel_")) { $out = Handle-Excel $act $p }
    elseif ($act.StartsWith("word_"))  { $out = Handle-Word  $act $p }
    elseif ($act.StartsWith("ppt_"))   { $out = Handle-Ppt   $act $p }
    else { return [ordered]@{ ok = $false; error = "Unsupported office action: $act" } }
    # All COM locals from Handle-Excel/Word/Ppt/Get-OfficeStatus are now out of scope;
    # deterministic GC releases every intermediate RCW immediately so Office processes never zombie.
    [System.GC]::Collect()
    [System.GC]::WaitForPendingFinalizers()
    [System.GC]::Collect()
    return $out
}

# Initialize stdio OR authenticated loopback socket transport
$script:TcpClient = $null
$script:Reader = [Console]::In
$script:Writer = [Console]::Out
$helloPayload = [ordered]@{ ready = $true; pid = $PID; office_only = [bool]$OfficeOnly }

if ($ConnectPort -gt 0) {
    $authTok = ""
    if ($AuthFile -and (Test-Path -LiteralPath $AuthFile)) {
        $authTok = ([System.IO.File]::ReadAllText($AuthFile, [System.Text.Encoding]::ASCII)).Trim()
        try { Remove-Item -LiteralPath $AuthFile -Force -ErrorAction SilentlyContinue } catch {}
    }
    $script:TcpClient = New-Object System.Net.Sockets.TcpClient
    $script:TcpClient.Connect("127.0.0.1", $ConnectPort)
    $netStream = $script:TcpClient.GetStream()
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $script:Reader = New-Object System.IO.StreamReader($netStream, $utf8NoBom)
    $script:Writer = New-Object System.IO.StreamWriter($netStream, $utf8NoBom)
    $script:Writer.AutoFlush = $true
    $helloPayload["auth"] = $authTok
}

# Signal ready to parent
$script:Writer.WriteLine(($helloPayload | ConvertTo-Json -Compress))
$script:Writer.Flush()

# Main JSON-lines request loop
try {
    while ($true) {
        $line = $script:Reader.ReadLine()
        if ($null -eq $line) { break }
        $trimmed = $line.Trim()
        if (-not $trimmed) { continue }

        $reqId = $null
        try {
            $req = $trimmed | ConvertFrom-Json
            $reqId = $req.id
            $op = [string]$req.op
            $params = if ($req.PSObject.Properties["params"] -and $null -ne $req.params) { $req.params } else { @{} }

            $result = switch ($op) {
                "ping"          { [ordered]@{ ok = $true; pid = $PID; warm = $true; office_only = [bool]$OfficeOnly } }
                "ocr_langs"     { [ordered]@{ ok = $true; languages = @([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | ForEach-Object { $_.LanguageTag }) } }
                "ocr"           { Handle-Ocr $params }
                "uia_text"      { Handle-UiaText $params }
                "notifications" { Handle-Notifications $params }
                "volume"        { Handle-Volume $params }
                "brightness"    { Handle-Brightness $params }
                "processes"     { Handle-Processes $params }
                "start_apps"    { Handle-StartApps }
                "office"        { Handle-Office $params }
                default         { [ordered]@{ ok = $false; error = "Unknown worker op: $op" } }
            }
            $resp = [ordered]@{ id = $reqId; result = $result }
        } catch {
            $resp = [ordered]@{ id = $reqId; result = [ordered]@{ ok = $false; error = $_.Exception.Message } }
        }
        $script:Writer.WriteLine(($resp | ConvertTo-Json -Depth 8 -Compress))
        $script:Writer.Flush()
    }
} finally {
    if ($null -ne $script:TcpClient) {
        try { $script:TcpClient.Close() } catch {}
    }
}
