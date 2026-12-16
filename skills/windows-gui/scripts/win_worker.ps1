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
$script:ClosingExcel = @()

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

        public static string GetState() { return ReadState(GetEndpoint()); }

        private static string ReadState(IAudioEndpointVolume ep) {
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
            return ReadState(ep);
        }
    }

    public static class DpiHelper {
        [DllImport("user32.dll", EntryPoint="GetWindowLongW")]
        private static extern int ReadWindowStyle(IntPtr hwnd, int index);
        public static bool IsPlainEdit(IntPtr hwnd) {
            int style = ReadWindowStyle(hwnd, -16);
            return style != 0 && (style & 0x20) == 0; // ES_PASSWORD
        }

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

# Slot order mirrors UIAutomationCore's IUnknown interfaces. Unused members
# reserve their original vtable positions without a generated interop DLL.
function Initialize-NativeUia {
    if ('WinGuiUia.NativeText' -as [type]) { return $true }
    if ($script:UiaCompileError) { return $false }
    try {
        Add-Type -Language CSharp -TypeDefinition @'
using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;

namespace WinGuiUia {
    [ComImport, Guid("e22ad333-b25f-460c-83d0-0581107395c9")]
    internal class CUIAutomation8 { }

    [ComImport, Guid("352ffba8-0973-437c-a61f-f64cafd81df9"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IUIAutomationCondition { }

    [ComImport, Guid("34723aff-0c9d-49d0-9896-7ab52df8cd8a"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IUIAutomation2 {
        void Slot00(); void Slot01(); void Slot02();
        IUIAutomationElement ElementFromHandle(IntPtr hwnd);
        void Slot04(); void Slot05(); void Slot06();
        IUIAutomationElement ElementFromHandleBuildCache(IntPtr hwnd, IUIAutomationCacheRequest cache);
        void Slot08(); void Slot09(); void Slot10(); void Slot11(); void Slot12(); void Slot13(); void Slot14();
        IUIAutomationCondition ControlViewCondition { get; }
        IUIAutomationCondition ContentViewCondition { get; }
        IUIAutomationCacheRequest CreateCacheRequest();
        IUIAutomationCondition CreateTrueCondition();
        void Slot19();
        IUIAutomationCondition CreatePropertyCondition(int property, [MarshalAs(UnmanagedType.Struct)] object value);
        void Slot21();
        IUIAutomationCondition CreateAndCondition(IUIAutomationCondition left, IUIAutomationCondition right);
        void Slot23(); void Slot24();
        IUIAutomationCondition CreateOrCondition(IUIAutomationCondition left, IUIAutomationCondition right);
        void Slot26(); void Slot27(); void Slot28(); void Slot29(); void Slot30(); void Slot31();
        void Slot32(); void Slot33(); void Slot34(); void Slot35(); void Slot36(); void Slot37();
        void Slot38(); void Slot39(); void Slot40(); void Slot41(); void Slot42(); void Slot43();
        void Slot44(); void Slot45(); void Slot46(); void Slot47(); void Slot48(); void Slot49();
        void Slot50(); void Slot51(); void Slot52(); void Slot53(); void Slot54(); void Slot55(); void Slot56();
        uint ConnectionTimeout { get; set; }
        uint TransactionTimeout { get; set; }
    }

    [ComImport, Guid("b32a92b5-bc25-4078-9c08-d7ee95c48e03"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IUIAutomationCacheRequest {
        void AddProperty(int property);
        void AddPattern(int pattern);
        IUIAutomationCacheRequest Clone();
        int TreeScope { get; set; }
        IUIAutomationCondition TreeFilter { get; set; }
        int AutomationElementMode { get; set; }
    }

    [ComImport, Guid("d22108aa-8ac5-49a5-837b-37bbb3d7591e"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IUIAutomationElement {
        void Slot00();
        [return: MarshalAs(UnmanagedType.SafeArray, SafeArraySubType = VarEnum.VT_I4)] int[] GetRuntimeId();
        void Slot02(); void Slot03();
        IUIAutomationElement FindFirstBuildCache(int scope, IUIAutomationCondition condition, IUIAutomationCacheRequest cache);
        IUIAutomationElementArray FindAllBuildCache(int scope, IUIAutomationCondition condition, IUIAutomationCacheRequest cache);
        IUIAutomationElement BuildUpdatedCache(IUIAutomationCacheRequest cache);
        [return: MarshalAs(UnmanagedType.Struct)] object GetCurrentPropertyValue(int property);
        void Slot08();
        [return: MarshalAs(UnmanagedType.Struct)] object GetCachedPropertyValue(int property);
        void Slot10(); void Slot11(); void Slot12();
        [return: MarshalAs(UnmanagedType.IUnknown)] object GetCurrentPattern(int pattern);
        [return: MarshalAs(UnmanagedType.IUnknown)] object GetCachedPattern(int pattern);
        IUIAutomationElement GetCachedParent();
        IUIAutomationElementArray GetCachedChildren();
    }

    [ComImport, Guid("14314595-b4bc-4055-95f2-58f2e42c9855"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IUIAutomationElementArray {
        int Length { get; }
        IUIAutomationElement GetElement(int index);
    }

    [ComImport, Guid("414c3cdc-856b-4f5b-8538-3131c6302550"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IUIAutomationGridPattern {
        IUIAutomationElement GetItem(int row, int column);
        int CurrentRowCount { get; }
        int CurrentColumnCount { get; }
    }

    [ComImport, Guid("620e691c-ea96-4710-a850-754b24ce2417"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IUIAutomationTablePattern {
        IUIAutomationElementArray GetCurrentRowHeaders();
        IUIAutomationElementArray GetCurrentColumnHeaders();
    }

    [ComImport, Guid("ce4ae76a-e717-4c98-81ea-47371d028eb6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IUIAutomationTextRangeArray {
        int Length { get; }
        IUIAutomationTextRange GetElement(int index);
    }

    [ComImport, Guid("32eba289-3583-42c9-9c59-3b6d9a1e9b6a"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IUIAutomationTextPattern {
        void Slot00(); void Slot01(); void Slot02();
        IUIAutomationTextRangeArray GetVisibleRanges();
        IUIAutomationTextRange DocumentRange { get; }
    }

    [ComImport, Guid("a543cc6a-f4ae-494b-8239-c814481187a8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IUIAutomationTextRange {
        void Slot00(); void Slot01();
        int CompareEndpoints(int here, IUIAutomationTextRange other, int there);
        void Slot03(); void Slot04();
        void Slot05(); void Slot06(); void Slot07(); void Slot08();
        [return: MarshalAs(UnmanagedType.BStr)] string GetText(int maxLength);
    }

    public sealed partial class NativeText {
        const int Element = 1, Children = 2, Subtree = 7;
        const int Bounds = 30001, ControlType = 30003, Name = 30005, Enabled = 30010, AutomationId = 30011,
            Password = 30019, Offscreen = 30022, HasText = 30040, HasValue = 30043, Value = 30045, LegacyName = 30092,
            LegacyValue = 30093, AriaRole = 30101, LandmarkType = 30157, TextPattern = 10014;
        const int Edit = 50004, Hyperlink = 50005, ListItem = 50007, MenuBar = 50010, ScrollBar = 50014,
            Text = 50020, TreeItem = 50024, DataItem = 50029, Document = 50030, HeaderItem = 50035, TitleBar = 50037;
        static readonly int[] Fields = { ControlType, Name, Offscreen, AutomationId, AriaRole, LandmarkType,
            Value, LegacyName, LegacyValue, Password, HasText, HasValue, Bounds, Enabled, HasGrid, HasTable,
            AriaProperties, HeadingLevel };
        static readonly HashSet<string> ChromeIds = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "Minimize", "Maximize", "Close", "Minimize-Restore", "Maximize-Restore", "TitleBar", "SystemMenuBar"
        };
        // The stdio worker processes calls serially on the same COM apartment.
        [ThreadStatic] static IUIAutomation2 shared;
        readonly IUIAutomation2 client;
        readonly Stopwatch timer = Stopwatch.StartNew();
        readonly int timeout, maxNodes, maxChars;
        readonly bool includeChrome, includeLinks;
        readonly List<Hashtable> links = new List<Hashtable>();
        readonly HashSet<string> seenLinks = new HashSet<string>(StringComparer.Ordinal);
        // A nested document formats its own headings, without touching a
        // neighbouring document or moving its range ahead of the toolbar.
        List<string> patterns = new List<string>();
        readonly List<string> lines = new List<string>();
        readonly List<bool> inlineLabels = new List<bool>();
        int visited, textSize;
        bool limited, rangeTruncated, omittedDocuments, windowScope, hasNestedRange;
        bool emptyWebDocument, hasDocumentText;
        HashSet<string> visitedDocs;
        int[] bounds;
        long bestArea;
        NativeText(int ms, int nodes, int chars, bool chrome, bool withLinks) {
            timeout = ms; maxNodes = nodes; maxChars = chars; includeChrome = chrome; includeLinks = withLinks;
            client = shared ?? (shared = (IUIAutomation2)new CUIAutomation8());
            client.ConnectionTimeout = (uint)Math.Max(50, Math.Min(ms, 500));
            client.TransactionTimeout = (uint)Math.Max(50, Math.Min(ms, 1500));
        }

        IUIAutomationCacheRequest Cache(int scope, params int[] ids) {
            var request = client.CreateCacheRequest();
            request.TreeScope = scope;
            request.TreeFilter = client.ControlViewCondition;
            foreach (int id in ids) {
                try { request.AddProperty(id); }
                catch (COMException) { if (id != HeadingLevel) throw; }
            }
            return request;
        }

        static object Cached(IUIAutomationElement el, int id) {
            try { return el.GetCachedPropertyValue(id); } catch (COMException) { return null; }
        }
        static string Str(IUIAutomationElement el, int id) {
            string raw = Cached(el, id) as string ?? "";
            return id == Value || id == LegacyValue ? raw.Trim('\r','\n') : raw.Trim();
        }
        static int Number(IUIAutomationElement el, int id) {
            object o = Cached(el, id);
            return o is int ? (int)o : 0;
        }
        static bool Flag(IUIAutomationElement el, int id) {
            return true.Equals(Cached(el, id));
        }
        static string Label(IUIAutomationElement el, int field, int alt) {
            string text = Str(el, field);
            return text.Length == 0 ? Str(el, alt) : text;
        }
        static int[] Rect(IUIAutomationElement el) {
            var xywh = Cached(el, Bounds) as double[];
            if (xywh == null || xywh.Length != 4) return null;
            int[] r = new int[4];
            for (int i = 0; i < 4; i++) {
                if (double.IsNaN(xywh[i]) || Math.Abs(xywh[i]) > Int32.MaxValue) return null;
                r[i] = (int)Math.Round(xywh[i]);
            }
            return r;
        }
        bool Exhausted() {
            if (timer.ElapsedMilliseconds >= timeout || visited >= maxNodes) limited = true;
            return limited;
        }
        string ReadRange(IUIAutomationElement el, bool measureExtent = false) {
            if (Flag(el, Password) || !Flag(el, HasText)) return "";
            try {
                var p = el.GetCurrentPattern(TextPattern) as IUIAutomationTextPattern;
                if (p == null) return "";
                var range = p.DocumentRange;
                string raw = range.GetText(maxChars + 1) ?? "";
                if (measureExtent && raw.Length > 0 && raw.Length <= maxChars && !Exhausted()) {
                    try {
                        var visible = p.GetVisibleRanges();
                        if (visible != null && visible.Length > 0) {
                            // A visible-only virtualized provider is not evidence of a complete document.
                            offscreenRange = range.CompareEndpoints(0,visible.GetElement(0),0) < 0 ||
                                range.CompareEndpoints(1,visible.GetElement(visible.Length-1),1) > 0;
                        }
                    } catch (COMException) {}
                }
                if (raw.Length > maxChars) rangeTruncated = true;
                return raw.Trim('\r','\n');
            } catch (COMException) { return ""; }
        }

        void AddLink(IUIAutomationElement el) {
            if (Flag(el, Password)) return;
            string label = Label(el, Name, LegacyName), url = Label(el, Value, LegacyValue);
            if (url == label && !Uri.IsWellFormedUriString(url, UriKind.Absolute)) url = "";
            if ((label.Length + url.Length) > 0 && seenLinks.Add(label + "\0" + url)) {
                links.Add(new Hashtable { {"text",label}, {"url",url} });
            }
        }

        void AddLine(string value, bool label = false) {
            if (String.IsNullOrWhiteSpace(value)) return;
            if (textSize > maxChars * 2 + 4096) { limited = true; return; }
            lines.Add(value);
            inlineLabels.Add(label);
            textSize += value.Length;
        }

        const int HasGrid = 30030, HasTable = 30038, HasGridItem = 30029, GridRow = 30064, GridColumn = 30065,
            AriaProperties = 30102, HeadingLevel = 30173, GridPattern = 10006, TablePattern = 10012,
            DataGrid = 50028, Header = 50034, Table = 50036, MaxCells = 256, MaxColumns = 32;
        int cells, tableCount, headingCount;
        bool tablesTruncated, offscreenRange;
        IUIAutomationCacheRequest cellCache, contentCache;

        public static int Level(int heading, string role, string properties) {
            if (heading >= 80051 && heading <= 80059) return Math.Min(6, heading - 80050);
            if (!String.Equals(role, "heading", StringComparison.OrdinalIgnoreCase)) return 0;
            Match level = Regex.Match(properties ?? "", @"(?:^|[;,\s])(?:aria-)?level\s*[:=]\s*([1-9])(?:$|[;,\s])",
                                      RegexOptions.IgnoreCase);
            return level.Success ? Math.Min(6, level.Groups[1].Value[0] - '0') : 1;
        }
        static string EscapeCell(string value) {
            return Clean(value).Replace(@"\", @"\\").Replace("|", @"\|").Replace("\n", "<br>").Trim();
        }
        static int ColumnCount(string[] headers, string[][] rows) {
            int width = headers == null ? 0 : headers.Length;
            foreach (var row in rows) if (row != null) width = Math.Max(width, row.Length);
            return Math.Min(width, MaxColumns);
        }
        public static string Markdown(string[] headers, string[][] rows) {
            if (rows == null || rows.Length == 0) return "";
            int cols = ColumnCount(headers, rows);
            if (cols <= 0) return "";
            var output = new StringBuilder();
            int budget = MaxCells;
            for (int r = -2; r < rows.Length && budget >= cols; r++) {
                string[] values = r < 0 ? headers : rows[r];
                if (output.Length != 0) output.Append('\n');
                output.Append("|");
                for (int c = 0; c < cols; c++) {
                    string text = values != null && c < values.Length ? EscapeCell(values[c]) : "";
                    if (r == -2 && text == "") text = "C" + (c + 1);
                    output.Append(' ').Append(r == -1 ? "---" : text).Append(" |");
                }
                if (r >= 0) budget -= cols;
            }
            return output.ToString();
        }

        // Keep the document's reading order when TextPattern already supplied
        // the heading or the table as plain lines. Never replace a partial row.
        bool ReplaceBlock(string raw, string formatted) {
            if (String.IsNullOrWhiteSpace(raw)) return false;
            string needle = "\n" + Clean(raw) + "\n";
            for (int i = 0; i < patterns.Count; i++) {
                string original = "\n" + Clean(patterns[i]) + "\n";
                int at = original.IndexOf(needle, StringComparison.Ordinal);
                if (at < 0) continue;
                if (formatted == null) return true; // A subdocument already lies within this range.
                patterns[i] = (original.Substring(0,at+1) + formatted +
                              original.Substring(at+needle.Length-1)).Trim('\n');
                return true;
            }
            return false;
        }

        bool CanReadCell() {
            if (cells >= MaxCells || Exhausted()) {
                tablesTruncated = true;
                return false;
            }
            cells++;
            visited++;
            return true;
        }

        // Only data cells and their contents have value semantics. Headers
        // can expose an empty value alongside a meaningful accessible name.
        // Null signals an interrupted template read. Empty text is valid data.
        string CellText(IUIAutomationElement cell, bool inspectChildren = false, bool data = false) {
            if (cell == null || !false.Equals(Cached(cell,Password))) return "";
            var mode = data ? Cached(cell,HasValue) : false;
            if (!(mode is bool)) { tablesTruncated = true; return ""; }
            bool explicitValue = (bool)mode;
            string value = explicitValue ? Cached(cell,Value) as string : Label(cell,Value,LegacyValue);
            if (value == null) { tablesTruncated = true; return ""; }

            if (String.IsNullOrWhiteSpace(value)) {
                var children = inspectChildren ? cell.GetCachedChildren() : null;
                if (children != null && children.Length > 0) {
                    // Template text outranks the container's name. Never fall
                    // back to an aggregate label after skipping a private child.
                    var parts = new List<string>();
                    for (int i = 0; i < children.Length; i++) {
                        if (!CanReadCell()) return null;
                        var child = children.GetElement(i);
                        if (child == null) { tablesTruncated = true; continue; }
                        int type = Number(child,ControlType);
                        if (type != Text && type != Edit && type != Hyperlink) { tablesTruncated = true; continue; }
                        string part = CellText(child, data: true);
                        if (!String.IsNullOrWhiteSpace(part)) parts.Add(part);
                    }
                    // A name-only container with unreadable or empty children
                    // cannot safely supply an aggregate label.
                    if (!explicitValue && parts.Count == 0) tablesTruncated = true;
                    value = String.Join(" ", parts.ToArray());
                } else if (!explicitValue) value = Label(cell,Name,LegacyName);
            }
            if (value.Length > 512) {
                tablesTruncated = true;
                value = value.Substring(0, Char.IsHighSurrogate(value[511]) ? 511 : 512) + "…";
            }
            return value;
        }

        bool AtCell(IUIAutomationElement cell, int r, int c) {
            if (cell == null) { tablesTruncated = true; return false; }
            // Providers return the span's anchor from covered cells.
            return !Flag(cell, HasGridItem) || (Number(cell,GridRow) == r && Number(cell,GridColumn) == c);
        }

        string GridText(IUIAutomationElement item, int r, int c) {
            var cell = item.BuildUpdatedCache(cellCache);
            if (!AtCell(cell, r, c) || !false.Equals(Cached(cell, Password))) return "";
            // Keep ordinary cells and headers on the element-only fast path.
            int type = Number(cell,ControlType);
            if (type == Header || type == HeaderItem) return CellText(cell);
            if (!String.IsNullOrWhiteSpace(Str(cell,Value)) ||
                (false.Equals(Cached(cell,HasValue)) && !String.IsNullOrWhiteSpace(Str(cell,LegacyValue))))
                return CellText(cell, data: true);
            if (Exhausted()) { tablesTruncated = true; return null; }
            if (contentCache == null) {
                contentCache = cellCache.Clone();
                contentCache.TreeScope = Element | Children;
            }
            cell = item.BuildUpdatedCache(contentCache);
            if (!AtCell(cell, r, c)) return "";
            type = Number(cell,ControlType);
            if (type == Header || type == HeaderItem) return CellText(cell);
            return CellText(cell, inspectChildren: true, data: true);
        }

        bool ReadGrid(IUIAutomationElement el, List<string[]> rows, out string[] headers) {
            headers = null;
            var grid = el.GetCurrentPattern(GridPattern) as IUIAutomationGridPattern;
            if (grid == null) return false;
            int height = grid.CurrentRowCount, width = grid.CurrentColumnCount;
            if (height <= 0 || width <= 0) return false;
            int cols = Math.Min(MaxColumns, width);
            if (cols < width) tablesTruncated = true;
            if (cellCache == null) {
                cellCache = Cache(Element, ControlType, Password, Name, LegacyName, HasValue,
                                  Value, LegacyValue, HasGridItem, GridRow, GridColumn);
                cellCache.AutomationElementMode = 0;
            }
            IUIAutomationTablePattern table = null;
            if (Flag(el,HasTable)) {
                try {
                    table = el.GetCurrentPattern(TablePattern) as IUIAutomationTablePattern;
                    var labels = table == null ? null : table.GetCurrentColumnHeaders();
                    if (labels != null && labels.Length > 0) {
                        int n = Math.Min(cols, labels.Length);
                        headers = new string[cols];
                        for (int c = 0; c < n && CanReadCell(); ++c) {
                            var cell = labels.GetElement(c);
                            if (cell != null) headers[c] = CellText(cell.BuildUpdatedCache(cellCache));
                        }
                    }
                } catch (COMException) {}
            }
            for (int r = 0; r < height; ++r) {
                if (MaxCells - cells < cols || Exhausted()) { tablesTruncated = true; break; }
                var row = new string[cols];
                int c = 0;
                for (; c < cols; ++c) {
                    if (!CanReadCell()) break;
                    try {
                        var item = grid.GetItem(r,c);
                        if (item == null) { tablesTruncated = true; continue; }
                        row[c] = GridText(item, r, c);
                        if (row[c] == null) break;
                    } catch (COMException) { tablesTruncated = true; }
                }
                if (c != cols) break; // child visits can exhaust the budget mid-row
                rows.Add(row);
            }
            // Row labels can be separate from Grid.GetItem. Do not guess
            // correspondence for hierarchical header arrays, or duplicate
            // labels when the provider already includes them in column zero.
            if (table != null && rows.Count > 0 && !Exhausted()) {
                try {
                    var labels = table.GetCurrentRowHeaders();
                    int n = labels == null ? 0 : labels.Length;
                    if (n > 0 && (n != height || cols == MaxColumns)) {
                        tablesTruncated = true;
                    } else if (n > 0) {
                        var names = new string[rows.Count];
                        bool separate = false;
                        for (int r = 0; r < rows.Count && CanReadCell(); ++r) {
                            var label = labels.GetElement(r);
                            if (label == null) continue;
                            names[r] = CellText(label.BuildUpdatedCache(cellCache));
                            if (names[r].Length > 0 && names[r] != rows[r][0]) separate = true;
                        }
                        if (separate) {
                            var fields = new string[cols + 1];
                            fields[0] = "Row";
                            if (headers != null) Array.Copy(headers,0,fields,1,cols);
                            headers = fields;
                            for (int r = 0; r < rows.Count; ++r) {
                                var values = new string[cols + 1];
                                values[0] = names[r];
                                Array.Copy(rows[r],0,values,1,cols);
                                rows[r] = values;
                            }
                        }
                    }
                } catch (COMException) { tablesTruncated = true; }
            }
            return rows.Count > 0;
        }

        // Some WinForms tables expose only the legacy row/cell hierarchy.
        // Do not use a row's aggregate LegacyValue: it may contain secure cells.
        bool ReadCachedRows(IUIAutomationElement el, List<string[]> rows, out string[] headers) {
            headers = null;
            var rowNames = new List<string>();
            int dataColumns = 0;
            bool rowHeaders = false;
            var groups = el.GetCachedChildren();
            int n = groups == null ? 0 : groups.Length;
            for (int i = 0; i < n; i++) {
                if (Exhausted() || cells >= MaxCells) { tablesTruncated = true; break; }
                var group = groups.GetElement(i);
                visited++;
                int groupType = Number(group,ControlType);
                if (Flag(group, Password) || groupType == ScrollBar) continue;
                bool columnHeaders = groupType == Header;
                var children = group.GetCachedChildren();
                if (children == null) continue;
                var row = new List<string>();
                var titles = new List<string>();
                bool hasData = false, interrupted = false;
                int m = children.Length;
                for (int j = 0; j < m; j++) {
                    if (row.Count >= MaxColumns) { tablesTruncated = true; break; }
                    if (!CanReadCell()) { interrupted = true; break; }
                    var cell = children.GetElement(j);
                    int type = Number(cell, ControlType);
                    bool readable = type == DataItem || type == Text || type == Hyperlink || type == Edit;
                    if (columnHeaders || type == Header || type == HeaderItem) {
                        if (titles.Count >= MaxColumns) { tablesTruncated = true; break; }
                        if (type == Header || type == HeaderItem || readable) titles.Add(CellText(cell));
                        else {
                            // Preserve unknown/blank column slots, including the corner.
                            titles.Add("");
                            tablesTruncated = true;
                        }
                    } else if (readable) {
                        string value = CellText(cell, type == DataItem, data: true);
                        if (value == null) { interrupted = true; break; }
                        row.Add(value);
                        hasData = true;
                    } else row.Add(null);
                }
                if (interrupted) break;
                // A HeaderItem alongside DataItems is a row heading. Keep the
                // data and its column alignment, never replace the column titles.
                if (hasData) {
                    if (row.Contains(null)) tablesTruncated = true;
                    rows.Add(row.ToArray());
                    dataColumns = Math.Max(dataColumns, row.Count);
                    rowNames.Add(String.Join(" / ", titles.ToArray()));
                    rowHeaders |= titles.Count > 0;
                } else if (titles.Count > 0 && headers == null) headers = titles.ToArray();
            }
            if (rowHeaders && dataColumns < MaxColumns) {
                // Some providers include the top-left corner in column headers.
                if (headers == null || headers.Length <= dataColumns) {
                    var labels = new List<string> { "Row" };
                    if (headers != null) labels.AddRange(headers);
                    headers = labels.ToArray();
                }
                for (int i = 0; i < rowNames.Count; i++) {
                    var values = new List<string> { rowNames[i] };
                    values.AddRange(rows[i]);
                    rows[i] = values.ToArray();
                }
            } else if (rowHeaders) tablesTruncated = true;
            return rows.Count > 0;
        }

        bool Structure(IUIAutomationElement el, int ct, bool cachedTree) {
            int level = Level(Number(el, HeadingLevel), Str(el, AriaRole), Str(el, AriaProperties));
            if (level > 0) {
                string name = Label(el,Name,LegacyName);
                if (name.Length == 0) return false;
                string display = new string('#',level) + " " + Regex.Replace(name, @"[\r\n]+", " ");
                if (!ReplaceBlock(name,display)) AddLine(display);
                headingCount++;
                if (includeLinks && ct == Hyperlink) AddLink(el);
                return true;
            }
            if (ct != DataGrid && ct != Table && !Flag(el,HasGrid) && !Flag(el,HasTable)) return false;
            if (cells >= MaxCells || Exhausted()) { tablesTruncated = true; return true; }
            var rows = new List<string[]>();
            string[] headers = null;
            bool grid = false;
            if (Flag(el,HasGrid) || Flag(el,HasTable)) {
                try { grid = ReadGrid(el, rows, out headers); }
                catch (COMException) { tablesTruncated = true; }
            }
            if (!grid && cachedTree) {
                try { ReadCachedRows(el, rows, out headers); } catch (COMException) { tablesTruncated = true; }
            }
            if (rows.Count == 0) return cells >= MaxCells || limited;
            var data = rows.ToArray();
            if (ColumnCount(headers,data) * rows.Count > MaxCells) tablesTruncated = true;
            string formatted = Markdown(headers,data);
            if (formatted.Length == 0) return false;
            var raw = new List<string>();
            if (headers != null) raw.Add(String.Join("\t", headers));
            foreach (string[] row in rows) raw.Add(String.Join("\t", row));
            string tsv = String.Join("\n",raw.ToArray());
            if (!ReplaceBlock(tsv,formatted) && !ReplaceBlock(tsv.Replace('\t','\n'),formatted)) AddLine(formatted);
            tableCount++;
            return true;
        }

        IUIAutomationCondition StructureCondition() {
            var match = client.CreateOrCondition(client.CreatePropertyCondition(HasGrid,true),
                                                 client.CreatePropertyCondition(HasTable,true));
            match = client.CreateOrCondition(match,client.CreatePropertyCondition(AriaRole,"heading"));
            // Older versions of Windows do not expose HeadingLevel.
            try {
                for (int i = 1; i <= 9; i++)
                    match = client.CreateOrCondition(match,client.CreatePropertyCondition(HeadingLevel,80050+i));
            } catch (COMException) {}
            if (includeLinks) match = client.CreateOrCondition(match, client.CreatePropertyCondition(ControlType,Hyperlink));
            return match;
        }

        public static bool HasBody(string text) {
            // Object replacement characters represent non-text content.
            if (String.IsNullOrEmpty(text)) return false;
            foreach (char c in text) if (c != '\uFFFC' && !Char.IsWhiteSpace(c)) return true;
            return false;
        }

        public static bool IsDocumentAddress(bool hasText, string role, string value) {
            // Chromium stores the location in Value while its TextPattern
            // holds the body, which can be empty during renderer startup.
            return hasText && String.Equals(role,"document",StringComparison.OrdinalIgnoreCase) &&
                Uri.IsWellFormedUriString(value,UriKind.Absolute);
        }

        // Children come from one native cache. A row with only an icon still
        // has a useful Name; defer it until the child contribution is known.
        void Visit(IUIAutomationElement el, int depth, bool rootHasText = false, bool linksOnly = false) {
            if (el == null || Exhausted()) return;
            visited++;
            int ct = Number(el, ControlType);
            if (Flag(el, Password)) return;
            if (!linksOnly && ct == Document && visitedDocs != null) {
                // A frame may appear both under its parent and as a search root.
                int[] id;
                try { id = el.GetRuntimeId(); } catch (COMException) { id = null; }
                if (id != null && id.Length > 0 && !visitedDocs.Add(String.Join(".",id))) return;
            }
            if (!includeChrome && windowScope && (ct == TitleBar || ct == MenuBar || ct == ScrollBar ||
                    ChromeIds.Contains(Str(el, AutomationId)))) return;
            int start = lines.Count;
            List<string> parentPatterns = null;
            bool structured = !linksOnly && Structure(el, ct, true);
            if (linksOnly || structured) {
                if (!includeLinks) return;
                if (!structured && ct == Hyperlink) AddLink(el);
            } else if (ct == Edit || ct == Document) {
                // A document often supplies a URL as Value and its actual
                // content only through TextPattern (also under window chrome).
                string value = "";
                if ((ct == Document && (depth > 0 || visitedDocs != null)) || (depth > 0 && Flag(el,HasText)))
                    value = ReadRange(el);
                if (HasBody(value)) {
                    hasNestedRange = true;
                    if (ct == Document && depth > 0 && ReplaceBlock(value,null)) {
                        value = ""; // Keep this frame's headings in the parent range.
                    } else if (ct == Document) {
                        parentPatterns = patterns;
                        patterns = new List<string> { value };
                    }
                } else if (!rootHasText) {
                    value = Label(el, Value, LegacyValue);
                    if (ct == Document && IsDocumentAddress(Flag(el,HasText),Str(el,AriaRole),value)) {
                        emptyWebDocument = true;
                        value = "";
                    }
                }
                AddLine(value);
            } else if (ct == Text || ct == HeaderItem || ct == Hyperlink) {
                AddLine(Label(el, Name, LegacyName), ct == Text || ct == Hyperlink);
            }
            if (includeLinks && ct == Hyperlink && !structured && !linksOnly) AddLink(el);
            if (depth < 50) {
                var children = el.GetCachedChildren();
                int n = children == null ? 0 : children.Length;
                for (int i = 0; i < n && !Exhausted(); i++)
                    Visit(children.GetElement(i), depth+1, false, linksOnly || structured);
            }
            if (parentPatterns != null) {
                // The first entry reserves the document's original position
                // and its character budget. Merge only its own descendants.
                if (lines.Count > start) {
                    int n = lines.Count - start - 1;
                    lines[start] = Merge(patterns.ToArray(), lines.GetRange(start+1,n).ToArray(),
                                         true, inlineLabels.GetRange(start+1,n).ToArray());
                    inlineLabels.RemoveRange(start+1,n);
                    lines.RemoveRange(start+1,n);
                }
                patterns = parentPatterns;
            }
            if (ct == Document && (rootHasText || lines.Count > start)) hasDocumentText = true;
            if (!linksOnly && !structured && (ct == ListItem || ct == TreeItem || ct == DataItem)) {
                AddLine(RowName(Label(el, Name, LegacyName), lines.Count - start));
            }
        }

        public static string RowName(string name, int contributed) {
            return contributed == 0 ? name : "";
        }
        // TextPattern can join several adjacent inline labels into one
        // line. Only consume a complete match, in order, within one range.
        static int MatchLine(string line, string[] walk, bool[] labels, int first, ref int work) {
            int offset = 0;
            for (int i = first; i < walk.Length; i++) {
                if (labels != null && !labels[i]) { work--; break; }
                string part = (walk[i] ?? "").Trim();
                if (part.Length == 0 || part.Length > line.Length-offset || part[0] != line[offset]) {
                    work--;
                    break;
                }
                work -= part.Length + 1;
                if (work < 0 || String.CompareOrdinal(line,offset,part,0,part.Length) != 0) break;
                offset += part.Length;
                while (offset < line.Length && Char.IsWhiteSpace(line[offset])) offset++;
                if (offset == line.Length) return i+1;
            }
            return first;
        }

        public static string Merge(string[] chunks, string[] walk, bool inline = true, bool[] labels = null) {
            int consumed = 0;
            bool[] covered = inline && chunks.Length == 1 && walk.Length > 1 ? new bool[walk.Length] : null;
            var result = new StringBuilder();
            var seen = new HashSet<string>(StringComparer.Ordinal);
            var ranges = new HashSet<string>(StringComparer.Ordinal);
            foreach (string value in chunks) {
                string s = Clean(value);
                if (s.Length == 0 || !ranges.Add(s)) continue;
                if (result.Length > 0) result.Append('\n');
                result.Append(s);
                // Bound comparisons even on repeated prefixes. Unmatched
                // accessible names stay in the output, including leading ones.
                int work = 2*s.Length + walk.Length;
                foreach (string raw in s.Split('\n')) {
                    string line = raw.Trim();
                    seen.Add(line);
                    if (covered == null || line.Length == 0) continue;
                    for (int j = consumed; j < walk.Length && work > 0; j++) {
                        int end = MatchLine(line,walk,labels,j,ref work);
                        if (end == j) continue;
                        while (j < end) covered[j++] = true;
                        consumed = end;
                        break;
                    }
                }
            }
            for (int i = 0; i < walk.Length; i++) {
                if (covered != null && covered[i]) continue;
                string value = walk[i];
                // Edit controls can contain source code or repeated rows.
                // Deduplicate whole blocks; never trim or collapse their lines.
                string block = Clean(value);
                if (String.IsNullOrWhiteSpace(block) || !ranges.Add(block)) continue;
                if (block.IndexOf('\n') < 0 && seen.Contains(block.Trim())) continue;
                if (result.Length > 0) result.Append('\n');
                result.Append(block);
            }
            return result.ToString();
        }
        static string Clean(string value) {
            return (value ?? "").Replace('\uFFFC',' ').Replace("\r\n","\n").Replace('\r','\n').Trim('\n');
        }
        public static bool NeedsTree(int count, int chars) { return count != 1 || chars < 80; }

        [DllImport("user32.dll", CharSet=CharSet.Unicode)]
        static extern IntPtr FindWindowEx(IntPtr parent, IntPtr after, string cls, string name);
        [DllImport("user32.dll")]
        static extern bool IsWindowVisible(IntPtr hwnd);

        // Windows 11 Notepad exposes its tab body as a native child. Limit
        // discovery to that subtree only when there is one visible editor.
        IUIAutomationElement DocumentRoot(IntPtr hwnd, IUIAutomationElement root, IUIAutomationCacheRequest cache) {
            var host = FindWindowEx(hwnd, IntPtr.Zero, "NotepadTextBox", null);
            if (host == IntPtr.Zero || !IsWindowVisible(host) ||
                FindWindowEx(hwnd, host, "NotepadTextBox", null) != IntPtr.Zero) return root;
            var editor = FindWindowEx(host, IntPtr.Zero, "RichEditD2DPT", null);
            if (editor == IntPtr.Zero || !IsWindowVisible(editor) ||
                FindWindowEx(host, editor, "RichEditD2DPT", null) != IntPtr.Zero) return root;
            try {
                var doc = client.ElementFromHandleBuildCache(editor, cache);
                if (doc != null && Number(doc, ControlType) == Document && !Flag(doc, Password) &&
                    !Flag(doc, Offscreen) && Flag(doc, HasText)) return doc;
            } catch (COMException) {}
            return root;
        }

        Hashtable Extract(IntPtr hwnd) {
            var single = Cache(Element, ControlType, Name, Password, HasText, Offscreen, Bounds);
            var root = client.ElementFromHandleBuildCache(hwnd, single);
            if (root == null) throw new InvalidOperationException("No UIA element for this window.");
            var roots = new List<IUIAutomationElement>();
            if (!includeChrome && !Flag(root, Password)) {
                var condition = client.CreatePropertyCondition(ControlType, Document);
                var docs = DocumentRoot(hwnd,root,single).FindAllBuildCache(Subtree, condition, single);
                int n = docs == null ? 0 : docs.Length;
                for (int i = 0; i < n && !Exhausted(); i++) {
                    var doc = docs.GetElement(i);
                    if (Flag(doc, Offscreen) || Flag(doc, Password)) continue;
                    if (roots.Count >= maxNodes) { omittedDocuments = true; break; }
                    roots.Add(doc);
                    var r = Rect(doc);
                    if (r != null && r[2] >= 80 && r[3] >= 80 && ((long)r[2])*r[3] > bestArea) {
                        bestArea = ((long)r[2])*r[3];
                        bounds = r;
                    }
                }
            }
            int count = roots.Count;
            windowScope = count == 0;
            if (windowScope) roots.Add(root);
            if (count > 1) {
                visitedDocs = new HashSet<string>(StringComparer.Ordinal);
            } else if (!Exhausted()) {
                string body = ReadRange(roots[0], count == 1);
                if (HasBody(body)) patterns.Add(body);
            }
            bool walk = NeedsTree(roots.Count, patterns.Count == 0 ? 0 : patterns[0].Length);
            if (!walk && !Exhausted()) {
                // Query only structured nodes and requested links. A whole
                // subtree fetch would undo the TextPattern fast path.
                var match = StructureCondition();
                var linkCache = Cache(Element,ControlType,Name,LegacyName,Value,LegacyValue,Password,
                                      HasGrid,HasTable,HeadingLevel,AriaRole,AriaProperties);
                var found = roots[0].FindAllBuildCache(Subtree, match, linkCache);
                int n = found == null ? 0 : found.Length;
                for (int i = 0; i < n && !Exhausted(); i++) {
                    var item = found.GetElement(i);
                    visited++;
                    if (Flag(item,Password)) continue;
                    int type = Number(item,ControlType);
                    if (!Structure(item,type,false) && includeLinks && type == Hyperlink) AddLink(item);
                }
            }
            if (walk && !Exhausted()) {
                var tree = Cache(Subtree, Fields);
                for (int i = 0; i < roots.Count; i++) {
                    if (Exhausted()) break;
                    Visit(roots[i].BuildUpdatedCache(tree), 0, patterns.Count > 0);
                }
            }
            string text = Merge(patterns.ToArray(), lines.ToArray(), count == 1,
                                count == 1 && patterns.Count == 1 ? inlineLabels.ToArray() : null);
            int total = text.Length;
            if (total > maxChars) {
                int cut = maxChars;
                if (Char.IsHighSurrogate(text[cut-1])) cut--;
                text = text.Substring(0, cut);
            }
            return new Hashtable {
                {"ok",true}, {"engine","uia3"}, {"method",patterns.Count == 0 && !hasNestedRange ? "uia_tree" : "uia_text_pattern"},
                {"scope", count == 0 ? "window" : "document"}, {"document_count",count},
                {"document_pending",emptyWebDocument && !hasDocumentText && patterns.Count == 0},
                {"has_document_text",hasDocumentText},
                {"document_bounds",bounds}, {"window_title",Str(root, Name)},
                {"elapsed_ms",Math.Round(timer.Elapsed.TotalMilliseconds,1)}, {"nodes_visited",visited},
                {"budget_hit", limited || omittedDocuments || timer.ElapsedMilliseconds >= timeout}, {"char_count",text.Length},
                {"total_chars",rangeTruncated ? Math.Max(total,maxChars+1) : total},
                {"truncated",rangeTruncated || total>text.Length || tablesTruncated}, {"text",text},
                {"table_count",tableCount}, {"heading_count",headingCount}, {"tables_truncated",tablesTruncated},
                {"full_document",count == 1 && patterns.Count == 1 && offscreenRange &&
                    !rangeTruncated && !tablesTruncated && !limited && !omittedDocuments && total == text.Length},
                {"link_count",links.Count}, {"links",links.ToArray()},
                {"link_strategy",!includeLinks ? "none" : walk ? "cached_tree" : "filtered_cache"}
            };
        }

        public static Hashtable Read(long hwnd, int ms, int nodes, int chars, bool chrome, bool withLinks) {
            try { return new NativeText(ms,nodes,chars,chrome,withLinks).Extract(new IntPtr(hwnd)); }
            catch { shared = null; throw; }
        }
        public static bool Ready(long hwnd, int ms) {
            var engine = new NativeText(ms,1,128,false,false);
            var api = engine.client;
            var root = api.ElementFromHandle(new IntPtr(hwnd));
            var condition = api.CreateAndCondition(api.CreatePropertyCondition(ControlType,Document),
                api.CreateAndCondition(api.CreatePropertyCondition(Offscreen,false),
                                       api.CreatePropertyCondition(Enabled,true)));
            var doc = root.FindFirstBuildCache(Subtree,condition,
                engine.Cache(Element,Enabled,Password,HasText,AriaRole,Value,LegacyValue));
            if (doc == null || !Flag(doc,Enabled) || Flag(doc,Password)) return false;
            if (!IsDocumentAddress(Flag(doc,HasText),Str(doc,AriaRole),Label(doc,Value,LegacyValue))) return true;
            return !engine.Exhausted() && HasBody(engine.ReadRange(doc));
        }
    }
}
'@
        return $true
    } catch {
        $script:UiaCompileError = $_.Exception.Message
        return $false
    }
}

function Handle-UiaText($p) {
    $timeoutMs = if ($p.timeout_ms) { [Math]::Max(1,[int]$p.timeout_ms) } else { 8000 }
    $maxChars = if ($p.max_chars) { [Math]::Max(1,[int]$p.max_chars) } else { 30000 }
    $maxNodes = if ($p.max_nodes) { [Math]::Max(1,[int]$p.max_nodes) } else { 3000 }
    $started = [Diagnostics.Stopwatch]::StartNew()
    if (Initialize-NativeUia) {
        try {
            $out = [WinGuiUia.NativeText]::Read([long]$p.hwnd, $timeoutMs, $maxNodes, $maxChars,
                [bool]$p.include_chrome, [bool]$p.include_links)
            return $out
        } catch {
            $reason = $_.Exception.GetBaseException().GetType().Name
        }
    } else { $reason = 'native_compile_failed' }
    $remaining = $timeoutMs - [int]$started.ElapsedMilliseconds
    if ($remaining -le 0) { return @{ ok=$false; error='UIA provider timed out.'; budget_hit=$true } }
    $out = Handle-ManagedUiaText $p $remaining
    $out.engine = 'uia2'
    $out.fallback_reason = $reason
    return $out
}

function Handle-UiaReady($p) {
    if (Initialize-NativeUia) {
        try {
            $ready = [WinGuiUia.NativeText]::Ready([long]$p.hwnd, [int]$p.timeout_ms)
            return @{ ok=$true; ready=$ready }
        } catch {}
    }
    return @{ ok=$false; ready=$false }
}

function Handle-ManagedUiaText($p, [int]$remainingMs) {
    $hwnd = [Int64]$p.hwnd
    $maxChars = if ($p.max_chars) { [int]$p.max_chars } else { 30000 }
    $maxNodes = if ($p.max_nodes) { [int]$p.max_nodes } else { 3000 }
    $timeoutMs = $remainingMs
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
    $searchLimited = $false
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
                    while ($null -ne $child -and ($visited + $queue.Count) -lt 1200 -and
                           $sw.ElapsedMilliseconds -lt ($timeoutMs / 2)) {
                        $queue.Enqueue(@($child, $depth + 1))
                        $child = $script:UiaWalker.GetNextSibling($child)
                    }
                    if ($null -ne $child) { $searchLimited = $true }
                }
            } catch {}
        }
        if ($queue.Count -gt 0) { $searchLimited = $true }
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
    # A capped range may be shorter than maxChars after CRLF normalization.
    $rangeLimit = $maxChars + 2001
    $rangeTruncated = $false

    foreach ($sr in $scanRoots) {
        if ($sr.Current.IsPassword) { continue }
        $tpText = Get-ElTextPattern $sr $rangeLimit
        if ($tpText -and $tpText.Length -ge $rangeLimit) { $rangeTruncated = $true }
        if ($tpText -and $tpText.Trim().Length -gt 0) {
            if ($seenTp.Add($tpText.Trim())) {
                $textPatternChunks.Add($tpText)
            }
        }
    }

    $fullDocument = $false
    if ($docList.Count -eq 1 -and $textPatternChunks.Count -eq 1 -and $sw.ElapsedMilliseconds -lt $timeoutMs) {
        try {
            $pattern = $docList[0].GetCurrentPattern($script:TextPat)
            $visible = $pattern.GetVisibleRanges()
            if ($visible.Length -gt 0) {
                $range = $pattern.DocumentRange
                $fullDocument = $range.CompareEndpoints('Start',$visible[0],'Start') -lt 0 -or
                                $range.CompareEndpoints('End',$visible[-1],'End') -gt 0
            }
        } catch {}
    }
    $needTextWalk = ($textPatternChunks.Count -eq 0 -or $textPatternChunks[0].Length -lt 80 -or $docList.Count -gt 1)
    $needWalk = $needTextWalk
    if ($includeLinks -and -not $needWalk) {
        $cond = [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::ControlTypeProperty, $script:CT_Hyperlink)
        foreach ($sr in $scanRoots) {
            try {
                foreach ($link in $sr.FindAll([System.Windows.Automation.TreeScope]::Subtree, $cond)) {
                    if ($sw.ElapsedMilliseconds -ge $timeoutMs -or $links.Count -ge $maxNodes) {
                        $budgetHit = $true
                        break
                    }
                    if ($link.Current.IsPassword) { continue }
                    $lname = ([string]$link.Current.Name).Trim()
                    $lurl = ([string](Get-ElValue $link)).Trim()
                    if (($lname -or $lurl) -and $seenLinks.Add("$lname||$lurl")) {
                        $links.Add([ordered]@{ text=$lname; url=$lurl })
                    }
                }
            } catch { $needWalk = $true }
        }
    }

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
                if ($pair.Count -eq 5) {
                    if ($walkChunks.Count -eq $pair[2] -and $textPatternChunks.Count -eq $pair[3]) {
                        $walkChunks.Add($pair[4])
                    }
                    continue
                }
                $el = $pair[0]
                $depth = $pair[1]
                $nodesVisited++
                try {
                    if ($el.Current.IsPassword) { continue }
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
                        if ($ct -eq [System.Windows.Automation.ControlType]::Pane) {
                            # The legacy WinForms provider returns Pane even for password edits.
                            # Never accept a generic Pane name as editable text.
                            $className = [string]$el.Current.ClassName
                            $isLabel = $className -match '^WindowsForms\d+\.STATIC\.'
                            $isEdit = $className -match '^WindowsForms\d+\.EDIT\.'
                            if ($isLabel -or ($isEdit -and [WinGuiWorkerAudio.DpiHelper]::IsPlainEdit(
                                    [IntPtr]$el.Current.NativeWindowHandle))) {
                                $nm = ([string]$el.Current.Name).Trim()
                                if ($nm) { $walkChunks.Add($nm) }
                            }
                        } elseif ($ct -eq $script:CT_Edit -or $ct -eq $script:CT_Document) {
                            $etp = Get-ElTextPattern $el $rangeLimit
                            if ($etp -and $etp.Length -ge $rangeLimit) { $rangeTruncated = $true }
                            if ($etp -and $etp.Trim().Length -gt 0) {
                                if ($seenTp.Add($etp.Trim())) { $textPatternChunks.Add($etp) }
                                if (-not $includeLinks -and $ct -eq $script:CT_Edit) { continue }
                            } else {
                                $eval = Get-ElValue $el
                                if ($eval -and $eval.Trim().Length -gt 0) {
                                    $vclean = $eval.Trim([char[]]@(13,10))
                                    if ($seenLines.Add("V:" + $vclean)) { $walkChunks.Add($vclean) }
                                }
                            }
                        } elseif ($ct -eq $script:CT_Text -or $ct -eq $script:CT_Hyperlink -or $ct -eq $script:CT_Header) {
                            $nm = ($el.Current.Name -as [string])
                            if ($nm -and $nm.Trim().Length -gt 0) { $walkChunks.Add($nm.Trim()) }
                        } elseif ($ct -eq $script:CT_ListItem -or $ct -eq $script:CT_TreeItem -or $ct -eq $script:CT_DataItem) {
                            $nm = ($el.Current.Name -as [string])
                            if ($nm -and $nm.Trim().Length -gt 0) {
                                $stack.Push(@($el, $depth, $walkChunks.Count, $textPatternChunks.Count, $nm.Trim()))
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
    $tpJoined = ($textPatternChunks -join "`n").Trim([char[]]@(13,10))
    $merged = New-Object System.Collections.Generic.List[string]
    $unique = New-Object System.Collections.Generic.HashSet[string]
    if ($tpJoined) {
        $method = "uia_text_pattern"
        $merged.Add($tpJoined)
        foreach ($line in $tpJoined -split "\r\n|\r|\n") { [void]$unique.Add($line.Trim()) }
    }
    foreach ($part in $textPatternChunks) { [void]$unique.Add($part.Trim()) }
    foreach ($part in $walkChunks) {
        if ($part.Trim() -and $unique.Add($part.Trim())) { $merged.Add($part.Trim([char[]]@(13,10))) }
    }
    $rawText = $merged -join "`n"

    if ($rawText.Length -gt 0) {
        $rawText = $rawText.Replace([char]0xFFFC, " ")
        $rawText = $rawText -replace "`r`n", "`n"
        $rawText = $rawText -replace "`r", "`n"
        $rawText = $rawText.Trim([char[]]@(13,10))
    }

    $totalChars = $rawText.Length
    $truncated = $rangeTruncated
    if ($totalChars -gt $maxChars) {
        $cut = $maxChars
        if ([char]::IsHighSurrogate($rawText[$cut - 1])) { $cut-- }
        $rawText = $rawText.Substring(0, $cut)
        $truncated = $true
    }
    if ($rangeTruncated) { $totalChars = [Math]::Max($totalChars, $maxChars + 1) }
    $budgetHit = $budgetHit -or $searchLimited -or $sw.ElapsedMilliseconds -ge $timeoutMs

    return [ordered]@{
        ok              = $true
        method          = $method
        scope           = $sourceScope
        document_count  = $docList.Count
        full_document   = ($fullDocument -and $textPatternChunks.Count -eq 1 -and -not $truncated -and -not $budgetHit)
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
    . (Join-Path $PSScriptRoot 'win_notifications.ps1')
    return Invoke-WinNotifications $p 'winrt_headless_worker'
}

function Handle-Volume($p) {
    if (-not $script:AudioReady) {
        return [ordered]@{ ok = $false; error_code = "AUDIO_NOT_READY"; error = "Core Audio COM interop failed to initialize." }
    }
    $op = if ($p.op) { [string]$p.op } else { "get" }
    try {
        if ($op -eq "set") {
            $lvl = if ($null -ne $p.level) { [int]$p.level } else { -1 }
            $mflag = if ($null -eq $p.mute) { -1 } elseif ([bool]$p.mute) { 1 } else { 0 }
            $st = [WinGuiWorkerAudio.MasterVolume]::SetState($lvl, $mflag).Split('|')
        } else {
            $st = [WinGuiWorkerAudio.MasterVolume]::GetState().Split('|')
        }
        return [ordered]@{ ok = $true; volume = [int]$st[0]; muted = ($st[1] -eq "true") }
    } catch {
        return @{ok=$false; error=$_.Exception.Message; hresult=$_.Exception.GetBaseException().HResult}
    }
}

function Initialize-BrowserArgs {
    if ('WinGuiBrowserArgs' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Globalization;

public static class WinGuiBrowserArgs {
    [DllImport("shell32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern IntPtr CommandLineToArgvW(string line, out int count);
    [DllImport("kernel32.dll")]
    static extern IntPtr LocalFree(IntPtr block);

    // Only return a validated integer. Paths, URLs and other command line data stay here.
    public static int Port(string line) {
        if (String.IsNullOrEmpty(line)) return 0;
        int count, port = 0;
        IntPtr argv = CommandLineToArgvW(line, out count);
        if (argv == IntPtr.Zero) return 0;
        try {
            for (int i=1; i<count; ++i) {
                string arg = Marshal.PtrToStringUni(Marshal.ReadIntPtr(argv, i*IntPtr.Size));
                if (arg == "--") break;
                if (arg.StartsWith("--type=", StringComparison.OrdinalIgnoreCase)) return 0;
                int pos = arg.IndexOf('=');
                string key = (pos < 0 ? arg : arg.Substring(0,pos)).ToLowerInvariant();
                string value = pos < 0 ? "" : arg.Substring(pos+1);
                if (key == "--remote-debugging-address" &&
                    value != "127.0.0.1" && !value.Equals("localhost", StringComparison.OrdinalIgnoreCase)) return 0;
                if (key == "--remote-debugging-port" &&
                    (port != 0 || !Int32.TryParse(value, NumberStyles.None, CultureInfo.InvariantCulture, out port)
                     || port <= 0 || port > 65535)) return 0;
            }
            return port;
        } finally { LocalFree(argv); }
    }
}
'@
}

function Get-BrowserPorts($rows) {
    $parents = @{}
    foreach ($proc in $rows) {
        if ($proc.CommandLine -match '(?:^|[\s"])--type=(?:renderer|gpu-process|utility)(?:[\s"]|$)') {
            $parents["$($proc.ParentProcessId):$($proc.Name)"] = $true
        }
    }
    foreach ($proc in $rows) {
        if ($proc.CommandLine -notlike '*--remote-debugging-port=*') { continue }
        # Packaged Electron apps often rename the executable. Match their Chromium child.
        if ($proc.Name -notmatch '^(?:chrome|msedge|chromium|brave|vivaldi|opera|electron|msedgewebview2)\.exe$' -and
            !$parents["$($proc.ProcessId):$($proc.Name)"]) { continue }
        Initialize-BrowserArgs
        $port = [WinGuiBrowserArgs]::Port($proc.CommandLine)
        if ($port) { $port }
    }
}

function Handle-CdpOwner($p) {
    # Requested only for foreground activation. Bind to this exact local listener.
    try {
        $listeners = @(Get-NetTCPConnection -State Listen -LocalAddress '127.0.0.1' -LocalPort ([uint16]$p.port) -ErrorAction Stop)
        if ($listeners.Count -eq 1) {
            $owner = Get-Process -Id $listeners[0].OwningProcess -ErrorAction Stop
            if ($owner.SessionId -eq [Diagnostics.Process]::GetCurrentProcess().SessionId -and
                $owner.ProcessName -in @("chrome","msedge")) {
                return @{ok=$true; browser_pid=$owner.Id; browser=$(if ($owner.ProcessName -eq 'chrome') {'Chrome'} else {'Edge'})}
            }
        }
    } catch {}
    return @{ok=$false}
}

function Handle-CdpPorts {
    $sid = [System.Diagnostics.Process]::GetCurrentProcess().SessionId
    $filter = "SessionId=$sid AND (CommandLine LIKE '%--remote-debugging-port=%' OR CommandLine LIKE '%--type=%')"
    $rows = Get-CimInstance -ClassName Win32_Process -Filter $filter -Property ProcessId,ParentProcessId,Name,CommandLine -ErrorAction Stop
    return @{ok=$true; ports=@(Get-BrowserPorts $rows | Select-Object -Unique -First 32)}
}

function Handle-Brightness($p) {
    $setting = $p.op -eq "set"
    $class = if ($setting) { 'WmiMonitorBrightnessMethods' } else { 'WmiMonitorBrightness' }
    try {
        $panels = @(Get-CimInstance -Namespace root/WMI -ClassName $class -ErrorAction Stop | Where-Object {
            ($null -eq $_.Active -or $_.Active) -and
            (!$p.instance -or ($_.InstanceName -replace '_\d+$','') -eq $p.instance)
        })
    } catch { $panels = @() }
    if (!$panels.Count) {
        return @{ok=$false; error_code='WMI_UNAVAILABLE'; error='No matching WMI brightness panel.'}
    }
    if ($panels.Count -gt 1) {
        return @{ok=$false; error_code='MONITOR_AMBIGUOUS'; error='Specify one monitor_index from list_monitors.'}
    }
    $panel = $panels[0]
    if ($setting) {
        $lvl = [byte]$p.level
        # Some WMI providers return no status even on success. Verify the
        # same physical panel and never issue a second write to confirm it.
        $uncertain = @{ok=$false; error_code='ACTION_UNCERTAIN'; do_not_retry=$true
                       error='Check the current brightness before retrying.'; method='wmi'}
        if (!$panel.InstanceName) { return @{ok=$false; error='Missing WMI brightness panel identity.'} }
        try {
            $res = Invoke-CimMethod -InputObject $panel -MethodName WmiSetBrightness -Arguments @{
                Brightness = $lvl; Timeout = [uint32]1
            } -ErrorAction Stop
            $status = $res.ReturnValue
            if ($null -ne $status -and $(if ($status -is [bool]) { !$status } else { $status -ne 0 })) {
                $uncertain.error = 'WMI brightness write failed. Check the display before retrying.'
                return $uncertain
            }
            foreach ($delay in 0,60,140,280,520) {
                if ($delay) { Start-Sleep -Milliseconds $delay }
                $check = @(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop |
                    Where-Object { $_.InstanceName -eq $panel.InstanceName -and ($null -eq $_.Active -or $_.Active) })
                if ($check.Count -ne 1 -or $null -eq $check[0].CurrentBrightness) { return $uncertain }
                if ($check[0].CurrentBrightness -eq $lvl) {
                    return [ordered]@{ ok=$true; brightness=[int]$check[0].CurrentBrightness; method='wmi' }
                }
            }
        } catch { return $uncertain }
        return $uncertain
    }
    if ($null -eq $panel.CurrentBrightness) { return @{ok=$false; error='WMI brightness unavailable.'} }
    return [ordered]@{ ok = $true; brightness = [int]$panel.CurrentBrightness; levels = @($panel.Level); method = 'wmi' }
}

function Handle-Explorer($p) {
    $shell = $windows = $null
    try {
        $shell = New-Object -ComObject Shell.Application
        $windows = $shell.Windows()
        return Read-ExplorerWindows $p $windows
    } finally {
        Release-ComSafe $windows
        Release-ComSafe $shell
    }
}

function Read-ExplorerWindows($p, $windows) {
    $limit = if ($p.limit) { [Math]::Min(100, [Math]::Max(1, [int]$p.limit)) } else { 20 }
    $items = [Collections.Generic.List[object]]::new()
    $skipped = 0
    $count = [int]$windows.Count
    for ($i = 0; $i -lt $count; $i++) {
        $win = $doc = $folder = $self = $selection = $null
        try {
            $win = $windows.Item($i)
            if (-not $win -or [IO.Path]::GetFileName([string]$win.FullName) -ne "explorer.exe") { continue }
            $doc = $win.Document
            $folder = $doc.Folder
            $self = $folder.Self
            $selection = $doc.SelectedItems()
            $n = [int]$selection.Count
            $paths = [Collections.Generic.List[string]]::new()
            for ($j = 0; $j -lt [Math]::Min($n, $limit); $j++) {
                $sel = $null
                try {
                    $sel = $selection.Item($j)
                    $paths.Add([string]$sel.Path)
                } finally { Release-ComSafe $sel }
            }
            $items.Add([ordered]@{
                hwnd = [long]$win.HWND
                location_url = [string]$win.LocationURL
                path = [string]$self.Path
                selected_count = $n
                selected_items = $paths.ToArray()
                truncated = ($n -gt $paths.Count)
            })
        } catch {
            # A tab may disappear while iterating the collection.
            $skipped++
        } finally {
            Release-ComSafe $selection
            Release-ComSafe $self
            Release-ComSafe $folder
            Release-ComSafe $doc
            Release-ComSafe $win
        }
    }
    return [ordered]@{ ok = $true; count = $items.Count; windows = $items.ToArray(); skipped = $skipped }
}

function Initialize-NativeExcel {
    if ("WinGuiOffice.ExcelWindows" -as [type]) { return }
    Add-Type -Language CSharp -TypeDefinition @"
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
namespace WinGuiOffice {
    public static class ExcelWindows {
        private delegate bool Visitor(IntPtr hwnd, IntPtr data);
        [DllImport("user32.dll")] private static extern bool EnumWindows(Visitor fn, IntPtr data);
        [DllImport("user32.dll")] private static extern bool EnumChildWindows(IntPtr parent, Visitor fn, IntPtr data);
        [DllImport("user32.dll", CharSet=CharSet.Unicode)]
        private static extern int GetClassName(IntPtr hwnd, StringBuilder output, int size);
        [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
        [DllImport("oleacc.dll")] private static extern int AccessibleObjectFromWindow(
            IntPtr hwnd, uint id, ref Guid iid, [MarshalAs(UnmanagedType.IDispatch)] out object value);
        public static uint ProcessId(IntPtr hwnd) {
            uint pid;
            return GetWindowThreadProcessId(hwnd, out pid) == 0 ? 0 : pid;
        }
        static string ClassName(IntPtr hwnd) {
            var s = new StringBuilder(128);
            GetClassName(hwnd, s, s.Capacity);
            return s.ToString();
        }
        // Excel SDI creates one XLMAIN per workbook. EXCEL7, not XLMAIN,
        // supplies OBJID_NATIVEOM. Hidden workbook windows count as well.
        public static List<IntPtr> Panes(HashSet<uint> candidates) {
            var panes = new List<IntPtr>();
            EnumWindows(delegate(IntPtr main, IntPtr unused) {
                if (ClassName(main) != "XLMAIN") return true;
                uint pid = ProcessId(main);
                if (pid == 0) return true;
                try {
                    using (Process process = Process.GetProcessById((int)pid)) {
                        if (!process.ProcessName.Equals("EXCEL", StringComparison.OrdinalIgnoreCase)) return true;
                    }
                } catch { candidates.Add(pid); return true; }
                candidates.Add(pid);
                EnumChildWindows(main, delegate(IntPtr child, IntPtr ignored) {
                    if (ProcessId(child) == pid && ClassName(child) == "EXCEL7") panes.Add(child);
                    return true;
                }, IntPtr.Zero);
                return true;
            }, IntPtr.Zero);
            return panes;
        }
        public static object Window(IntPtr hwnd) {
            Guid iid = new Guid("00020400-0000-0000-C000-000000000046");
            object window;
            if (ClassName(hwnd) == "EXCEL7" &&
                AccessibleObjectFromWindow(hwnd, 0xfffffff0, ref iid, out window) == 0)
                return window;
            return null;
        }
    }
}
"@
}

function Get-NativeExcelApps($seen, $inaccessible) {
    try {
        Initialize-NativeExcel
        $candidates = [Collections.Generic.HashSet[uint32]]::new()
        $panes = [WinGuiOffice.ExcelWindows]::Panes($candidates)
        if ($null -ne $inaccessible) {
            foreach ($candidate in $candidates) {
                if (!$seen.ContainsKey("$candidate")) { $inaccessible["$candidate"] = $true }
            }
        }
        foreach ($hwnd in $panes) {
            $processId = [WinGuiOffice.ExcelWindows]::ProcessId($hwnd)
            if (-not $processId -or $seen.ContainsKey("$processId")) { continue }
            if ($null -ne $inaccessible) { $inaccessible["$processId"] = $true }
            $win = $null
            try {
                $win = [WinGuiOffice.ExcelWindows]::Window($hwnd)
                if ($null -eq $win) { continue }
                $app = $win.Application
                if ($null -eq $app -or
                    [WinGuiOffice.ExcelWindows]::ProcessId([IntPtr]$app.Hwnd) -ne $processId) { continue }
                $seen["$processId"] = $true
                if ($null -ne $inaccessible) { $inaccessible.Remove("$processId") }
                [ordered]@{app=$app; prog_id='Excel.Application'; instance_pid=$processId; is_wps=$false}
            } catch { continue } finally { Release-ComSafe $win }
        }
    } catch {
        # ROT-only enumeration may be incomplete. Never guess where a write should go.
        if ($null -ne $inaccessible) { $inaccessible["unknown"] = $true }
    }
}

function Get-ExcelAppPid($app) {
    try {
        Initialize-NativeExcel
        return [WinGuiOffice.ExcelWindows]::ProcessId([IntPtr]$app.Hwnd)
    } catch { return 0 }
}

function Get-ExcelInstances([string[]]$ProgIds, $inaccessible = $null) {
    $seen = @{}
    foreach ($id in $ProgIds) {
        $active = Get-ActiveOfficeApp @($id)
        if ($null -eq $active) { continue }
        $processId = Get-ExcelAppPid $active.app
        $key = if ($processId) { "$processId" } else { "rcw:" + [Runtime.CompilerServices.RuntimeHelpers]::GetHashCode($active.app) }
        if ($seen.ContainsKey($key)) { continue }
        $seen[$key] = $true
        $active["instance_pid"] = $processId
        if (-not $active.prog_id) { $active["prog_id"] = $id }
        $active
    }
    if ($ProgIds -contains "Excel.Application") { Get-NativeExcelApps $seen $inaccessible }
}

function Get-ExcelCandidates($entry) {
    # Snapshot strings only. A path probe may be the last operation before
    # Excel exits, so do not leave collections alive until the next GC.
    $books = $views = $null
    try {
        $books = $entry.app.Workbooks
        $count = $books.Count
        if ($null -eq $books -or $null -eq $count) { throw "Excel workbooks unavailable" }
        # Avoid an implicit COM enumerator that would keep the workbook alive.
        for ($i = 1; $i -le $count; $i++) {
            if ($books -is [Collections.IList]) { $book = $books[$i-1] }
            else { $book = $books.Item($i) }
            try {
                $name = [string]$book.Name
                $full = Normalize-OfficeFullPath ([string]$book.FullName)
                if (!$name.Trim() -or !$full) { throw "Excel workbook identity unavailable" }
                [ordered]@{ name=$name; full_path=$full; prog_id=$entry.prog_id
                            instance_pid=$entry.instance_pid; protected_view=$false }
            } finally { Release-ComSafe $book }
        }
        if ($books.Count -ne $count) { throw "Excel collection changed" }
        # A protected download can be a better match than a similar editable name.
        $views = $entry.app.ProtectedViewWindows
        if ($null -eq $views -and $entry.is_wps) { return }
        $count = $views.Count
        if ($null -eq $views -or $null -eq $count) { throw "Excel protected windows unavailable" }
        for ($i=1; $i -le [int]$count; $i++) {
            $view = $views.Item($i)
            try {
                $name = [string]$view.SourceName
                if (!$name.Trim()) { throw "Excel protected workbook identity unavailable" }
                $path = [string]$view.SourcePath
                $full = if ($path -and !$name.Contains('\') -and !$name.Contains('/')) {
                    [IO.Path]::Combine($path,$name)
                } else { $name }
                [ordered]@{ name=[IO.Path]::GetFileName($name); full_path=Normalize-OfficeFullPath $full
                            caption=[string]$view.Caption; prog_id=$entry.prog_id
                            instance_pid=$entry.instance_pid; protected_view=$true }
            } finally { Release-ComSafe $view }
        }
        if ($views.Count -ne $count) { throw "Excel protected window collection changed" }
    } finally {
        Release-ComSafe $views
        Release-ComSafe $books
    }
}

function Select-ExcelInstance($p, [string[]]$ProgIds, [string]$Path, [string]$Name) {
    $inaccessible = @{}
    $all = @(Get-ExcelInstances $ProgIds $inaccessible)
    $selected = $null
    $matchesFound = [Collections.Generic.List[object]]::new()
    $exact = [Collections.Generic.List[object]]::new()
    try {
        if ($inaccessible.Count -and !$p.instance_pid -and $p.action -in @('excel_write','excel_format','excel_save')) {
            return @{error_code='OFFICE_TARGET_UNVERIFIED';error='Excel instance unavailable. Use instance_pid from excel_list.'}
        }
        if (!$all.Count) { return $null }
        if (!$Path -and !$Name -and !$p.instance_pid -and $all.Count -gt 1 -and
            $p.action -in @('excel_write','excel_format','excel_save')) {
            return @{error_code='OFFICE_AMBIGUOUS';error='Multiple Excel processes. Choose options.instance_pid from excel_list.'}
        }
        foreach ($entry in $all) {
            if ($p.instance_pid -and $entry.instance_pid -ne $p.instance_pid) { continue }
            if ($null -eq $selected) { $selected = $entry }
            if (-not $Path -and -not $Name) { break }
            try { $candidates = @(Get-ExcelCandidates $entry) } catch {
                $selected = $null
                return @{error_code='OFFICE_TARGET_UNVERIFIED';error='Excel workbook identities unavailable. Refresh excel_list.'}
            }
            foreach ($candidate in $candidates) {
                $full = [string]$candidate.full_path
                $leaf = [string]$candidate.name
                if ($p._matched_full_path -and $full -ne $p._matched_full_path) { continue }
                $hit = @{entry=$entry; name=$leaf; full_path=$full; protected_view=$candidate.protected_view}
                if ($Path) {
                    if ($full -eq $Path) { $exact.Add($hit) }
                } elseif ($leaf -eq $Name -or $full -eq $Name) {
                    $exact.Add($hit)
                } elseif ($leaf.IndexOf($Name,[StringComparison]::OrdinalIgnoreCase) -ge 0 -or
                          $full.IndexOf($Name,[StringComparison]::OrdinalIgnoreCase) -ge 0 -or
                          ([string]$candidate.caption).IndexOf($Name,[StringComparison]::OrdinalIgnoreCase) -ge 0) {
                    $matchesFound.Add($hit)
                }
            }
        }
        if ($exact.Count) { $matchesFound = $exact }
        if ($matchesFound.Count -gt 1) {
            $selected = $null
            return @{error_code="OFFICE_AMBIGUOUS"; error="Multiple workbooks match. Use excel_list and specify a full name and options.instance_pid."}
        }
        if ($matchesFound.Count) {
            if ($matchesFound[0].protected_view) {
                $selected = $null
                return @{error_code="OFFICE_PROTECTED_VIEW";protected_view=$true;error="The selected workbook is in Protected View."}
            }
            $selected = $matchesFound[0].entry
            $selected["matched_name"] = $matchesFound[0].name
            $selected["matched_full_path"] = $matchesFound[0].full_path
        } elseif ($p._matched_full_path) {
            $selected = $null
            return @{error_code="OFFICE_ATTACHMENT_LOST"; error="The matched workbook closed. Refresh excel_list."}
        } elseif ($Name -and !$Path -and $null -ne $selected) {
            $selected = $null
            return @{error_code="OFFICE_DOC_NOT_FOUND";error="No open workbook matched. Refresh excel_list."}
        }
        return $selected
    } finally {
        foreach ($entry in $all) {
            if (-not [object]::ReferenceEquals($entry, $selected)) { Release-ComSafe $entry.app }
        }
    }
}

function Get-OfficeWorkerElevation {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    try {
        $principal = [Security.Principal.WindowsPrincipal]::new($identity)
        return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    } finally { $identity.Dispose() }
}

function Handle-OfficePathState($p) {
    # Inspect live COM instances only. Do not launch Office or open any file.
    switch ([string]$p.suite) {
        'excel'      { $ids = @("Excel.Application", "Ket.Application", "ET.Application"); $member = 'Workbooks' }
        'word'       { $ids = @("Word.Application", "KWps.Application", "WPS.Application"); $member = 'Documents' }
        'powerpoint' { $ids = @("PowerPoint.Application", "KWpp.Application", "WPP.Application"); $member = 'Presentations' }
        default      { throw "Unsupported suite" }
    }
    $docs = [Collections.Generic.List[object]]::new()
    $excelPids = [Collections.Generic.List[object]]::new()
    $attached = $protected = $false
    $inaccessible = @{}
    $instances = if ($p.suite -eq 'excel') { Get-ExcelInstances $ids $inaccessible } else {
        foreach ($id in $ids) { Get-ActiveOfficeApp @($id) }
    }
    foreach ($active in $instances) {
        if ($null -eq $active) { continue }
        $id = $active.prog_id
        $app = $active.app
        $collection = $null
        try {
            $attached = $true
            if ($p.suite -eq 'excel') {
                try { $candidates = @(Get-ExcelCandidates $active) } catch {
                    $missing = if ($active.instance_pid) { [string]$active.instance_pid } else { "unknown" }
                    $inaccessible[$missing] = $true
                    continue
                }
                $excelPids.Add([ordered]@{instance_pid=$active.instance_pid; prog_id=$id})
                foreach ($candidate in $candidates) {
                    if ($candidate.protected_view -and $candidate.full_path -eq $p.file_path) { $protected = $true }
                    $docs.Add($candidate)
                }
                continue
            }
            $collection = $app.$member
            if ($null -eq $collection) { throw "Office collection unavailable" }
            $count = [int]$collection.Count
            for ($i = 1; $i -le $count; $i++) {
                $doc = $null
                try {
                    $doc = $collection.Item($i)
                    $docs.Add([ordered]@{name=[string]$doc.Name; full_path = Normalize-OfficeFullPath ([string]$doc.FullName)
                                        prog_id = $id; instance_pid = $active.instance_pid})
                } finally { Release-ComSafe $doc }
            }
            if (Find-OfficeProtectedViewMatch $app "" ([string]$p.file_path) $true) { $protected = $true }
        } finally {
            Release-ComSafe $collection
            Release-ComSafe $app
        }
    }
    $closing = @()
    if ($p.suite -eq 'excel' -and $script:ClosingExcel.Count) {
        $now = [DateTime]::UtcNow.Ticks
        $script:ClosingExcel = @($script:ClosingExcel | Where-Object { $_.expires -gt $now })
        $closing = $script:ClosingExcel
    }
    return [ordered]@{
        ok=$true; attached=$attached; documents=$docs.ToArray(); instances=$excelPids.ToArray()
        protected_view=$protected; worker_elevated=Get-OfficeWorkerElevation
        inaccessible_instances=@($inaccessible.Keys); closing_excel=$closing
    }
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

function Get-ShortcutTarget($p) {
    $shell = $link = $null
    try {
        $shell = New-Object -ComObject WScript.Shell
        $link = $shell.CreateShortcut([string]$p.path)
        return [ordered]@{ ok = $true; target = [string]$link.TargetPath }
    } finally {
        Release-ComSafe $link
        Release-ComSafe $shell
    }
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
    if ($null -ne $Obj -and [System.Runtime.InteropServices.Marshal]::IsComObject($Obj)) {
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

function Find-OfficeProtectedViewMatch($app, [string]$FilterText, [string]$ResolvedPath, [bool]$ExactPath = $false) {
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
                if ($src.Contains('\') -or $src.Contains('/')) { $src } else { [IO.Path]::Combine($srcPath, $src) }
            } else { $src }
            $normSrc = Normalize-OfficeFullPath $fullSrc

            if ($normTarget) {
                if ($normSrc -and $normSrc.Equals($normTarget, [StringComparison]::OrdinalIgnoreCase)) {
                    return [ordered]@{ caption = $cap; source = $src; full_source = $fullSrc }
                }
                if (-not $ExactPath -and -not $srcPath -and $src -and $targetLeaf -and $src.Equals($targetLeaf, [StringComparison]::OrdinalIgnoreCase)) {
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
    # Both callers fetch an already sliced range. A scalar can represent
    # one cell, never an unread remainder of a multi-cell rectangle.
    if ($rawVal -is [System.Array]) {
        if ($rawVal.Rank -ne 2 -or $rawVal.GetLength(0) -lt $maxRows -or $rawVal.GetLength(1) -lt $maxCols) {
            throw "Incomplete Excel range matrix."
        }
    } elseif ($maxRows -gt 1 -or $maxCols -gt 1) {
        throw "Missing Excel range matrix."
    }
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

    $excelInstances = [Collections.Generic.List[object]]::new()
    foreach ($exAct in @(Get-ExcelInstances $excelPids)) {
        if ($p.instance_pid -and $exAct.instance_pid -ne $p.instance_pid) { Release-ComSafe $exAct.app; continue }
        $excelInstances.Add([ordered]@{ instance_pid=$exAct.instance_pid; prog_id=$exAct.prog_id })
        $exRunning = $true
        $app = $exAct.app
        try {
            foreach ($wb in $app.Workbooks) {
                $sheets = New-Object System.Collections.Generic.List[string]
                try { foreach ($sh in $wb.Worksheets) { $sheets.Add([string]$sh.Name) } } catch {}
                $activeSh = ""
                try { $activeSh = [string]$wb.ActiveSheet.Name } catch {}
                $excelDocs.Add([ordered]@{
                    instance_pid = $exAct.instance_pid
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
                    $pvItems.Add([ordered]@{ app = "excel"; instance_pid = $exAct.instance_pid; caption = [string]$pvw.Caption; source = [string]$pvw.SourceName })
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
        excel_instances = $excelInstances.ToArray()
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

function Office-AttachmentLost {
    return [ordered]@{
        ok = $false
        error_code = "OFFICE_ATTACHMENT_LOST"
        error = "Cannot verify the live document in this Office instance. Retry when Office is ready, or save and close the document before reading the disk copy."
    }
}

function Acquire-ExcelWorkbook($p, [bool]$ReadOnlyOpen) {
    $progIds = @("Excel.Application", "Ket.Application", "ET.Application")
    if ($ReadOnlyOpen -and $p._active_prog_id -in $progIds) { $progIds = @([string]$p._active_prog_id) }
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

    $act = Select-ExcelInstance $p $progIds $resolvedPath $wbFilter
    if ($act.error_code) { $act["ok"]=$false; return $act }
    if ($p.instance_pid -and $null -eq $act) {
        if ($p._attach_only) { return Office-AttachmentLost }
        return @{ ok=$false; error_code="OFFICE_DOC_NOT_FOUND"; error="No matching Excel instance. Refresh excel_list." }
    }
    $launchedApp = $false
    $openedDoc = $false
    $app = $null
    if ($null -ne $act) {
        $app = $act.app
    } elseif ($p._attach_only) {
        return Office-AttachmentLost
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
                $pvMatch = Find-OfficeProtectedViewMatch $app "" $resolvedPath $ReadOnlyOpen
                if ($null -ne $pvMatch) {
                    if ($launchedApp) { try { $app.Quit() } catch {} }
                    Release-ComSafe $app
                    return [ordered]@{ ok = $false; protected_view = $true; error_code = "OFFICE_PROTECTED_VIEW"; error = "Excel workbook '$($pvMatch.caption)' is currently open in Protected View (read-only sandbox). Click 'Enable Editing' in Excel first." }
                }
                if ($p._attach_only) {
                    Release-ComSafe $app
                    return Office-AttachmentLost
                }
                # Excel COM forbids two same-filename workbooks inside one Excel.Application instance:
                # open the requested path in a clean isolated instance so we never collide with or mutate the other file.
                if ($p.instance_pid) {
                    Release-ComSafe $app
                    return @{ok=$false;error_code="OFFICE_DOC_NOT_FOUND";error="The file is not open in the requested Excel instance."}
                }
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
                    if ($act.matched_name -and ([string]$cand.Name) -eq $act.matched_name -and
                        (Normalize-OfficeFullPath ([string]$cand.FullName)) -eq $act.matched_full_path) {
                        $wb = $cand; break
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
                $activePV = $null
                try { $activePV = $app.ActiveProtectedViewWindow } catch {}
                if ($null -ne $activePV) {
                    Release-ComSafe $activePV
                    Release-ComSafe $app
                    return @{ok=$false;protected_view=$true;error_code="OFFICE_PROTECTED_VIEW";error="Active workbook is in Protected View."}
                }
                try { $wb = $app.ActiveWorkbook } catch {}
                if ($null -eq $wb -and !$ReadOnlyOpen) {
                    Release-ComSafe $app
                    return @{ok=$false;error_code="OFFICE_TARGET_UNVERIFIED";error="No active workbook. Specify a name from excel_list."}
                }
                if ($null -eq $wb) { $wb = $app.Workbooks.Item(1) }
            }
        }
    } catch {
        if ($launchedApp -and $null -ne $app) { try { $app.Quit() } catch {} }
        Release-ComSafe $app
        throw
    }
    # An isolated, on-demand copy has a different process. A temporary
    # instance that is about to close is not an addressable follow-up target.
    $actualPid = $null
    if (!$launchedApp) { $actualPid = $act.instance_pid }
    elseif ($visible) { $actualPid = Get-ExcelAppPid $app }
    return [ordered]@{ ok = $true; app = $app; wb = $wb; instance_pid = $actualPid; launched_app = $launchedApp; opened_doc = $openedDoc; is_wps = $avail.is_wps }
}

function Resolve-ExcelSheet($wb, $sheetSpec, [bool]$CreateIfMissing, $knownNames = $null) {
    if ($null -eq $sheetSpec -or ([string]$sheetSpec).Trim() -eq "") {
        $sh = $wb.ActiveSheet
        if ($null -eq $sh) { $sh = $wb.Worksheets.Item(1) }
        return $sh
    }
    $idx = 0
    $sName = [string]$sheetSpec
    $mode = ""
    if ($sName -match '\A(name|index):') {
        $mode = $Matches[1]
        $sName = $sName.Substring($mode.Length + 1)
        if ($sName -notmatch '\A[0-9]+\z') {
            return @{ok=$false; error_code='INVALID_PARAMS'; error='Expected name:<digits> or index:<digits>.'}
        }
        if ($mode -eq 'name' -and $sName.Length -gt 31) {
            return @{ok=$false; error_code='INVALID_PARAMS'; error='Worksheet names cannot exceed 31 characters.'}
        }
    }
    $numeric = $mode -ne "name" -and $sName -match '\A[0-9]+\z' -and
        [int]::TryParse($sName, [ref]$idx) -and $idx -ge 1
    if ($numeric) { $count = $wb.Worksheets.Count }
    $byIndex = $numeric -and $idx -le $count
    if ($mode -eq "index") {
        if (!$byIndex) {
            return @{ok=$false; error_code='INVALID_PARAMS'; error='Worksheet index out of range.'}
        }
        return $wb.Worksheets.Item($idx)
    }
    $position = 0
    $same = $null
    foreach ($cand in $wb.Worksheets) {
        $position++
        $name = [string]$cand.Name
        if ($numeric -and [string]::IsNullOrWhiteSpace($name)) {
            return @{ok=$false; error_code='OFFICE_TARGET_UNVERIFIED'; error='Could not read all worksheet names.'}
        }
        if ($null -ne $knownNames -and $knownNames.Count -lt 17) { $knownNames.Add($name) }
        if ($name.Equals($sName, [StringComparison]::OrdinalIgnoreCase)) {
            if (!$numeric) { return $cand }
            if ($byIndex -and $position -ne $idx) {
                Release-ComSafe $cand
                $message = 'Sheet "{0}" is ambiguous. For the sheet named "{0}" pass sheet="name:{0}". For position {1} pass sheet="index:{1}".' -f $sName,$idx
                return @{ok=$false; error_code='OFFICE_AMBIGUOUS'; error=$message}
            }
            $same = $cand
        }
    }
    if ($numeric -and (!$count -or $position -ne $count -or $count -ne $wb.Worksheets.Count)) {
        return @{ok=$false; error_code='OFFICE_TARGET_UNVERIFIED'; error='Could not check all worksheets.'}
    }
    if ($null -ne $same) { return $same }
    if ($byIndex) { return $wb.Worksheets.Item($idx) }
    if ($CreateIfMissing) {
        # A failed rename after Add leaves a new blank tab in an open workbook.
        if ($sName.Length -gt 31 -or $sName -match '[\\/:?*\[\]]' -or
            $sName.StartsWith("'") -or $sName.EndsWith("'") -or $sName -ieq 'History') {
            return @{ok=$false; error_code='INVALID_PARAMS'; error='Invalid Excel worksheet name.'}
        }
        $tabs = $last = $null
        try {
            # Charts share the name space but do not count towards worksheet positions.
            $tabs = $wb.Sheets
            $checked = 0
            foreach ($tab in $tabs) {
                try {
                    $tabName = [string]$tab.Name
                    if (!$tabName) { break }
                    if ($tabName.Equals($sName, [StringComparison]::OrdinalIgnoreCase)) {
                        return @{ok=$false; error_code='INVALID_PARAMS'; error='Another tab already uses that name.'}
                    }
                    $checked++
                } finally { Release-ComSafe $tab }
            }
            if (!$checked -or $checked -ne $tabs.Count) {
                return @{ok=$false; error_code='OFFICE_TARGET_UNVERIFIED'; error='Could not check all tab names.'}
            }
            $last = $wb.Worksheets.Item($wb.Worksheets.Count)
            $newSh = $wb.Worksheets.Add([System.Type]::Missing, $last)
            $newSh.Name = $sName
            return $newSh
        } finally {
            Release-ComSafe $last
            Release-ComSafe $tabs
        }
    }
    return $null
}

function Excel-SheetMissing($knownNames = @()) {
    $names = @()
    foreach ($name in $knownNames) {
        if ($names.Count -ge 16 -or $name.Length -gt 64 -or [string]::IsNullOrWhiteSpace($name)) { break }
        $names += $name
    }
    $message = 'Worksheet not found. Check the sheet name or 1-based index. Use excel_write with options.create_sheet=true only if creation was requested.'
    if ($names -match '^[0-9]+$') {
        $message += ' For numeric sheet names pass name:<digits>.'
    }
    return @{ok=$false; error_code='WORKSHEET_NOT_FOUND'; sheets=$names
             sheets_truncated=($names.Count -lt $knownNames.Count); error=$message}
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

function Get-OfficeWriteBlock($doc) {
    # Read-only Office documents can accept changes in memory, even with Save disabled.
    $flag = $null
    try { $flag = $doc.ReadOnly } catch {}
    if ($flag -is [bool] -or $flag -is [int] -or $flag -is [long] -or $flag -is [int16]) {
        if ([int64]$flag -eq 0) { return }
        if ([int64]$flag -in @(-1, 1)) {
            return @{ok=$false; read_only=$true; error_code='OFFICE_READ_ONLY'; error='The document is read-only. No changes made.'}
        }
    }
    return @{ok=$false; error_code='OFFICE_TARGET_UNVERIFIED'; error='Cannot confirm that the document is writable. No changes made.'}
}

function Get-EmptyExcelIdentity($app) {
    # A hidden instance can outlive Quit by several seconds. Identify only our
    # empty instance, never an arbitrary Excel process with a recycled PID.
    $books = $views = $proc = $null
    try {
        $isVisible = $app.Visible
        if ($isVisible -isnot [bool] -or $isVisible) { return }
        $books = $app.Workbooks
        $views = $app.ProtectedViewWindows
        if ($null -eq $books -or $null -eq $views -or $books.Count -ne 0 -or $views.Count -ne 0) { return }
        $processId = Get-ExcelAppPid $app
        if ($processId -le 0) { return }
        $proc = [Diagnostics.Process]::GetProcessById($processId)
        if ($proc.ProcessName -ne 'EXCEL') { return }
        return @{pid=$processId; created=$proc.StartTime.ToFileTimeUtc()}
    } catch { return } finally {
        if ($null -ne $proc) { $proc.Dispose() }
        Release-ComSafe $views
        Release-ComSafe $books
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
        $closing = $null
        if ($opened -and $null -ne $doc) {
            try {
                if ($ctx.Contains("wb")) {
                    $doc.Close($false)
                    if ($launched -and !$ctx.is_wps) { $closing = Get-EmptyExcelIdentity $app }
                }
                elseif ($ctx.Contains("doc")) { Close-WordDocSafe $doc }
                elseif ($ctx.Contains("pres")) { $doc.Close() }
            } catch {}
        }
        if ($launched -and $null -ne $app) {
            if ($ctx.Contains("doc")) { Quit-WordAppSafe $app }
            else {
                try {
                    $app.Quit()
                    if ($closing) {
                        $closing.expires = [DateTime]::UtcNow.AddSeconds(15).Ticks
                        $script:ClosingExcel = @($script:ClosingExcel | Select-Object -Last 7) + @($closing)
                    }
                } catch {}
            }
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
    if ($null -eq $sliceRng) { throw "Excel slice unavailable." }
    if ($valueMode -eq "formatted") {
        $rowsOut = New-Object System.Collections.Generic.List[object]
        $cells = $sliceRng.Cells
        try {
            for ($r = 1; $r -le $sliceR; $r++) {
                $rowList = New-Object System.Collections.Generic.List[object]
                for ($c = 1; $c -le $sliceC; $c++) {
                    $cell = $cells.Item($r, $c)
                    try {
                        $cellTxt = $cell.Text
                        if ($null -eq $cellTxt) { throw "Formatted Excel value unavailable." }
                        $rowList.Add([string]$cellTxt)
                    } finally { Release-ComSafe $cell }
                }
                $rowsOut.Add($rowList.ToArray())
            }
        } finally { Release-ComSafe $cells }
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

function Limit-OfficeString([string]$Value, [int]$Cap = 2048, $Report = $null) {
    if ($Value.Length -le $Cap) { return $Value }
    if ($null -ne $Report) { $Report["metadata_truncated"]=$true }
    if ($Cap -gt 0 -and [char]::IsHighSurrogate($Value[$Cap - 1])) { $Cap-- }
    return $Value.Substring(0,$Cap)
}

function Add-ExcelMetadata($p, $out, $ctx, $sh, $rng, $colBlocks = $null) {
    if ($ctx.instance_pid) { $out["instance_pid"] = $ctx.instance_pid }
    # Use the same clipped blocks for returned values, coordinates and metadata.
    $cols = [Collections.Generic.List[int]]::new()
    if ($out.visible_only) {
        if ($out.rows -gt 0) {
            foreach ($block in $colBlocks) {
                for ($k=0; $k -lt $block.count; $k++) { $cols.Add([int]$block.start + $k) }
            }
        }
        $out["column_numbers"] = $cols.ToArray()
    }
    if ($p.include_merged -or $p.include_comments) {
        $rows = [Collections.Generic.List[int]]::new()
        if ($out.rows -gt 0 -and $out.cols -gt 0) {
            if ($out.visible_only) {
                foreach ($r in $out.row_numbers) { $rows.Add([int]$r) }
            } else {
                $row0=[int]$rng.Row; $col0=[int]$rng.Column
                for ($k=0; $k -lt $out.rows; $k++) { $rows.Add($row0 + $k) }
                for ($k=0; $k -lt $out.cols; $k++) { $cols.Add($col0 + $k) }
            }
        }
        if ($p.include_merged) {
            $merged = [Collections.Generic.List[object]]::new()
            $seen = @{}
            $visited = 0
            $hasMerges = $true
            try {
                $flag = $rng.MergeCells
                if ($flag -is [bool] -and -not $flag) { $hasMerges = $false }
            } catch {}
            if ($hasMerges) {
                :scan foreach ($r in $rows) {
                    foreach ($c in $cols) {
                        if (++$visited -gt 4096 -or $merged.Count -ge 200) {
                            $out["metadata_truncated"] = $true
                            break scan
                        }
                        $area = $cell = $null
                        try {
                            $cell = $sh.Cells.Item($r,$c)
                            if (-not $cell.MergeCells) { continue }
                            $area = $cell.MergeArea
                            $address = Get-ExcelRangeAddress $area
                            if ($address -and -not $seen.ContainsKey($address)) {
                                $seen[$address]=$true
                                $merged.Add([ordered]@{ address=$address; rows=[int]$area.Rows.Count; cols=[int]$area.Columns.Count })
                            }
                        } catch { $out["metadata_truncated"] = $true } finally {
                            Release-ComSafe $area
                            Release-ComSafe $cell
                        }
                    }
                }
            }
            $out["merged_cells"] = $merged.ToArray()
        }
        if ($p.include_comments) {
            $comments = [Collections.Generic.List[object]]::new()
            $visited = 0
            $seen = @{}
            foreach ($kind in @('Comments','CommentsThreaded')) {
                try { $items = $sh.$kind } catch { continue }
                if ($null -eq $items) { continue }
                try {
                    $itemCount = $items.Count
                    if ($null -eq $itemCount -or $itemCount -lt 0) { throw "Excel comment count unavailable." }
                    for ($i=1; $i -le $itemCount; $i++) {
                        if (++$visited -gt 4000 -or $comments.Count -ge 100) {
                            $out["metadata_truncated"] = $true
                            break
                        }
                        $note = $parent = $null
                        try {
                            if ($items -is [Collections.IList]) { $note = $items[$i-1] }
                            else { $note = $items.Item($i) }
                            $parent = $note.Parent
                            $noteRow = [int]$parent.Row
                            $noteCol = [int]$parent.Column
                            if ($noteRow -lt 1 -or $noteCol -lt 1) { throw "Excel comment location unavailable." }
                            if (-not ($rows.Contains($noteRow) -and $cols.Contains($noteCol))) { continue }
                            $address = Get-ExcelRangeAddress $parent
                            $text = [string]$note.Text()
                            if ($text.Length -gt 2048) { $out["metadata_truncated"] = $true }
                            $text = Limit-OfficeString $text
                            if ($seen.ContainsKey("$address|$text")) { continue }
                            $seen["$address|$text"] = $true
                            $author = if ($kind -eq "Comments") { [string]$note.Author } else { [string]$note.Author.Name }
                            $comments.Add([ordered]@{ address=$address; author=Limit-OfficeString $author 256 $out; text=$text })
                        } catch { $out["metadata_truncated"] = $true } finally {
                            Release-ComSafe $parent
                            Release-ComSafe $note
                        }
                    }
                } catch { $out["metadata_truncated"] = $true } finally { Release-ComSafe $items }
            }
            $out["comments"]=$comments.ToArray()
        }
    }
    foreach ($kind in @('tables','pivot_tables')) {
        if ($kind -eq 'tables' -and -not $p.include_tables) { continue }
        if ($kind -eq 'pivot_tables' -and -not $p.include_pivots) { continue }
        $result = [Collections.Generic.List[object]]::new()
        try {
            if ($kind -eq 'tables') { $items = $sh.ListObjects } else { $items = $sh.PivotTables() }
            foreach ($entry in $items) {
                if ($result.Count -ge 100) { $out["metadata_truncated"] = $true; break }
                if ($kind -eq 'tables') { $area = $entry.Range } else { $area = $entry.TableRange2 }
                $result.Add([ordered]@{ name=[string]$entry.Name; address=Get-ExcelRangeAddress $area
                                        rows=[int]$area.Rows.Count; cols=[int]$area.Columns.Count })
            }
        } catch { $out["metadata_truncated"]=$true }
        $out[$kind] = $result.ToArray()
    }
}

function Add-VisibleExcelAreas($visible, $blocks, [bool]$byRow, [int]$limit) {
    $areas = $visible.Areas
    try {
        $count = [int]$areas.Count
        if ($count -lt 1) { throw "No Excel areas returned for a visible range." }
        for ($i = 1; $i -le [Math]::Min($limit, $count); $i++) {
            if ($areas -is [Collections.IList]) { $area = $areas[$i-1] }
            else { $area = $areas.Item($i) }
            try {
                if ($byRow) { $start = [int]$area.Row; $size = [int]$area.Rows.Count }
                else { $start = [int]$area.Column; $size = [int]$area.Columns.Count }
                if ($start -lt 1 -or $size -lt 1) { throw "Invalid visible Excel area." }
                $blocks.Add(@{ start = $start; count = $size })
            } finally { Release-ComSafe $area }
        }
        return $count -gt $limit
    } finally { Release-ComSafe $areas }
}

function Handle-Excel($action, $p) {
    if ($null -ne $p._expected_elevated -and (Get-OfficeWorkerElevation) -ne $p._expected_elevated) {
        return @{ok=$false;error_code='OFFICE_TARGET_UNVERIFIED';error='Excel worker privilege changed. Refresh excel_list.'}
    }
    if ($action -eq "excel_list") {
        $st = Get-OfficeStatus $p
        return [ordered]@{
            ok             = $true
            available      = ($null -ne $st.installed.excel)
            prog_id        = $st.installed.excel
            instances      = $st.excel_instances
            workbooks      = $st.excel
            count          = $st.excel.Count
            protected_view = @($st.protected_view | Where-Object { $_.app -eq "excel" })
        }
    }
    $isRead = ($action -eq "excel_read")
    $sh = $rng = $sliceRng = $blkRng = $visCol = $visRow = $null
    $keepOpen = [bool]$p.visible
    $ctx = $null
    try {
        $ctx = Acquire-ExcelWorkbook $p $isRead
        if (-not $ctx.ok) { return $ctx }
        $wb = $ctx.wb
        $app = $ctx.app
        if (-not $isRead) {
            $blocked = Get-OfficeWriteBlock $wb
            if ($blocked) { return $blocked }
        }

        if ($action -in @("excel_read", "excel_write", "excel_format")) {
            # Reuse the lookup, keeping just one extra name to detect truncation.
            $knownNames = [Collections.Generic.List[string]]::new()
            $create = ($action -eq "excel_write" -and [bool]$p.create_sheet)
            $sh = Resolve-ExcelSheet $wb $p.sheet $create $knownNames
            if ($sh -is [hashtable] -and $sh.error_code) { return $sh }
            if ($null -eq $sh) { return Excel-SheetMissing $knownNames }
        }

        if ($action -eq "excel_read") {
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
            if ($totalR -lt 1 -or $totalC -lt 1) { throw "Excel range dimensions unavailable." }
            $sourceAddr = Get-ExcelRangeAddress $rng

            if (-not $visibleOnly) {
                $rowOffset = [Math]::Max(0, $startRow - 1)
                if ($rowOffset -ge $totalR) {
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
                    Add-ExcelMetadata $p $emptyOut $ctx $sh $rng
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
                # Empty cells can have notes and belong to a merged range.
                $keepSingleNull = [bool]($p.include_merged -or $p.include_comments)
                $valMat = Read-ExcelSliceMatrix $sliceRng $sliceR $sliceC $valueMode $keepSingleNull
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
                    $fMat = Read-ExcelSliceFormulas $sliceRng $sliceR $sliceC $keepSingleNull
                    $out["formulas"] = $fMat.data
                }
                Add-ExcelMetadata $p $out $ctx $sh $sliceRng
                return $out
            }

            # visible_only = True: find a guaranteed-visible column & row probe first so hidden Row 1 / Col 1 NEVER lose data!
            $baseRow = [int]$rng.Row
            $baseCol = [int]$rng.Column
            if ($baseRow -lt 1 -or $baseCol -lt 1) { throw "Excel range origin unavailable." }
            $probeCol = 0
            $scanCols = [Math]::Min($totalC, 256)
            for ($ci = 1; $ci -le $scanCols; $ci++) {
                $cHid = $rng.Columns.Item($ci).Hidden
                if ($null -eq $cHid) { throw "Excel column visibility unavailable." }
                if (-not $cHid) {
                    $probeCol = $baseCol + $ci - 1
                    break
                }
            }
            if ($probeCol -eq 0 -and $totalC -gt 256) {
                $firstVisArea = $null
                try {
                    $firstVisArea = $rng.SpecialCells(12).Areas.Item(1)
                    $probeCol = [int]$firstVisArea.Column
                    if ($probeCol -lt $baseCol) { throw "Excel visible column unavailable." }
                } catch {
                    if ($rng.EntireColumn.Hidden -ne $true -and $rng.EntireRow.Hidden -ne $true) { throw }
                } finally { Release-ComSafe $firstVisArea }
            }

            $rowBlocks = New-Object System.Collections.Generic.List[object]
            $rowAreasTrunc = $false
            if ($probeCol -gt 0) {
                if ($totalR -eq 1) {
                    # Guard: never call SpecialCells(12) on a 1-cell range (Excel expands 1-cell SpecialCells to entire sheet!)
                    $rHid = $rng.Rows.Item(1).Hidden
                    if ($null -eq $rHid) { throw "Excel row visibility unavailable." }
                    if (-not $rHid) { $rowBlocks.Add([ordered]@{ start = $baseRow; count = 1 }) }
                } elseif ($totalR -gt 1 -and $rng.EntireRow.Hidden -ne $true) {
                    try {
                        $visCol = $sh.Cells.Item($baseRow, $probeCol).Resize($totalR, 1).SpecialCells(12)  # xlCellTypeVisible = 12
                        $rowAreasTrunc = Add-VisibleExcelAreas $visCol $rowBlocks $true 2000
                    } finally { Release-ComSafe $visCol }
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
                        $colAreasTrunc = Add-VisibleExcelAreas $visRow $colBlocksAll $false 500
                    } finally { Release-ComSafe $visRow }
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
                            for ($c = 0; $c -lt $cTake; $c++) {
                                $chunkRows[$r].Add($bValMat.data[$r][$c])
                            }
                        }
                        if ($incForm) {
                            $bFormMat = Read-ExcelSliceFormulas $blkRng $takeR $cTake $true
                            for ($r = 0; $r -lt $takeR; $r++) {
                                for ($c = 0; $c -lt $cTake; $c++) {
                                    $chunkForms[$r].Add($bFormMat.data[$r][$c])
                                }
                            }
                        }
                        Release-ComSafe $blkRng
                        $blkRng = $null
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
            $colTrunc = $colAreasTrunc -or ($rowsOut.Count -gt 0 -and $takenCols -lt $totalVisCols)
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
            Add-ExcelMetadata $p $visOut $ctx $sh $rng $colBlocks
            return $visOut
        }

        if ($action -eq "excel_write") {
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
        if ($isRead) {
            Release-ComSafe $blkRng
            Release-ComSafe $sliceRng
            Release-ComSafe $rng
            Release-ComSafe $sh
        }
        Cleanup-OfficeSession $ctx $keepOpen
    }
}

function Acquire-WordDocument($p, [bool]$ReadOnlyOpen) {
    $progIds = @("Word.Application", "KWps.Application", "WPS.Application")
    if (($ReadOnlyOpen -or $p._attach_only) -and $p._active_prog_id -in $progIds) { $progIds = @([string]$p._active_prog_id) }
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
    } elseif ($p._attach_only) {
        return Office-AttachmentLost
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
                $pvMatch = Find-OfficeProtectedViewMatch $app "" $resolvedPath $ReadOnlyOpen
                if ($null -ne $pvMatch) {
                    if ($launchedApp) { Quit-WordAppSafe $app }
                    Release-ComSafe $app
                    return [ordered]@{ ok = $false; protected_view = $true; error_code = "OFFICE_PROTECTED_VIEW"; error = "Word document '$($pvMatch.caption)' is currently open in Protected View. Click 'Enable Editing' in Word first." }
                }
                if ($p._attach_only) {
                    Release-ComSafe $app
                    return Office-AttachmentLost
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

function Get-WordRevisionCount($changes) {
    if ($null -ne $changes) {
        $size = $changes.Count
        if ($size -is [int] -and $size -ge 0) { return $size }
    }
    throw "Word revisions unavailable."
}

function Get-WordFinalText($Range, [bool]$CheckRevisions = $true, [bool]$CheckFields = $true, $Report = $null) {
    # Range.Text can include both deleted and inserted text, depending on Word's
    # view. Read the surviving intervals without changing the view or the file.
    $mode = $changes = $part = $null
    try {
        if ($CheckFields) {
            $mode = $Range.TextRetrievalMode
            if ($null -ne $mode -and $mode.IncludeFieldCodes) { $mode.IncludeFieldCodes = $false }
        }
        if ($null -eq $Range) { throw "Word range unavailable." }
        if (!$CheckRevisions) { return Clean-WordText ([string]$Range.Text) }
        $changes = $Range.Revisions
        $count = Get-WordRevisionCount $changes
        if (!$count) { return Clean-WordText ([string]$Range.Text) }

        $start = $Range.Start
        $end = $Range.End
        if ($start -isnot [int] -or $end -isnot [int] -or $end -lt $start) { throw "Invalid Word range." }
        $seen = 0
        $cuts = foreach ($change in $changes) {
            $span = $null
            try {
                $seen++
                $kind = $change.Type
                if ($kind -isnot [int]) { throw "Word revision type unavailable." }
                # Deletion, moved-from, cell deletion or conflicting deletion.
                if ($kind -notin @(2, 14, 17, 21)) { continue }
                $span = $change.Range
                $left = $span.Start
                $right = $span.End
                if ($left -isnot [int] -or $right -isnot [int] -or $right -lt $left) {
                    throw "Word revision range unavailable."
                }
                $a = [Math]::Max($start, $left)
                $b = [Math]::Min($end, $right)
                if ($b -gt $a) { @{start=$a; end=$b} }
            } finally { Release-ComSafe $span; Release-ComSafe $change }
        }
        if ($seen -ne $count) { throw "Word revisions changed while reading." }
        if (!$cuts) { return Clean-WordText ([string]$Range.Text) }
        $part = $Range.Duplicate
        if ($null -eq $part) { throw "Word range unavailable." }
        $text = [Text.StringBuilder]::new()
        $hasSurvivor = $false
        foreach ($cut in @($cuts | Sort-Object { $_.start })) {
            if ($start -lt $cut.start) {
                $hasSurvivor = $true
                $part.SetRange($start, $cut.start)
                [void]$text.Append([string]$part.Text)
            }
            $start = [Math]::Max($start, [int]$cut.end)
        }
        if ($start -lt $end) {
            $hasSurvivor = $true
            $part.SetRange($start, $end)
            [void]$text.Append([string]$part.Text)
        }
        if ($null -ne $Report -and !$hasSurvivor) { $Report.deleted = $true }
        return Clean-WordText $text.ToString()
    } finally {
        Release-ComSafe $part
        Release-ComSafe $changes
        Release-ComSafe $mode
    }
}

function Add-WordShapes($out, $items, $shapes, [int]$depth = 0) {
    if ($depth -ge 6) { $out["metadata_truncated"]=$true; return }
    foreach ($shape in $items) {
        if (++$shapes.visited -gt 500 -or $shapes.list.Count -ge 100) { $out["metadata_truncated"]=$true; break }
        try {
            if ($shape.Type -eq 6) { Add-WordShapes $out $shape.GroupItems $shapes ($depth+1); continue }
            if (-not $shape.TextFrame.HasText) { continue }
            $text = Get-WordFinalText $shape.TextFrame.TextRange
            if (-not $text) { continue }
            if ($text.Length -gt 2048) { $out["metadata_truncated"] = $true }
            $shapes.list.Add([ordered]@{ name=Limit-OfficeString $shape.Name 256 $out; text=Limit-OfficeString $text })
        } catch { $out["metadata_truncated"]=$true }
    }
}

function Add-WordMetadata($p, $out, $doc) {
    if ($p.include_headers_footers) {
        foreach ($kind in @("headers","footers")) {
            $items = [Collections.Generic.List[object]]::new()
            $section = 0
            try {
                :sections foreach ($part in $doc.Sections) {
                    if (++$section -gt 100) { $out["metadata_truncated"]=$true; break }
                    foreach ($area in $part.$kind) {
                        if (-not $area.Exists) { continue }
                        $text = Get-WordFinalText $area.Range
                        if (-not $text) { continue }
                        if ($items.Count -ge 100) { $out["metadata_truncated"]=$true; break sections }
                        if ($text.Length -gt 2048) { $out["metadata_truncated"]=$true }
                        $type = switch ([int]$area.Index) { 2 {"first"} 3 {"even"} default {"default"} }
                        $items.Add([ordered]@{section=$section; kind=$type; text=Limit-OfficeString $text})
                    }
                }
            } catch { $out["metadata_truncated"] = $true }
            $out[$kind]=$items.ToArray()
        }
    }
    foreach ($key in @('comments','revisions','hyperlinks')) {
        $flag="include_$key"
        if (-not $p.$flag) { continue }
        $items=[Collections.Generic.List[object]]::new()
        try {
            foreach ($item in $doc.$key) {
                if ($items.Count -ge 100) { $out["metadata_truncated"]=$true; break }
                try {
                    if ($key -eq 'revisions') {
                        $text = Clean-WordText ([string]$item.Range.Text)
                    } else {
                        $coverage = @{}
                        $text = Get-WordFinalText $item.Range -Report $coverage
                        if ($key -eq 'hyperlinks' -and $coverage.deleted) { continue }
                    }
                    if ($text.Length -gt 2048) { $out["metadata_truncated"]=$true }
                    $record = [ordered]@{text=Limit-OfficeString $text}
                    if ($key -eq 'hyperlinks') {
                        $record["address"]=Limit-OfficeString $item.Address 2048 $out
                        $record["sub_address"]=Limit-OfficeString $item.SubAddress 2048 $out
                    } else {
                        $record["author"]=Limit-OfficeString $item.Author 256 $out
                        if ($key -eq 'revisions') {
                            $record["type"] = switch ([int]$item.Type) {
                                1 {"insert"} 2 {"delete"} 14 {"move_from"} 15 {"move_to"}
                                default { "revision_$([int]$item.Type)" }
                            }
                        }
                    }
                    $items.Add($record)
                } catch { $out["metadata_truncated"] = $true }
            }
        } catch { $out["metadata_truncated"] = $true }
        $out[$key]=$items.ToArray()
    }
    if ($p.include_shapes) {
        $shapes = @{visited=0;list=[Collections.Generic.List[object]]::new()}
        try { Add-WordShapes $out $doc.Shapes $shapes } catch { $out["metadata_truncated"]=$true }
        $out["shapes"]=$shapes.list.ToArray()
    }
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
        if (-not $isRead) {
            $blocked = Get-OfficeWriteBlock $doc
            if ($blocked) { return $blocked }
        }

        if ($action -eq "word_read") {
            $maxParas = if ($p.max_paragraphs) { [int]$p.max_paragraphs } else { 300 }
            $maxChars = if ($p.max_chars) { [int]$p.max_chars } else { 30000 }
            $startPara = if ($p.start_paragraph) { [int]$p.start_paragraph } else { 1 }
            $incTables = if ($null -ne $p.include_tables) { [bool]$p.include_tables } else { $true }

            $parasOut = New-Object System.Collections.Generic.List[object]
            $charCount = 0
            $truncated = $false
            $nextStartPara = $null
            $cutPara = $null
            $utf32 = [Text.Encoding]::UTF32
            $tableRanges = [Collections.Generic.List[object]]::new()
            $rangesKnown = $true
            $totalParas = [int]$doc.Paragraphs.Count
            $docChanges = $doc.Revisions
            try {
                $hasChanges = if ($null -eq $docChanges -and $ctx.is_wps) { $true }
                              else { (Get-WordRevisionCount $docChanges) -gt 0 }
            } finally { Release-ComSafe $docChanges }
            $hasFields = $true
            $docFields = $null
            try {
                $docFields = $doc.Fields
                if ($null -ne $docFields) {
                    $fieldCount = $docFields.Count
                    if ($fieldCount -is [int] -and $fieldCount -eq 0) { $hasFields = $false }
                }
            } catch {} finally { Release-ComSafe $docFields }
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
                    try {
                        $membership = $para.Range.Information(12)  # wdWithInTable
                        if ($null -eq $membership) { $rangesKnown = $false }
                        $inTbl = [bool]$membership
                    } catch { $rangesKnown = $false }
                    if ($inTbl) {
                        # Coalesce skipped indices on this page without another COM traversal.
                        if ($tableRanges.Count -and $tableRanges[-1][1] + 1 -eq $i) {
                            $tableRanges[-1][1] = $i
                        } elseif ($tableRanges.Count -le 20) {
                            $tableRanges.Add(@($i, $i))
                        }
                        if ($atBudget) { $postCapSkips++ }
                        continue
                    }
                }
                $txt = Get-WordFinalText $para.Range $hasChanges $hasFields
                if ($txt.Length -eq 0) {
                    if ($atBudget) { $postCapSkips++ }
                    continue
                }
                # Match the OpenXML code-point count. Leave the next whole paragraph for the next page.
                $chars = $utf32.GetByteCount($txt) -shr 2
                if ($atBudget -or ($parasOut.Count -gt 0 -and $charCount + $chars -gt $maxChars)) {
                    $truncated = $true
                    $nextStartPara = $i
                    break
                }
                $styleName = ""
                try { $styleName = [string]$para.Style.NameLocal } catch {}
                # Language-independent WdOutlineLevel: 1..9 = Heading 1..9, 10 = wdOutlineLevelBodyText
                $outlineLvl = 10
                try { $outlineLvl = [int]$para.OutlineLevel } catch {}
                if ($chars -gt $maxChars) {
                    $cutPara = $i
                    $fullChars = $chars
                    # Bound the conversion to at most two UTF-16 units per requested character.
                    $prefix = $txt.Substring(0, [Math]::Min($txt.Length, 2 * $maxChars))
                    $txt = $utf32.GetString($utf32.GetBytes($prefix), 0, 4 * $maxChars)
                    $chars = $maxChars
                    $truncated = $true
                }
                $charCount += $chars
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
                            try { $cellTxt = Get-WordFinalText $cell.Range $hasChanges $hasFields } catch { $tblTrunc = $true; continue }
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
            if ($rangesKnown -and $tableRanges.Count -and $tableRanges.Count -le 20) {
                $wdOut["table_paragraph_ranges"] = $tableRanges.ToArray()
            }
            if ($null -ne $nextStartPara) {
                $wdOut["next_start_paragraph"] = $nextStartPara
            }
            if ($null -ne $cutPara) {
                $wdOut["truncated_paragraph"] = $cutPara
                $wdOut["paragraph_chars"] = $fullChars
                $wdOut["retry_hint"] = if ($fullChars -le 200000) {
                    "Read start_paragraph=$cutPara with max_chars=$fullChars (200000 is the maximum)."
                } else {
                    "This paragraph exceeds the 200000-character limit. Only its prefix is available."
                }
            }
            Add-WordMetadata $p $wdOut $doc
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
    if (($ReadOnlyOpen -or $p._attach_only) -and $p._active_prog_id -in $progIds) { $progIds = @([string]$p._active_prog_id) }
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
    } elseif ($p._attach_only) {
        return Office-AttachmentLost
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
                $pvMatch = Find-OfficeProtectedViewMatch $app "" $resolvedPath $ReadOnlyOpen
                if ($null -ne $pvMatch) {
                    if ($launchedApp) { try { $app.Quit() } catch {} }
                    Release-ComSafe $app
                    return [ordered]@{ ok = $false; protected_view = $true; error_code = "OFFICE_PROTECTED_VIEW"; error = "PowerPoint presentation '$($pvMatch.caption)' is currently open in Protected View. Click 'Enable Editing' first." }
                }
                if ($p._attach_only) {
                    Release-ComSafe $app
                    return Office-AttachmentLost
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

function Get-PptNotesShape($slide, [bool]$ForWrite = $false) {
    try {
        $notesShapes = $slide.NotesPage.Shapes
        foreach ($sh in $notesShapes) {
            try {
                if ($sh.Type -eq 14 -and $sh.PlaceholderFormat.Type -eq 2) { return $sh }  # msoPlaceholder=14, ppPlaceholderBody=2
            } catch {}
        }
        if (!$ForWrite -and $notesShapes.Count -ge 2) {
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

function Get-PptBodyPriority($shape) {
    if (!$shape.HasTextFrame) { return 0 }
    if ($shape.Type -ne 14) { return 1 }  # ordinary text shape
    # Only text/content placeholders may serve as body. Exclude footers,
    # dates, slide numbers and titles even if they precede the body.
    if ($shape.PlaceholderFormat.Type -in @(2, 4, 6, 7, 17)) { return 2 }
    return 0
}

function Resolve-PptTextTarget($slide, $p) {
    $shapes = $slide.Shapes
    $which = [string]$p.target
    $name = [string]$p.shape_name
    $shape = $null
    $mismatch = @{ok=$false; error_code='OFFICE_TARGET_MISMATCH'; error='The shape selectors identify different targets.'}
    $missing = @{ok=$false; error_code='SHAPE_NOT_FOUND'; error='No matching text shape on this slide.'}
    if ($which -eq 'notes') {
        if ($name -or $null -ne $p.shape_index) { return $mismatch }
        $shape = Get-PptNotesShape $slide $true
        $label = 'notes'
    } elseif ($null -ne $p.shape_index) {
        $index = [int]$p.shape_index
        if ($index -lt 1 -or $index -gt $shapes.Count) {
            return @{ok=$false; error_code='SHAPE_OUT_OF_RANGE'; error="shape_index $index out of range on this slide."}
        }
        $shape = $shapes.Item($index)
        if ($name -and !([string]$shape.Name).Equals($name, [StringComparison]::OrdinalIgnoreCase)) { return $mismatch }
        $label = "shape_$index"
    } elseif ($name) {
        foreach ($candidate in $shapes) {
            if (!([string]$candidate.Name).Equals($name, [StringComparison]::OrdinalIgnoreCase)) { continue }
            if ($null -ne $shape) {
                return @{ok=$false; error_code='OFFICE_AMBIGUOUS'; error='Multiple shapes match. Specify shape_index.'}
            }
            $shape = $candidate
        }
        $label = $name
    } elseif ($which -eq 'title') {
        if ($shapes.HasTitle -ne 0) { $shape = $shapes.Title }
        $label = 'title'
    } else {
        $titleId = if ($shapes.HasTitle -ne 0) { $shapes.Title.Id }
        foreach ($candidate in $shapes) {
            if ($candidate.Id -eq $titleId) { continue }
            $priority = Get-PptBodyPriority $candidate
            if ($priority -eq 2) { $shape = $candidate; break }
            if ($priority -eq 1 -and $null -eq $shape) { $shape = $candidate }
        }
        $label = [string]$shape.Name
    }
    if ($null -eq $shape -or !$shape.HasTextFrame) { return $missing }
    if (($name -or $null -ne $p.shape_index) -and $which) {
        $title = if ($shapes.HasTitle -ne 0) { $shapes.Title }
        if ($null -eq $shape.Id -or ($null -ne $title -and $null -eq $title.Id)) { return $mismatch }
        $isTitle = $null -ne $title -and $shape.Id -eq $title.Id
        if (($which -eq "title") -ne $isTitle) { return $mismatch }
        if ($which -eq "body" -and !(Get-PptBodyPriority $shape)) { return $mismatch }
    }
    return @{ok=$true; shape=$shape; label=$label}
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
    $writeStarted = $false
    $keepOpen = [bool]$p.visible
    $ctx = $null
    try {
        $ctx = Acquire-PptPresentation $p $isRead
        if (-not $ctx.ok) { return $ctx }
        $pres = $ctx.pres
        if (-not $isRead) {
            $blocked = Get-OfficeWriteBlock $pres
            if ($blocked) { return $blocked }
        }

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
            $all = $p.find_text -and !$p.target -and !$p.shape_name -and $null -eq $p.shape_index
            if (!$all) {
                $selection = Resolve-PptTextTarget $slide $p
                if (!$selection.ok) { return $selection }
            }
            if ($p.find_text) {
                $ft = [string]$p.find_text
                $rt = [string]$p.replace_text
                $repCnt = 0
                $targets = if ($all) { $slide.Shapes } else { $selection.shape }
                foreach ($sh in $targets) {
                    if (!$sh.HasTextFrame -or !$sh.TextFrame.HasText) { continue }
                    $range = $sh.TextFrame.TextRange
                    $cur = [string]$range.Text
                    if ($cur.Contains($ft)) {
                        $writeStarted = $true
                        $range.Text = $cur.Replace($ft, $rt)
                        $repCnt++
                    }
                }
                $updated = "replaced_in_${repCnt}_shapes"
            } else {
                $writeStarted = $true
                $selection.shape.TextFrame.TextRange.Text = [string]$p.text
                $updated = $selection.label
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
            $writeStarted = $true
            $newSlide = $pres.Slides.Add($posIdx, $layout)
            try {
                foreach ($field in @('title','body','notes')) {
                    if (!$p.$field) { continue }
                    $selected = Resolve-PptTextTarget $newSlide @{target=$field}
                    if (!$selected.ok) { throw "No target for $field." }
                    $selected.shape.TextFrame.TextRange.Text = [string]$p.$field
                }
            } catch {
                # The new slide is the only object this operation can undo.
                # Never address a pre-existing slide by position during rollback.
                try { $newSlide.Delete() } catch {
                    return @{ok=$false; error_code='OFFICE_PARTIAL_WRITE'; do_not_retry=$true
                             error="Could not set $field or confirm removal of the new slide. Check the presentation."}
                }
                return @{ok=$false; error_code='PPT_CONTENT_NOT_APPLIED'
                         error="Could not set $field. The new slide was removed. Check the layout."}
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
            $writeStarted = $true
            Save-OfficeDoc $ctx.app $pres "ppt" ([string]$p.save_as)
            return [ordered]@{ ok = $true; presentation = [string]$pres.Name; full_path = [string]$pres.FullName; saved = ([int]$pres.Saved -ne 0) }
        }
        return [ordered]@{ ok = $false; error = "Unknown PowerPoint action: $action" }
    } catch {
        $failure = Format-OfficeComError $_ "PowerPoint"
        if ($writeStarted) {
            $failure["do_not_retry"] = $true
            $failure["error"] = "An edit may already have been applied. Check the presentation before further changes."
        }
        return $failure
    } finally {
        Cleanup-OfficeSession $ctx $keepOpen
    }
}

function Read-OutlookPreview($item,[int]$MaxChars) {
    $preview=[ordered]@{
        entry_id=[string]$item.EntryID
        subject=Limit-OfficeString $item.Subject 512
        sender=$null
    }
    $restricted = [Collections.Generic.List[string]]::new()
    try { $preview["store_id"]=[string]$item.Parent.StoreID } catch {}
    try { $preview["sender"]=Limit-OfficeString $item.SenderName 256 } catch { $restricted.Add("sender") }
    if ($MaxChars -gt 0) {
        try {
            $body=[string]$item.Body
            $preview["body_preview"]=Limit-OfficeString $body $MaxChars
            $preview["truncated"]=($body.Length -gt $MaxChars)
        } catch { $restricted.Add("body_preview") }
    }
    if ($restricted.Count) { $preview["unavailable_fields"]=$restricted.ToArray() }
    return $preview
}

function Handle-Outlook($action, $p) {
    # Attach only. No logon, no display, no property writes, no attachment access.
    $active=Get-ActiveOfficeApp @("Outlook.Application")
    if ($null -eq $active) {
        return @{ok=$false;running=$false;error_code="OFFICE_NOT_RUNNING";error="Classic Outlook is not running or unavailable."}
    }
    $app=$active.app
    $items=$folder=$session=$view=$null
    try {
        $list = $action -eq "outlook_list"
        $limit = if ($list) { [Math]::Min(50,[Math]::Max(1,[int]$p.limit)) } else { 1 }
        $maxChars=[Math]::Min(5000,[Math]::Max(0,[int]$p.max_chars))
        $source = if ($p.source) { [string]$p.source } elseif ($list -or $p.entry_id) { "inbox" } else { "current" }
        $messages = [Collections.Generic.List[object]]::new()
        $more=$false
        if ($source -eq "current") {
            $view=$app.ActiveInspector()
            if ($null -ne $view) {
                $item=$view.CurrentItem
            } else {
                $view=$app.ActiveExplorer()
                $item=$null
                if ($null -ne $view -and $view.Selection.Count -ge 1) { $item=$view.Selection.Item(1) }
            }
            if ($null -ne $item -and [int]$item.Class -eq 43) { $messages.Add((Read-OutlookPreview $item $maxChars)) }
        } elseif ($source -eq "inbox") {
            $session=$app.Session
            $folder=$session.GetDefaultFolder(6)
            if ($list) {
                $items=$folder.Items
                $null=$items.Sort("[ReceivedTime]",$true)
                $total=[int]$items.Count
                $scan=[Math]::Min(250,$total)
                for ($i=1;$i -le $scan;$i++) {
                    $item=$items.Item($i)
                    if ($null -eq $item -or [int]$item.Class -ne 43) { continue }
                    $messages.Add((Read-OutlookPreview $item $maxChars))
                    if ($messages.Count -ge $limit) { break }
                }
                $more=([Math]::Min($i,$scan) -lt $total)
            } elseif ($p.entry_id) {
                try {
                    $store=[string]$folder.StoreID
                    if ($p.store_id -and $p.store_id -ne $store) { throw "Wrong store" }
                    $item=$session.GetItemFromID([string]$p.entry_id,$store)
                    if ($item.Class -eq 43 -and $item.Parent.EntryID -eq $folder.EntryID -and
                        $item.Parent.StoreID -eq $store) {
                        $messages.Add((Read-OutlookPreview $item $maxChars))
                    }
                } catch { return @{ok=$false;error_code="OFFICE_DOC_NOT_FOUND";error="Refresh outlook_list and use its entry_id."} }
            }
        } else { throw "Invalid source. Use current or inbox." }
        if ($list) {
            return [ordered]@{ok=$true;source=$source;count=$messages.Count;messages=$messages.ToArray();truncated=$more}
        }
        if (-not $messages.Count) {
            return @{ok=$false;error_code="OFFICE_DOC_NOT_FOUND";error="No matching mail. Open a message or use outlook_list with source=inbox."}
        }
        $result=$messages[0]
        $result["ok"]=$true
        $result["source"]=$source
        return $result
    } catch { return Format-OfficeComError $_ "Outlook" }
    finally {
        foreach ($obj in @($items,$view,$folder,$session,$app)) { Release-ComSafe $obj }
    }
}

function Handle-Office($p) {
    $act = if ($p.action) { ([string]$p.action).Trim().ToLowerInvariant() } else { "status" }
    $out = $null
    if ($act -eq "status" -or $act -eq "list") { $out = Get-OfficeStatus $p }
    elseif ($act.StartsWith("excel_")) { $out = Handle-Excel $act $p }
    elseif ($act -in @("outlook_list","outlook_read")) { $out = Handle-Outlook $act $p }
    elseif ($act.StartsWith("word_"))  { $out = Handle-Word  $act $p }
    elseif ($act.StartsWith("ppt_"))   { $out = Handle-Ppt   $act $p }
    else { return [ordered]@{ ok = $false; error = "Unsupported office action: $act" } }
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
        $op = $null
        $result = $null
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
                "uia_ready"     { Handle-UiaReady $params }
                "notifications" { Handle-Notifications $params }
                "volume"        { Handle-Volume $params }
                "cdp_owner"     { Handle-CdpOwner $params }
                "cdp_ports"     { Handle-CdpPorts }
                "brightness"    { Handle-Brightness $params }
                "processes"     { Handle-Processes $params }
                "start_apps"    { Handle-StartApps }
                "shortcut_target" { Get-ShortcutTarget $params }
                "explorer_windows" { Handle-Explorer $params }
                "office_path_state" { Handle-OfficePathState $params }
                "office"        { Handle-Office $params }
                default         { [ordered]@{ ok = $false; error = "Unknown worker op: $op" } }
            }
            $resp = [ordered]@{ id = $reqId; result = $result }
        } catch {
            $resp = [ordered]@{ id = $reqId; result = [ordered]@{ ok = $false; error = $_.Exception.Message } }
        }
        $message = $resp | ConvertTo-Json -Depth 12 -Compress
        if ($op -eq 'office' -or ($op -eq 'office_path_state' -and ($null -eq $result -or $result.attached))) {
            # Release temporary COM wrappers before the next blocking ReadLine.
            try {
                [GC]::Collect()
                [GC]::WaitForPendingFinalizers()
                [GC]::Collect()
                [GC]::WaitForPendingFinalizers()
                [Runtime.InteropServices.Marshal]::CleanupUnusedObjectsInCurrentContext()
            } catch {}
        }
        $script:Writer.WriteLine($message)
        $script:Writer.Flush()
    }
} finally {
    if ($null -ne $script:TcpClient) {
        try { $script:TcpClient.Close() } catch {}
    }
}
}
