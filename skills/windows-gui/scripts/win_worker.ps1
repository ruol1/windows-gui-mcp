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

    public static class DpiHelper {
        [DllImport("user32.dll", SetLastError = true)]
        private static extern bool SetProcessDpiAwarenessContext(IntPtr dpiContext);

        [DllImport("user32.dll")]
        private static extern IntPtr GetThreadDpiAwarenessContext();

        [DllImport("user32.dll")]
        private static extern bool AreDpiAwarenessContextsEqual(IntPtr a, IntPtr b);

        [DllImport("shcore.dll")]
        private static extern int SetProcessDpiAwareness(int awareness);

        [DllImport("user32.dll")]
        private static extern bool SetProcessDPIAware();

        public static string QueryCurrent() {
            try {
                IntPtr cur = GetThreadDpiAwarenessContext();
                if (cur != IntPtr.Zero) {
                    if (AreDpiAwarenessContextsEqual(cur, new IntPtr(-4))) return "per_monitor_v2";
                    if (AreDpiAwarenessContextsEqual(cur, new IntPtr(-3))) return "per_monitor_v1";
                    if (AreDpiAwarenessContextsEqual(cur, new IntPtr(-2))) return "system_dpi";
                    if (AreDpiAwarenessContextsEqual(cur, new IntPtr(-1))) return "unaware";
                }
            } catch {}
            return "unchanged";
        }

        public static string EnablePerMonitorV2() {
            try {
                if (SetProcessDpiAwarenessContext(new IntPtr(-4))) return "per_monitor_v2";
                string cur = QueryCurrent();
                if (cur != "unchanged" && cur != "unaware") return cur;
            } catch {}
            try {
                int hr = SetProcessDpiAwareness(2);
                if (hr == 0) return "per_monitor_v1";
                if (hr == unchecked((int)0x80070005)) {
                    string cur = QueryCurrent();
                    if (cur != "unchanged") return cur;
                }
            } catch {}
            try {
                if (SetProcessDPIAware()) return "system_dpi";
            } catch {}
            return QueryCurrent();
        }
    }
}
'@
    $script:AudioReady = $true
    try {
        $script:DpiMode = [WinGuiWorkerAudio.DpiHelper]::EnablePerMonitorV2()
    } catch {
        $script:DpiMode = "unchanged"
    }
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

function New-OfficeComApp([string]$ProgId) {
    return New-Object -ComObject $ProgId
}

$script:ExcelCvErrMap = @{
    (-2146826288) = "#NULL!"
    (-2146826281) = "#DIV/0!"
    (-2146826273) = "#VALUE!"
    (-2146826265) = "#REF!"
    (-2146826259) = "#NAME?"
    (-2146826252) = "#NUM!"
    (-2146826246) = "#N/A"
    (-2146826245) = "#GETTING_DATA"
    (-2146826243) = "#SPILL!"
    (-2146826242) = "#CONNECT!"
    (-2146826241) = "#BLOCKED!"
    (-2146826240) = "#UNKNOWN!"
    (-2146826239) = "#FIELD!"
    (-2146826238) = "#CALC!"
}

function Convert-ExcelCellVal($v) {
    if ($null -eq $v -or $v -is [System.DBNull]) { return $null }
    if ($v -is [int]) {
        if ($script:ExcelCvErrMap.ContainsKey($v)) { return $script:ExcelCvErrMap[$v] }
        # Excel COM marshals VT_ERROR (0x800Axxxx) as Int32 while regular numeric cells are always Double.
        if (($v -band (-65536)) -eq (-2146828288)) { return "#ERR($v)" }
        return $v
    }
    if ($v -is [bool] -or $v -is [long] -or $v -is [double] -or $v -is [float]) {
        return $v
    }
    if ($v -is [decimal]) { return [double]$v }
    if ($v -is [DateTime]) {
        if ($v.Hour -eq 0 -and $v.Minute -eq 0 -and $v.Second -eq 0 -and $v.Millisecond -eq 0) {
            return $v.ToString("yyyy-MM-dd")
        }
        return $v.ToString("yyyy-MM-dd HH:mm:ss")
    }
    return [string]$v
}

