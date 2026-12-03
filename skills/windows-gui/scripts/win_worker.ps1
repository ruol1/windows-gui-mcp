# Persistent JSON-RPC-over-stdio PowerShell Worker for windows-gui MCP server.
# Pre-loads WinRT OCR, UIAutomationClient, UserNotificationListener, and Core Audio COM once
# to eliminate ~500-1200ms per-call PowerShell & C# cold-start overhead.

$ErrorActionPreference = "Stop"
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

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
$script:AudioReady = $false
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

# Cached WinRT OcrEngine instances per language tag
$script:OcrEngines = @{}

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

# Signal ready to parent
[Console]::Out.WriteLine((@{ ready = $true; pid = $PID } | ConvertTo-Json -Compress))
[Console]::Out.Flush()

# Main JSON-lines request loop
while ($true) {
    $line = [Console]::In.ReadLine()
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
            "ping"          { [ordered]@{ ok = $true; pid = $PID; warm = $true } }
            "ocr_langs"     { [ordered]@{ ok = $true; languages = @([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | ForEach-Object { $_.LanguageTag }) } }
            "ocr"           { Handle-Ocr $params }
            "uia_text"      { Handle-UiaText $params }
            "notifications" { Handle-Notifications $params }
            "volume"        { Handle-Volume $params }
            "brightness"    { Handle-Brightness $params }
            "processes"     { Handle-Processes $params }
            "start_apps"    { Handle-StartApps }
            default         { [ordered]@{ ok = $false; error = "Unknown worker op: $op" } }
        }
        $resp = [ordered]@{ id = $reqId; result = $result }
    } catch {
        $resp = [ordered]@{ id = $reqId; result = [ordered]@{ ok = $false; error = $_.Exception.Message } }
    }
    [Console]::Out.WriteLine(($resp | ConvertTo-Json -Depth 6 -Compress))
    [Console]::Out.Flush()
}