function Normalize-OfficeFullPath([string]$PathStr) {
    if (-not $PathStr) { return "" }
    $trimmed = $PathStr.Trim()
    if (-not $trimmed) { return "" }
    if ($trimmed -match '^[a-zA-Z][a-zA-Z0-9+\-.]*://') {
        return $trimmed.TrimEnd('/')
    }
    try {
        # Never expand unrooted bare names (e.g. unsaved 'Book1' / 'Document1') against CWD
        if (-not [System.IO.Path]::IsPathRooted($trimmed)) {
            return $trimmed.TrimEnd('\', '/')
        }
        return ([System.IO.Path]::GetFullPath($trimmed)).TrimEnd('\', '/')
    } catch {
        return $trimmed.TrimEnd('\', '/')
    }
}

function Quit-WordAppSafe($app) {
    if ($null -eq $app) { return }
    $noSave = 0
    try {
        $app.Quit([ref]$noSave)
    } catch {
        try { $app.Quit() } catch {}
    }
}

function Close-WordDocSafe($doc) {
    if ($null -eq $doc) { return }
    $noSave = 0
    try {
        $doc.Close([ref]$noSave)
    } catch {
        try { $doc.Close() } catch {}
    }
}

function Find-OfficeProtectedViewMatch($app, [string]$FilterText, [string]$ResolvedPath) {
    $normTarget = Normalize-OfficeFullPath $ResolvedPath
    $targetLeaf = if ($normTarget) { [System.IO.Path]::GetFileName($normTarget) } else { "" }
    try {
        $pvCount = [int]$app.ProtectedViewWindows.Count
        if ($pvCount -le 0) { return $null }
        for ($i = 1; $i -le $pvCount; $i++) {
            $pvw = $app.ProtectedViewWindows.Item($i)
            $cap = ""; try { $cap = [string]$pvw.Caption } catch {}
            $src = ""; try { $src = [string]$pvw.SourceName } catch {}
            $srcPath = ""; try { $srcPath = [string]$pvw.SourcePath } catch {}
            $fullSrc = if ($srcPath -and $src) {
                if ($src.Contains('\') -or $src.Contains('/')) { $src } else { Join-Path $srcPath $src }
            } else { $src }
            $normSrc = Normalize-OfficeFullPath $fullSrc

            if ($normTarget) {
                if ($normSrc -and $normSrc.Equals($normTarget, [StringComparison]::OrdinalIgnoreCase)) {
                    return [ordered]@{ caption = $cap; source = $src; full_source = $fullSrc }
                }
                if (-not $srcPath -and $src -and $targetLeaf -and $src.Equals($targetLeaf, [StringComparison]::OrdinalIgnoreCase)) {
                    return [ordered]@{ caption = $cap; source = $src; full_source = $fullSrc }
                }
            } elseif ($FilterText) {
                if (($cap -and $cap.IndexOf($FilterText, [StringComparison]::OrdinalIgnoreCase) -ge 0) -or
                    ($src -and $src.IndexOf($FilterText, [StringComparison]::OrdinalIgnoreCase) -ge 0) -or
                    ($fullSrc -and $fullSrc.IndexOf($FilterText, [StringComparison]::OrdinalIgnoreCase) -ge 0)) {
                    return [ordered]@{ caption = $cap; source = $src; full_source = $fullSrc }
                }
            } else {
                return [ordered]@{ caption = $cap; source = $src; full_source = $fullSrc }
            }
        }
    } catch {}
    return $null
}

function Convert-ExcelRangeToMatrix($rawVal, [int]$maxRows, [int]$maxCols, [bool]$PreserveSingleNull = $false) {
    $rowsOut = New-Object System.Collections.Generic.List[object]
    $truncated = $false
    if ($null -eq $rawVal) {
        if ($PreserveSingleNull) {
            $emptyRow = New-Object System.Collections.Generic.List[object]
            $emptyRow.Add($null)
            $rowsOut.Add($emptyRow.ToArray())
            return [ordered]@{ data = $rowsOut.ToArray(); rows = 1; cols = 1; total_rows = 1; total_cols = 1; truncated = $false }
        }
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

    $resolvedPath = ""
    if ($filePath) {
        if (-not (Test-Path -LiteralPath $filePath)) {
            return [ordered]@{ ok = $false; error_code = "FILE_NOT_FOUND"; error = "Excel file not found: $filePath" }
        }
        $resolvedPath = Normalize-OfficeFullPath (Resolve-Path -LiteralPath $filePath).ProviderPath
    }

    $act = Get-ActiveOfficeApp $progIds
    $launchedApp = $false
    $openedDoc = $false
    $app = $null
    if ($null -ne $act) {
        $app = $act.app
    } elseif ($filePath) {
        $app = New-OfficeComApp $avail.prog_id
        $launchedApp = $true
    } else {
        return [ordered]@{ ok = $false; running = $false; error_code = "OFFICE_NOT_RUNNING"; error = "Excel is not currently running. Open a workbook or pass file_path='...' to open a file." }
    }

    $wb = $null
    try {
        if ($launchedApp) {
            $app.Visible = $visible
            try { $app.DisplayAlerts = $false } catch {}
        }
        if ($filePath) {
            # Exact full-path match ONLY (never attach to a different directory's workbook sharing the same basename!)
            $sameNameConflict = $false
            $targetLeaf = [System.IO.Path]::GetFileName($resolvedPath)
            foreach ($cand in $app.Workbooks) {
                $candFull = Normalize-OfficeFullPath ([string]$cand.FullName)
                if ($candFull.Equals($resolvedPath, [StringComparison]::OrdinalIgnoreCase)) {
                    $wb = $cand
                    break
                }
                if (([string]$cand.Name).Equals($targetLeaf, [StringComparison]::OrdinalIgnoreCase)) {
                    $sameNameConflict = $true
                }
            }
            if ($null -eq $wb) {
                $pvMatch = Find-OfficeProtectedViewMatch $app "" $resolvedPath
                if ($null -ne $pvMatch) {
                    if ($launchedApp) { try { $app.Quit() } catch {} }
                    Release-ComSafe $app
                    return [ordered]@{ ok = $false; protected_view = $true; error_code = "OFFICE_PROTECTED_VIEW"; error = "Excel workbook '$($pvMatch.caption)' is currently open in Protected View (read-only sandbox). Click 'Enable Editing' in Excel first." }
                }
                # Excel COM forbids two same-filename workbooks inside one Excel.Application instance:
                # open the requested path in a clean isolated instance so we never collide with or mutate the other file.
                if ($sameNameConflict -and -not $launchedApp) {
                    Release-ComSafe $app
                    $app = $null
                    $app = New-OfficeComApp $avail.prog_id
                    $launchedApp = $true
                    $app.Visible = $visible
                    try { $app.DisplayAlerts = $false } catch {}
                }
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
                    $pvMatch = Find-OfficeProtectedViewMatch $app $wbFilter ""
                    Release-ComSafe $app
                    if ($null -ne $pvMatch) {
                        return [ordered]@{ ok = $false; protected_view = $true; error_code = "OFFICE_PROTECTED_VIEW"; error = "Excel workbook '$($pvMatch.caption)' matching '$wbFilter' is open in Protected View (read-only sandbox). Click 'Enable Editing' in Excel first." }
                    }
                    return [ordered]@{ ok = $false; error_code = "OFFICE_DOC_NOT_FOUND"; error = "No open Excel workbook matched '$wbFilter'." }
                }
            } else {
                try { $wb = $app.ActiveWorkbook } catch {}
                if ($null -eq $wb) { $wb = $app.Workbooks.Item(1) }
            }
        }
    } catch {
        if ($launchedApp -and $null -ne $app) { try { $app.Quit() } catch {} }
        Release-ComSafe $app
        throw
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
                elseif ($ctx.Contains("doc")) { Close-WordDocSafe $doc }
                elseif ($ctx.Contains("pres")) { $doc.Close() }
            } catch {}
        }
        if ($launched -and $null -ne $app) {
            if ($ctx.Contains("doc")) { Quit-WordAppSafe $app }
            else { try { $app.Quit() } catch {} }
        }
    }
    Release-ComSafe $doc
    Release-ComSafe $app
}

function Ensure-ExcelComHelper {
    if (-not ("WindowsGuiExcelComHelperV2" -as [type])) {
        Add-Type -TypeDefinition @"
using System;
using System.Globalization;
using System.Reflection;
public static class WindowsGuiExcelComHelperV2 {
    public static void SetProp(object target, string prop, object value) {
        target.GetType().InvokeMember(
            prop, BindingFlags.SetProperty, null, target,
            new object[] { value }, CultureInfo.GetCultureInfo(1033));
    }
    public static object GetProp(object target, string prop) {
        return target.GetType().InvokeMember(
            prop, BindingFlags.GetProperty, null, target,
            null, CultureInfo.GetCultureInfo(1033));
    }
    public static object GetPropArg(object target, string prop, object arg) {
        return target.GetType().InvokeMember(
            prop, BindingFlags.GetProperty, null, target,
            new object[] { arg }, CultureInfo.GetCultureInfo(1033));
    }
}
"@
    }
}

function Get-ExcelRangeProp($rng, [string]$PropName, $ArgVal = $null) {
    $val = $null
    if ($rng -is [System.MarshalByRefObject]) {
        Ensure-ExcelComHelper
        if ($null -ne $ArgVal) {
            $val = [WindowsGuiExcelComHelperV2]::GetPropArg($rng, $PropName, $ArgVal)
        } else {
            $val = [WindowsGuiExcelComHelperV2]::GetProp($rng, $PropName)
        }
    } else {
        if ($null -ne $ArgVal) {
            $val = $rng.$PropName($ArgVal)
        } else {
            $val = $rng.$PropName
        }
    }
    # Box inside a hashtable so PowerShell 5.1 NEVER flattens a 2D COM object[,] on pipeline return!
    return [ordered]@{ value = $val }
}

function Read-ExcelSliceMatrix($sliceRng, [int]$sliceR, [int]$sliceC, [string]$valueMode, [bool]$PreserveSingleNull = $false) {
    if ($valueMode -eq "formatted") {
        $rowsOut = New-Object System.Collections.Generic.List[object]
        $cells = $sliceRng.Cells
        for ($r = 1; $r -le $sliceR; $r++) {
            $rowList = New-Object System.Collections.Generic.List[object]
            for ($c = 1; $c -le $sliceC; $c++) {
                $cellTxt = ""
                try { $cellTxt = [string]$cells.Item($r, $c).Text } catch {}
                $rowList.Add($cellTxt)
            }
            $rowsOut.Add($rowList.ToArray())
        }
        return [ordered]@{ data = $rowsOut.ToArray(); rows = $sliceR; cols = $sliceC; total_rows = $sliceR; total_cols = $sliceC; truncated = $false }
    }
    $rawVal = $null
    if ($valueMode -eq "raw") {
        $rawVal = (Get-ExcelRangeProp $sliceRng "Value2").value
    } else {
        # Default 'typed': read Value(10) (xlRangeValueDefault) so dates return [DateTime] & currency returns [decimal],
        # falling back cleanly to Value2 if the COM server rejects parameterized Value(10).
        try {
            $rawVal = (Get-ExcelRangeProp $sliceRng "Value" 10).value
        } catch {
            $rawVal = (Get-ExcelRangeProp $sliceRng "Value2").value
        }
    }
    return Convert-ExcelRangeToMatrix $rawVal $sliceR $sliceC $PreserveSingleNull
}

function Read-ExcelSliceFormulas($sliceRng, [int]$sliceR, [int]$sliceC, [bool]$PreserveSingleNull = $false) {
    $rawF = $null
    try {
        $rawF = (Get-ExcelRangeProp $sliceRng "Formula2").value
    } catch {}
    if ($null -eq $rawF) {
        $rawF = (Get-ExcelRangeProp $sliceRng "Formula").value
    }
    return Convert-ExcelRangeToMatrix $rawF $sliceR $sliceC $PreserveSingleNull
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
            $startRow = if ($p.start_row) { [int]$p.start_row } else { 1 }
            $valueMode = if ($p.value_mode) { ([string]$p.value_mode).Trim().ToLowerInvariant() } else { "typed" }
            $visibleOnly = [bool]$p.visible_only
            $incForm = [bool]$p.include_formulas
            if ($addr) { $rng = $sh.Range($addr) } else { $rng = $sh.UsedRange }
            try {
                if ($null -ne $rng.Areas -and [int]$rng.Areas.Count -gt 1) {
                    $rng = $rng.Areas.Item(1)
                }
            } catch {}

            # Pre-slice range geometry BEFORE reading any cell values across COM (prevents 1M-row UsedRange OOM!).
            $totalR = [int]$rng.Rows.Count
            $totalC = [int]$rng.Columns.Count
            $sourceAddr = Get-ExcelRangeAddress $rng

            if (-not $visibleOnly) {
                $rowOffset = [Math]::Max(0, $startRow - 1)
                if ($rowOffset -ge $totalR -or $totalR -le 0 -or $totalC -le 0) {
                    $emptyOut = [ordered]@{
                        ok           = $true
                        workbook     = [string]$wb.Name
                        full_path    = [string]$wb.FullName
                        saved        = [bool]$wb.Saved
                        sheet        = [string]$sh.Name
                        address      = $sourceAddr
                        start_row    = $startRow
                        value_mode   = $valueMode
                        visible_only = $false
                        rows         = 0
                        cols         = 0
                        total_rows   = $totalR
                        total_cols   = $totalC
                        truncated    = $false
                        values       = @()
                    }
                    if ($incForm) { $emptyOut["formulas"] = @() }
                    return $emptyOut
                }
                $sliceC = [Math]::Min($totalC, $maxCols)
                $effMaxRows = $maxRows
                if ($valueMode -eq "formatted") {
                    # Bound per-call COM cell-by-cell .Text reads to <= 4000 cells so wide formatted sheets paginate cleanly without timeout
                    $fmtRowCap = [Math]::Max(1, [int][Math]::Floor(4000.0 / [Math]::Max(1, $sliceC)))
                    if ($effMaxRows -gt $fmtRowCap) { $effMaxRows = $fmtRowCap }
                }
                $sliceR = [Math]::Min($totalR - $rowOffset, $effMaxRows)
                $sliceRng = $rng.Cells.Item(1 + $rowOffset, 1).Resize($sliceR, $sliceC)
                $sliceAddr = Get-ExcelRangeAddress $sliceRng
                $valMat = Read-ExcelSliceMatrix $sliceRng $sliceR $sliceC $valueMode $false
                $rowTrunc = ($rowOffset + $sliceR) -lt $totalR
                $colTrunc = $sliceC -lt $totalC
                $truncated = $rowTrunc -or $colTrunc
                $out = [ordered]@{
                    ok           = $true
                    workbook     = [string]$wb.Name
                    full_path    = [string]$wb.FullName
                    saved        = [bool]$wb.Saved
                    sheet        = [string]$sh.Name
                    address      = if ($sliceAddr) { $sliceAddr } else { $sourceAddr }
                    start_row    = $startRow
                    value_mode   = $valueMode
                    visible_only = $false
                    rows         = $valMat.rows
                    cols         = $valMat.cols
                    total_rows   = $totalR
                    total_cols   = $totalC
                    truncated    = $truncated
                    values       = $valMat.data
                }
                if ($sourceAddr -and $out["address"] -ne $sourceAddr) {
                    $out["source_address"] = $sourceAddr
                }
                if ($rowTrunc) {
                    $out["next_start_row"] = $startRow + $sliceR
                }
                if ($incForm) {
                    $fMat = Read-ExcelSliceFormulas $sliceRng $sliceR $sliceC $false
                    $out["formulas"] = $fMat.data
                }
                return $out
            }

            # visible_only = True: find a guaranteed-visible column & row probe first so hidden Row 1 / Col 1 NEVER lose data!
            $baseRow = [int]$rng.Row
            $baseCol = [int]$rng.Column
            $probeCol = 0
            $scanCols = [Math]::Min($totalC, 256)
            for ($ci = 1; $ci -le $scanCols; $ci++) {
                $cHid = $false
                try { $cHid = [bool]$rng.Columns.Item($ci).Hidden } catch {}
                if (-not $cHid) {
                    $probeCol = $baseCol + $ci - 1
                    break
                }
            }
            if ($probeCol -eq 0 -and $totalC -gt 256) {
                try {
                    $firstVisArea = $rng.SpecialCells(12).Areas.Item(1)
                    if ($null -ne $firstVisArea) { $probeCol = [int]$firstVisArea.Column }
                } catch {}
            }

            $rowBlocks = New-Object System.Collections.Generic.List[object]
            $rowAreasTrunc = $false
            if ($probeCol -gt 0) {
                if ($totalR -eq 1) {
                    # Guard: never call SpecialCells(12) on a 1-cell range (Excel expands 1-cell SpecialCells to entire sheet!)
                    $rHid = $false
                    try { $rHid = [bool]$rng.Rows.Item(1).Hidden } catch {}
                    if (-not $rHid) { $rowBlocks.Add([ordered]@{ start = $baseRow; count = 1 }) }
                } elseif ($totalR -gt 1) {
                    try {
                        $visCol = $sh.Cells.Item($baseRow, $probeCol).Resize($totalR, 1).SpecialCells(12)  # xlCellTypeVisible = 12
                        $areaIdx = 0
                        foreach ($a in $visCol.Areas) {
                            $areaIdx++
                            if ($areaIdx -gt 2000) { $rowAreasTrunc = $true; break }
                            $rowBlocks.Add([ordered]@{ start = [int]$a.Row; count = [int]$a.Rows.Count })
                        }
                    } catch {}
                }
            }

            $colBlocksAll = New-Object System.Collections.Generic.List[object]
            $colAreasTrunc = $false
            if ($rowBlocks.Count -gt 0 -and $probeCol -gt 0) {
                $probeRow = [int]$rowBlocks[0].start
                if ($totalC -eq 1) {
                    $colBlocksAll.Add([ordered]@{ start = $probeCol; count = 1 })
                } elseif ($totalC -gt 1) {
                    try {
                        $visRow = $sh.Cells.Item($probeRow, $baseCol).Resize(1, $totalC).SpecialCells(12)
                        $cAreaIdx = 0
                        foreach ($a in $visRow.Areas) {
                            $cAreaIdx++
                            if ($cAreaIdx -gt 500) { $colAreasTrunc = $true; break }
                            $colBlocksAll.Add([ordered]@{ start = [int]$a.Column; count = [int]$a.Columns.Count })
                        }
                    } catch {}
                }
            }

            $totalVisRows = 0
            foreach ($rb in $rowBlocks) { $totalVisRows += [int]$rb.count }
            $totalVisCols = 0
            $colBlocks = New-Object System.Collections.Generic.List[object]
            $takenCols = 0
            foreach ($cb in $colBlocksAll) {
                $totalVisCols += [int]$cb.count
                if ($takenCols -lt $maxCols) {
                    $takeC = [Math]::Min([int]$cb.count, $maxCols - $takenCols)
                    if ($takeC -gt 0) {
                        $colBlocks.Add([ordered]@{ start = [int]$cb.start; count = $takeC })
                        $takenCols += $takeC
                    }
                }
            }

            $rowsOut = New-Object System.Collections.Generic.List[object]
            $formsOut = New-Object System.Collections.Generic.List[object]
            $rowNums = New-Object System.Collections.Generic.List[int]
            if ($totalVisRows -gt 0 -and $takenCols -gt 0 -and $startRow -le $totalVisRows) {
                $visCursor = 1
                $needRows = $maxRows
                if ($valueMode -eq "formatted") {
                    $fmtRowCap = [Math]::Max(1, [int][Math]::Floor(4000.0 / [Math]::Max(1, $takenCols)))
                    if ($needRows -gt $fmtRowCap) { $needRows = $fmtRowCap }
                }
                foreach ($rb in $rowBlocks) {
                    if ($needRows -le 0) { break }
                    $bStart = [int]$rb.start
                    $bCount = [int]$rb.count
                    $bVisEnd = $visCursor + $bCount - 1
                    if ($bVisEnd -lt $startRow) {
                        $visCursor = $bVisEnd + 1
                        continue
                    }
                    $skipInBlock = [Math]::Max(0, $startRow - $visCursor)
                    $availInBlock = $bCount - $skipInBlock
                    $takeR = [Math]::Min($availInBlock, $needRows)
                    $chunkSheetRow = $bStart + $skipInBlock

                    # Bulk-read each visible column block for this contiguous visible row chunk
                    $chunkRows = @()
                    $chunkForms = @()
                    for ($r = 0; $r -lt $takeR; $r++) {
                        $chunkRows += ,(New-Object System.Collections.Generic.List[object])
                        if ($incForm) { $chunkForms += ,(New-Object System.Collections.Generic.List[object]) }
                        $rowNums.Add($chunkSheetRow + $r)
                    }
                    foreach ($cb in $colBlocks) {
                        $cStart = [int]$cb.start
                        $cTake = [int]$cb.count
                        $blkRng = $sh.Cells.Item($chunkSheetRow, $cStart).Resize($takeR, $cTake)
                        $bValMat = Read-ExcelSliceMatrix $blkRng $takeR $cTake $valueMode $true
                        for ($r = 0; $r -lt $takeR; $r++) {
                            $srcRow = $null
                            if ($r -lt $bValMat.data.Count) { $srcRow = $bValMat.data[$r] }
                            for ($c = 0; $c -lt $cTake; $c++) {
                                $cellV = $null
                                if ($null -ne $srcRow -and $c -lt $srcRow.Count) { $cellV = $srcRow[$c] }
                                $chunkRows[$r].Add($cellV)
                            }
                        }
                        if ($incForm) {
                            $bFormMat = Read-ExcelSliceFormulas $blkRng $takeR $cTake $true
                            for ($r = 0; $r -lt $takeR; $r++) {
                                $srcFRow = $null
                                if ($r -lt $bFormMat.data.Count) { $srcFRow = $bFormMat.data[$r] }
                                for ($c = 0; $c -lt $cTake; $c++) {
                                    $cellF = $null
                                    if ($null -ne $srcFRow -and $c -lt $srcFRow.Count) { $cellF = $srcFRow[$c] }
                                    $chunkForms[$r].Add($cellF)
                                }
                            }
                        }
                    }
                    for ($r = 0; $r -lt $takeR; $r++) {
                        $rowsOut.Add($chunkRows[$r].ToArray())
                        if ($incForm) { $formsOut.Add($chunkForms[$r].ToArray()) }
                    }
                    $needRows -= $takeR
                    $visCursor = $bVisEnd + 1
                }
            }
            $canAdvanceRows = ($rowsOut.Count -gt 0) -and (($startRow - 1 + $rowsOut.Count) -lt $totalVisRows)
            $rowTrunc = $rowAreasTrunc -or $canAdvanceRows
            $colTrunc = $colAreasTrunc -or ($takenCols -lt $totalVisCols)
            $visOut = [ordered]@{
                ok                 = $true
                workbook           = [string]$wb.Name
                full_path          = [string]$wb.FullName
                saved              = [bool]$wb.Saved
                sheet              = [string]$sh.Name
                address            = $sourceAddr
                start_row          = $startRow
                value_mode         = $valueMode
                visible_only       = $true
                rows               = $rowsOut.Count
                cols               = if ($rowsOut.Count -gt 0) { $takenCols } else { 0 }
                total_rows         = $totalR
                total_cols         = $totalC
                total_visible_rows = $totalVisRows
                row_numbers        = $rowNums.ToArray()
                truncated          = ($rowTrunc -or $colTrunc)
                values             = $rowsOut.ToArray()
            }
            if ($rowAreasTrunc -or $colAreasTrunc) { $visOut["area_cap_reached"] = $true }
            if ($canAdvanceRows) { $visOut["next_start_row"] = $startRow + $rowsOut.Count }
            if ($incForm) { $visOut["formulas"] = $formsOut.ToArray() }
            return $visOut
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
                    [WindowsGuiExcelComHelperV2]::SetProp($target, "Formula", $v0)
                } else {
                    [WindowsGuiExcelComHelperV2]::SetProp($target, "Value2", $v0)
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
                    [WindowsGuiExcelComHelperV2]::SetProp($target, "Formula", $mat)
                } else {
                    [WindowsGuiExcelComHelperV2]::SetProp($target, "Value2", $mat)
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

    $resolvedPath = ""
    if ($filePath) {
        if (-not (Test-Path -LiteralPath $filePath)) {
            return [ordered]@{ ok = $false; error_code = "FILE_NOT_FOUND"; error = "Word file not found: $filePath" }
        }
        $resolvedPath = Normalize-OfficeFullPath (Resolve-Path -LiteralPath $filePath).ProviderPath
    }

    $act = Get-ActiveOfficeApp $progIds
    $launchedApp = $false
    $openedDoc = $false
    $app = $null
    if ($null -ne $act) {
        $app = $act.app
    } elseif ($filePath) {
        $app = New-OfficeComApp $avail.prog_id
        $launchedApp = $true
    } else {
        return [ordered]@{ ok = $false; running = $false; error_code = "OFFICE_NOT_RUNNING"; error = "Word is not currently running. Open a document or pass file_path='...' to open a file." }
    }

    $doc = $null
    try {
        if ($launchedApp) {
            $app.Visible = $visible
            try { $app.DisplayAlerts = 0 } catch {}
        }
        if ($filePath) {
            # Exact full-path match ONLY (never attach to a different directory's document sharing the same basename!)
            foreach ($cand in $app.Documents) {
                if ((Normalize-OfficeFullPath ([string]$cand.FullName)).Equals($resolvedPath, [StringComparison]::OrdinalIgnoreCase)) {
                    $doc = $cand
                    break
                }
            }
            if ($null -eq $doc) {
                $pvMatch = Find-OfficeProtectedViewMatch $app "" $resolvedPath
                if ($null -ne $pvMatch) {
                    if ($launchedApp) { Quit-WordAppSafe $app }
                    Release-ComSafe $app
                    return [ordered]@{ ok = $false; protected_view = $true; error_code = "OFFICE_PROTECTED_VIEW"; error = "Word document '$($pvMatch.caption)' is currently open in Protected View. Click 'Enable Editing' in Word first." }
                }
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
                    $pvMatch = Find-OfficeProtectedViewMatch $app $docFilter ""
                    Release-ComSafe $app
                    if ($null -ne $pvMatch) {
                        return [ordered]@{ ok = $false; protected_view = $true; error_code = "OFFICE_PROTECTED_VIEW"; error = "Word document '$($pvMatch.caption)' matching '$docFilter' is open in Protected View. Click 'Enable Editing' in Word first." }
                    }
                    return [ordered]@{ ok = $false; error_code = "OFFICE_DOC_NOT_FOUND"; error = "No open Word document matched '$docFilter'." }
                }
            } else {
                try { $doc = $app.ActiveDocument } catch {}
                if ($null -eq $doc) { $doc = $app.Documents.Item(1) }
            }
        }
    } catch {
        if ($launchedApp -and $null -ne $app) { Quit-WordAppSafe $app }
        Release-ComSafe $app
        throw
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
            $startPara = if ($p.start_paragraph) { [int]$p.start_paragraph } else { 1 }
            $incTables = if ($null -ne $p.include_tables) { [bool]$p.include_tables } else { $true }

            $parasOut = New-Object System.Collections.Generic.List[object]
            $charCount = 0
            $truncated = $false
            $nextStartPara = $null
            $totalParas = [int]$doc.Paragraphs.Count
            # Linear O(N) enumeration via foreach (avoids Word piece-table O(N^2) slowdown on Paragraphs.Item($i))
            $i = 0
            $postCapSkips = 0
            foreach ($para in $doc.Paragraphs) {
                $i++
                if ($i -lt $startPara) { continue }
                $atBudget = ($parasOut.Count -ge $maxParas -or $charCount -ge $maxChars)
                if ($atBudget -and $postCapSkips -ge 200) {
                    $truncated = $true
                    $nextStartPara = $i
                    break
                }
                if ($incTables) {
                    $inTbl = $false
                    try { $inTbl = [bool]$para.Range.Information(12) } catch {}  # wdWithInTable = 12
                    if ($inTbl) {
                        if ($atBudget) { $postCapSkips++ }
                        continue
                    }
                }
                $txt = Clean-WordText ([string]$para.Range.Text)
                if ($txt.Length -eq 0) {
                    if ($atBudget) { $postCapSkips++ }
                    continue
                }
                if ($atBudget) {
                    $truncated = $true
                    $nextStartPara = $i
                    break
                }
                $styleName = ""
                try { $styleName = [string]$para.Style.NameLocal } catch {}
                # Language-independent WdOutlineLevel: 1..9 = Heading 1..9, 10 = wdOutlineLevelBodyText
                $outlineLvl = 10
                try { $outlineLvl = [int]$para.OutlineLevel } catch {}
                if (($charCount + $txt.Length) -gt $maxChars) {
                    $rem = [Math]::Max(0, $maxChars - $charCount)
                    $txt = $txt.Substring(0, $rem)
                    $truncated = $true
                }
                $charCount += $txt.Length
                $parasOut.Add([ordered]@{ index = $i; style = $styleName; outline_level = $outlineLvl; text = $txt })
            }

            $tablesOut = New-Object System.Collections.Generic.List[object]
            $totalTables = [int]$doc.Tables.Count
            if ($incTables -and $totalTables -gt 0) {
                $ti = 0
                foreach ($tbl in $doc.Tables) {
                    $ti++
                    if ($ti -gt 20) { break }
                    $hasMerged = $false
                    try { if (-not [bool]$tbl.Uniform) { $hasMerged = $true } } catch { $hasMerged = $true }
                    $tblLevel = 1
                    try { $tblLevel = [int]$tbl.NestingLevel } catch {}
                    $hintRows = 0
                    $hintCols = 0
                    try { $hintRows = [int]$tbl.Rows.Count } catch { $hasMerged = $true }
                    try { $hintCols = [int]$tbl.Columns.Count } catch { $hasMerged = $true }

                    # Enumerate $tbl.Range.Cells instead of Rows.Count/Columns.Count/Cell(r,c) so horizontally
                    # or vertically merged tables NEVER crash with Word COM 5991/5992/5941!
                    $cellMap = @{}
                    $maxRow = 0
                    $maxCol = 0
                    $cellsVisited = 0
                    $tblTrunc = $false
                    try {
                        foreach ($cell in $tbl.Range.Cells) {
                            $cellsVisited++
                            if ($cellsVisited -gt 4000) { $tblTrunc = $true; break }
                            try { if ([int]$cell.NestingLevel -ne $tblLevel) { continue } } catch {}
                            $ri = 0; $ci = 0
                            try { $ri = [int]$cell.RowIndex; $ci = [int]$cell.ColumnIndex } catch { continue }
                            if ($ri -le 0 -or $ci -le 0) { continue }
                            if ($ri -gt $maxRow) { $maxRow = $ri }
                            if ($ci -gt $maxCol) { $maxCol = $ci }
                            if ($ri -gt 100 -or $ci -gt 20) {
                                $tblTrunc = $true
                                continue
                            }
                            $cellTxt = ""
                            try { $cellTxt = Clean-WordText ([string]$cell.Range.Text) } catch {}
                            $cellMap["$ri,$ci"] = $cellTxt
                        }
                    } catch {
                        $hasMerged = $true
                    }
                    $actualRows = [Math]::Max($maxRow, $hintRows)
                    $actualCols = [Math]::Max($maxCol, $hintCols)
                    $outR = [Math]::Min($maxRow, 100)
                    $outC = [Math]::Min($maxCol, 20)
                    if ($actualRows -gt 100 -or $actualCols -gt 20) { $tblTrunc = $true }
                    $tRows = New-Object System.Collections.Generic.List[object]
                    for ($r = 1; $r -le $outR; $r++) {
                        $rowArr = New-Object System.Collections.Generic.List[string]
                        for ($c = 1; $c -le $outC; $c++) {
                            $k = "$r,$c"
                            $rowArr.Add($(if ($cellMap.ContainsKey($k)) { $cellMap[$k] } else { "" }))
                        }
                        $tRows.Add($rowArr.ToArray())
                    }
                    $tablesOut.Add([ordered]@{
                        table_index      = $ti
                        rows             = $actualRows
                        cols             = $actualCols
                        has_merged_cells = $hasMerged
                        truncated        = $tblTrunc
                        data             = $tRows.ToArray()
                    })
                }
            }
            $wdOut = [ordered]@{
                ok               = $true
                document         = [string]$doc.Name
                full_path        = [string]$doc.FullName
                saved            = [bool]$doc.Saved
                start_paragraph  = $startPara
                total_paragraphs = $totalParas
                total_tables     = $totalTables
                truncated        = $truncated
                paragraphs       = $parasOut.ToArray()
                tables           = $tablesOut.ToArray()
            }
            if ($null -ne $nextStartPara) {
                $wdOut["next_start_paragraph"] = $nextStartPara
            }
            return $wdOut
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

    $resolvedPath = ""
    if ($filePath) {
        if (-not (Test-Path -LiteralPath $filePath)) {
            return [ordered]@{ ok = $false; error_code = "FILE_NOT_FOUND"; error = "PowerPoint file not found: $filePath" }
        }
        $resolvedPath = Normalize-OfficeFullPath (Resolve-Path -LiteralPath $filePath).ProviderPath
    }

    $act = Get-ActiveOfficeApp $progIds
    $launchedApp = $false
    $openedDoc = $false
    $app = $null
    if ($null -ne $act) {
        $app = $act.app
    } elseif ($filePath) {
        $app = New-OfficeComApp $avail.prog_id
        $launchedApp = $true
    } else {
        return [ordered]@{ ok = $false; running = $false; error_code = "OFFICE_NOT_RUNNING"; error = "PowerPoint is not currently running. Open a presentation or pass file_path='...' to open a file." }
    }

    $pres = $null
    try {
        if ($filePath) {
            # Exact full-path match ONLY (never attach to a different directory's presentation sharing the same basename!)
            foreach ($cand in $app.Presentations) {
                if ((Normalize-OfficeFullPath ([string]$cand.FullName)).Equals($resolvedPath, [StringComparison]::OrdinalIgnoreCase)) {
                    $pres = $cand
                    break
                }
            }
            if ($null -eq $pres) {
                $pvMatch = Find-OfficeProtectedViewMatch $app "" $resolvedPath
                if ($null -ne $pvMatch) {
                    if ($launchedApp) { try { $app.Quit() } catch {} }
                    Release-ComSafe $app
                    return [ordered]@{ ok = $false; protected_view = $true; error_code = "OFFICE_PROTECTED_VIEW"; error = "PowerPoint presentation '$($pvMatch.caption)' is currently open in Protected View. Click 'Enable Editing' first." }
                }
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
                    $pvMatch = Find-OfficeProtectedViewMatch $app $presFilter ""
                    Release-ComSafe $app
                    if ($null -ne $pvMatch) {
                        return [ordered]@{ ok = $false; protected_view = $true; error_code = "OFFICE_PROTECTED_VIEW"; error = "PowerPoint presentation '$($pvMatch.caption)' matching '$presFilter' is open in Protected View. Click 'Enable Editing' first." }
                    }
                    return [ordered]@{ ok = $false; error_code = "OFFICE_DOC_NOT_FOUND"; error = "No open PowerPoint presentation matched '$presFilter'." }
                }
            } else {
                try { $pres = $app.ActivePresentation } catch {}
                if ($null -eq $pres) { $pres = $app.Presentations.Item(1) }
            }
        }
    } catch {
        if ($launchedApp -and $null -ne $app) { try { $app.Quit() } catch {} }
        Release-ComSafe $app
        throw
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

$script:PptShapeTypeNames = @{
    1  = "auto_shape"
    2  = "callout"
    3  = "chart"
    4  = "comment"
    5  = "freeform"
    6  = "group"
    7  = "embedded_ole"
    8  = "form_control"
    9  = "line"
    10 = "linked_ole"
    11 = "linked_picture"
    12 = "ole_control"
    13 = "picture"
    14 = "placeholder"
    15 = "text_effect"
    16 = "media"
    17 = "text_box"
    19 = "table"
    20 = "canvas"
    21 = "diagram"
    24 = "smartart"
    28 = "graphic"
}

function Get-PptShapeText($sh) {
    try {
        if ([int]$sh.HasTextFrame -ne 0 -and [int]$sh.TextFrame.HasText -ne 0) {
            $t = Clean-WordText ([string]$sh.TextFrame.TextRange.Text)
            if ($t.Length -gt 0) { return $t }
        }
    } catch {}
    try {
        $tf2 = $sh.TextFrame2
        if ($null -ne $tf2 -and [int]$tf2.HasText -ne 0) {
            $t2 = Clean-WordText ([string]$tf2.TextRange.Text)
            if ($t2.Length -gt 0) { return $t2 }
        }
    } catch {}
    return ""
}

function Collect-PptShapeInfo($sh, [int]$topIdx, [string]$groupPath, [int]$depth, $texts, $tables, $smartArt, $charts, $nonTextShapes) {
    $sName = ""; try { $sName = [string]$sh.Name } catch {}
    $sType = 0;  try { $sType = [int]$sh.Type } catch {}
    $altText = ""; try { $altText = (Clean-WordText ([string]$sh.AlternativeText)).Trim() } catch {}
    $nextPath = if ($groupPath) { "$groupPath > $sName" } else { $sName }

    # 1. Recursive msoGroup (6): walk nested GroupItems up to depth 8
    if ($sType -eq 6) {
        if ($depth -lt 8) {
            try {
                foreach ($gi in $sh.GroupItems) {
                    Collect-PptShapeInfo $gi $topIdx $nextPath ($depth + 1) $texts $tables $smartArt $charts $nonTextShapes
                }
            } catch {}
        }
        return
    }

    $extracted = $false

    # 2. Slide Table (HasTable)
    $hasTbl = $false
    try { $hasTbl = ([int]$sh.HasTable -ne 0) } catch {}
    if ($hasTbl) {
        try {
            $tbl = $sh.Table
            $rTot = [int]$tbl.Rows.Count
            $cTot = [int]$tbl.Columns.Count
            $rCap = [Math]::Min($rTot, 50)
            $cCap = [Math]::Min($cTot, 20)
            $tRows = New-Object System.Collections.Generic.List[object]
            for ($r = 1; $r -le $rCap; $r++) {
                $rowArr = New-Object System.Collections.Generic.List[string]
                for ($c = 1; $c -le $cCap; $c++) {
                    $cellTxt = ""
                    try { $cellTxt = Get-PptShapeText ($tbl.Cell($r, $c).Shape) } catch {}
                    $rowArr.Add($cellTxt)
                }
                $tRows.Add($rowArr.ToArray())
            }
            $tEntry = [ordered]@{
                shape_index = $topIdx
                shape_name  = $sName
                rows        = $rTot
                cols        = $cTot
                truncated   = ($rTot -gt $rCap -or $cTot -gt $cCap)
                data        = $tRows.ToArray()
            }
            if ($groupPath) { $tEntry["group_path"] = $groupPath }
            $tables.Add($tEntry)
            $extracted = $true
        } catch {}
    }

    # 3. SmartArt (HasSmartArt)
    $hasSa = $false
    try { $hasSa = ([int]$sh.HasSmartArt -ne 0) } catch {}
    if (-not $extracted -and $hasSa) {
        try {
            $sa = $sh.SmartArt
            $saLayout = ""; try { $saLayout = [string]$sa.Layout.Name } catch {}
            $saNodes = New-Object System.Collections.Generic.List[object]
            $nCount = 0
            foreach ($nd in $sa.AllNodes) {
                $nCount++
                if ($nCount -gt 200) { break }
                $nt = ""
                try { $nt = Clean-WordText ([string]$nd.TextFrame2.TextRange.Text) } catch {}
                if ($nt.Length -eq 0) { continue }
                $nl = 1
                try { $nl = [int]$nd.Level } catch {}
                $saNodes.Add([ordered]@{ level = $nl; text = $nt })
            }
            $saEntry = [ordered]@{
                shape_index = $topIdx
                shape_name  = $sName
                layout      = $saLayout
                nodes       = $saNodes.ToArray()
            }
            if ($groupPath) { $saEntry["group_path"] = $groupPath }
            $smartArt.Add($saEntry)
            $extracted = $true
        } catch {}
    }

    # 4. Chart (HasChart — read cached title/type/series WITHOUT activating external Excel UI!)
    $hasCh = $false
    try { $hasCh = ([int]$sh.HasChart -ne 0) } catch {}
    if (-not $extracted -and $hasCh) {
        try {
            $ch = $sh.Chart
            $chTitle = ""
            try { if ($ch.HasTitle) { $chTitle = Clean-WordText ([string]$ch.ChartTitle.Text) } } catch {}
            $chType = $null
            try { $chType = [int]$ch.ChartType } catch {}
            $seriesOut = New-Object System.Collections.Generic.List[object]
            try {
                $sc = $ch.SeriesCollection()
                $scCnt = [Math]::Min([int]$sc.Count, 20)
                for ($k = 1; $k -le $scCnt; $k++) {
                    $ser = $sc.Item($k)
                    $serName = ""; try { $serName = [string]$ser.Name } catch {}
                    $valsList = New-Object System.Collections.Generic.List[object]
                    try {
                        $rawV = $ser.Values
                        if ($null -ne $rawV) {
                            $vi = 0
                            foreach ($item in @($rawV)) {
                                if ($vi -ge 50) { break }
                                $valsList.Add((Convert-ExcelCellVal $item))
                                $vi++
                            }
                        }
                    } catch {}
                    $xList = New-Object System.Collections.Generic.List[object]
                    try {
                        $rawX = $ser.XValues
                        if ($null -ne $rawX) {
                            $xi = 0
                            foreach ($item in @($rawX)) {
                                if ($xi -ge 50) { break }
                                $xList.Add((Convert-ExcelCellVal $item))
                                $xi++
                            }
                        }
                    } catch {}
                    $seriesOut.Add([ordered]@{
                        name     = $serName
                        values   = $valsList.ToArray()
                        x_values = $xList.ToArray()
                    })
                }
            } catch {}
            $cEntry = [ordered]@{
                shape_index = $topIdx
                shape_name  = $sName
                title       = $chTitle
                chart_type  = $chType
                series      = $seriesOut.ToArray()
            }
            if ($groupPath) { $cEntry["group_path"] = $groupPath }
            $charts.Add($cEntry)
            $extracted = $true
        } catch {}
    }

    # 5. TextFrame / TextFrame2
    if (-not $extracted) {
        $txt = Get-PptShapeText $sh
        if ($txt.Length -gt 0) {
            $txtEntry = [ordered]@{ shape_index = $topIdx; shape_name = $sName; text = $txt }
            if ($groupPath) { $txtEntry["group_path"] = $groupPath }
            $texts.Add($txtEntry)
            $extracted = $true
        }
    }

    # 6. Non-text visual shapes (pictures, media, OLE, icons/auto-shapes without text; skip empty placeholders without alt_text)
    if (-not $extracted) {
        if ($sType -eq 14 -and -not $altText) { return }
        $tName = if ($script:PptShapeTypeNames.ContainsKey($sType)) { $script:PptShapeTypeNames[$sType] } else { "type_$sType" }
        $ntEntry = [ordered]@{
            shape_index = $topIdx
            shape_name  = $sName
            shape_type  = $sType
            type_name   = $tName
            alt_text    = $altText
        }
        if ($groupPath) { $ntEntry["group_path"] = $groupPath }
        $nonTextShapes.Add($ntEntry)
    }
}

function Read-PptSlideInfo($slide, [int]$idx) {
    $title = ""
    try {
        if ($slide.Shapes.HasTitle -ne 0) {
            $title = Get-PptShapeText ($slide.Shapes.Title)
        }
    } catch {}
    $layoutName = ""
    try { $layoutName = [string]$slide.CustomLayout.Name } catch {}
    $isHidden = $false
    try { $isHidden = ([int]$slide.SlideShowTransition.Hidden -ne 0) } catch {}

    $texts         = New-Object System.Collections.Generic.List[object]
    $tables        = New-Object System.Collections.Generic.List[object]
    $smartArt      = New-Object System.Collections.Generic.List[object]
    $charts        = New-Object System.Collections.Generic.List[object]
    $nonTextShapes = New-Object System.Collections.Generic.List[object]

    $sCnt = [int]$slide.Shapes.Count
    for ($si = 1; $si -le $sCnt; $si++) {
        $sh = $slide.Shapes.Item($si)
        Collect-PptShapeInfo $sh $si "" 0 $texts $tables $smartArt $charts $nonTextShapes
    }
    $notes = ""
    $nsh = Get-PptNotesShape $slide
    if ($null -ne $nsh) {
        $notes = Get-PptShapeText $nsh
    }
    return [ordered]@{
        index           = $idx
        title           = $title
        layout          = $layoutName
        hidden          = $isHidden
        shape_count     = $sCnt
        texts           = $texts.ToArray()
        tables          = $tables.ToArray()
        smartart        = $smartArt.ToArray()
        charts          = $charts.ToArray()
        non_text_shapes = $nonTextShapes.ToArray()
        notes           = $notes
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
            $startSlide = if ($null -ne $p.start_slide) { [int]$p.start_slide } else { 1 }
            $maxSlides = if ($null -ne $p.max_slides) { [int]$p.max_slides } else { 60 }
            $truncated = $false
            $nextStartSlide = $null
            if ($null -ne $p.slide_index) {
                $idx = [int]$p.slide_index
                if ($idx -lt 1 -or $idx -gt $totalSlides) {
                    return [ordered]@{ ok = $false; error_code = "SLIDE_OUT_OF_RANGE"; error = "slide_index $idx out of range (1..$totalSlides)." }
                }
                $startSlide = $idx
                $slidesOut.Add((Read-PptSlideInfo ($pres.Slides.Item($idx)) $idx))
            } elseif ($startSlide -le $totalSlides) {
                $endIdx = [Math]::Min($totalSlides, $startSlide + $maxSlides - 1)
                for ($i = $startSlide; $i -le $endIdx; $i++) {
                    $slidesOut.Add((Read-PptSlideInfo ($pres.Slides.Item($i)) $i))
                }
                if ($endIdx -lt $totalSlides) {
                    $truncated = $true
                    $nextStartSlide = $endIdx + 1
                }
            }
            $ppOut = [ordered]@{
                ok              = $true
                presentation    = [string]$pres.Name
                full_path       = [string]$pres.FullName
                saved           = ([int]$pres.Saved -ne 0)
                slide_count     = $totalSlides
                start_slide     = $startSlide
                returned_slides = $slidesOut.Count
                truncated       = $truncated
                slides          = $slidesOut.ToArray()
            }
            if ($null -ne $nextStartSlide) {
                $ppOut["next_start_slide"] = $nextStartSlide
            }
            return $ppOut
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

if ($MyInvocation.InvocationName -ne '.') {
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
        $script:Writer.WriteLine(($resp | ConvertTo-Json -Depth 12 -Compress))
        $script:Writer.Flush()
    }
} finally {
    if ($null -ne $script:TcpClient) {
        try { $script:TcpClient.Close() } catch {}
    }
}
}
