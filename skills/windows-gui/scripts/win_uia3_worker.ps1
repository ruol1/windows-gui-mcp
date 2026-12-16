# Windows PowerShell 5.1. The caller starts one private MTA process with anonymous stdio pipes.
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -Language CSharp -ReferencedAssemblies System.dll,System.Core.dll,System.Web.Extensions.dll -TypeDefinition @'
using System.Collections.Concurrent;
using System.Threading;
using System.Security.Cryptography;
using System.Web.Script.Serialization;
using Map = System.Collections.Generic.Dictionary<string, object>;
using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;

namespace WinGuiSidecar {
    [ComImport, Guid("e22ad333-b25f-460c-83d0-0581107395c9")]
    internal class CUIAutomation8 { }

    [ComImport, Guid("352ffba8-0973-437c-a61f-f64cafd81df9"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IUIAutomationCondition { }

    [ComImport, Guid("34723aff-0c9d-49d0-9896-7ab52df8cd8a"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IUIAutomation2 {
        int CompareElements(IUIAutomationElement a, IUIAutomationElement b); void Slot01(); void Slot02();
        IUIAutomationElement ElementFromHandle(IntPtr hwnd);
        IUIAutomationElement ElementFromPoint(Point point); IUIAutomationElement GetFocusedElement(); void Slot06();
        IUIAutomationElement ElementFromHandleBuildCache(IntPtr hwnd, IUIAutomationCacheRequest cache);
        void Slot08(); void Slot09(); void Slot10(); IUIAutomationTreeWalker ControlViewWalker { get; } void Slot12(); void Slot13(); void Slot14();
        IUIAutomationCondition ControlViewCondition { get; }
        IUIAutomationCondition ContentViewCondition { get; }
        IUIAutomationCacheRequest CreateCacheRequest();
        IUIAutomationCondition CreateTrueCondition();
        void Slot19();
        IUIAutomationCondition CreatePropertyCondition(int property, [MarshalAs(UnmanagedType.Struct)] object value);
        IUIAutomationCondition CreatePropertyConditionEx(int property, [MarshalAs(UnmanagedType.Struct)] object value, int flags);
        IUIAutomationCondition CreateAndCondition(IUIAutomationCondition left, IUIAutomationCondition right);
        void Slot23(); void Slot24();
        IUIAutomationCondition CreateOrCondition(IUIAutomationCondition left, IUIAutomationCondition right);
        void Slot26(); void Slot27(); void Slot28(); void Slot29(); void Slot30(); void Slot31();
        void AddPropertyChangedEventHandler(IUIAutomationElement root, int scope, IUIAutomationCacheRequest cache,
            IPropertySink sink, [MarshalAs(UnmanagedType.SafeArray, SafeArraySubType = VarEnum.VT_I4)] int[] properties);
        void RemovePropertyChangedEventHandler(IUIAutomationElement root, IPropertySink sink);
        void AddStructureChangedEventHandler(IUIAutomationElement root, int scope, IUIAutomationCacheRequest cache, IStructureSink sink);
        void RemoveStructureChangedEventHandler(IUIAutomationElement root, IStructureSink sink);
        void Slot36(); void Slot37();
        void RemoveAllEventHandlers(); void Slot39(); void Slot40(); void Slot41(); void Slot42(); void Slot43();
        void Slot44(); void Slot45(); void Slot46(); void Slot47(); void Slot48(); void Slot49();
        void Slot50(); void Slot51(); void Slot52(); void Slot53(); void Slot54(); int AutoSetFocus { get; set; }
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
        void SetFocus();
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

    [StructLayout(LayoutKind.Sequential)]
    struct Point { public int X, Y; }
    [ComImport, Guid("4042c624-389c-4afc-a630-9df854a541fc"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IUIAutomationTreeWalker {
        IUIAutomationElement GetParentElement(IUIAutomationElement el);
        void Slot01(); void Slot02(); void Slot03(); void Slot04(); void Slot05();
        IUIAutomationElement GetParentElementBuildCache(IUIAutomationElement el, IUIAutomationCacheRequest cache);
    }

    // Unused COM slots are deliberately left in place (UIAutomationCore.dll).
    [ComImport, Guid("fb377fbe-8ea6-46d5-9c73-6499642d3059"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IInvoke { void Invoke(); }
    [ComImport, Guid("94cf8058-9b8d-4ab9-8bfd-4cd0a33c8c70"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IToggle { void Toggle(); int CurrentToggleState { get; } }
    [ComImport, Guid("a94cd8b1-0844-4cd6-9d2d-640537ab39e9"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IValue {
        void SetValue([MarshalAs(UnmanagedType.BStr)] string value);
        string CurrentValue { [return: MarshalAs(UnmanagedType.BStr)] get; }
        int CurrentIsReadOnly { get; }
    }
    [ComImport, Guid("32eba289-3583-42c9-9c59-3b6d9a1e9b6a"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IText {
        void Slot00(); void Slot01(); void Slot02(); void Slot03();
        ITextRange DocumentRange { get; }
    }
    [ComImport, Guid("a543cc6a-f4ae-494b-8239-c814481187a8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface ITextRange {
        void Slot00(); void Slot01(); void Slot02(); void Slot03(); void Slot04(); void Slot05();
        [return: MarshalAs(UnmanagedType.Struct)] object GetAttributeValue(int attribute);
    }
    [ComImport, Guid("a8efa66a-0fda-421a-9194-38021f3578ea"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface ISelectionItem { void Select(); }
    [ComImport, Guid("619be086-1f4e-4ee4-bafa-210128738730"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IExpandCollapse { void Expand(); void Collapse(); }
    [ComImport, Guid("b488300f-d015-4f19-9c29-bb595e3645ef"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IScrollItem { void ScrollIntoView(); }
    [ComImport, Guid("88f4d42a-e881-459d-a77c-73bbbb7e02dc"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IScroll { void Scroll(int horizontal, int vertical); }
    [ComImport, Guid("6ba3d7a6-04cf-4f11-8793-a8d1cde9969f"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IVirtualizedItem { void Realize(); }
    [ComImport, Guid("c690fdb2-27a8-423c-812d-429773c9084e"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IItemContainer {
        IUIAutomationElement FindItemByProperty(IUIAutomationElement startAfter, int property,
            [MarshalAs(UnmanagedType.Struct)] object value);
    }

    // Never query a provider or touch the subscriptions from a COM callback.
    [ComVisible(true), Guid("40cd37d4-c756-4b0c-8c6f-bddfeeb13b50"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IPropertySink {
        void HandlePropertyChangedEvent(IntPtr sender, int property, [MarshalAs(UnmanagedType.Struct)] object value);
    }
    [ComVisible(true), Guid("e81d1b4e-11c5-42f8-9754-e7036c79f054"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IStructureSink {
        void HandleStructureChangedEvent(IntPtr sender, int kind, IntPtr runtimeId);
    }
    [ComVisible(true), ClassInterface(ClassInterfaceType.None)]
    public sealed class ChangeSink : IPropertySink, IStructureSink {
        internal int queued;
        internal Action signal;
        void Notify() {
            if (Interlocked.Exchange(ref queued, 1) == 0) signal();
        }
        public void HandlePropertyChangedEvent(IntPtr sender, int property, object value) { Notify(); }
        public void HandleStructureChangedEvent(IntPtr sender, int kind, IntPtr id) { Notify(); }
    }

    public sealed class Worker {
        const int Element = 1, Children = 2, Subtree = 7, Name = 30005, Bounds = 30001, AutomationId = 30011;
        const int Password = 30019, HasExpand = 30028, HasInvoke = 30031, HasSelection = 30036;
        const int HasToggle = 30041, HasValue = 30043, Value = 30045, HasContainer = 30108;
        const int MaxNodes = 4096;
        static readonly int[] Fields = {
            30000, Bounds, 30002, 30003, Name, 30008, 30009, 30010, AutomationId, 30013,
            Password, 30022, HasExpand, HasInvoke, 30034, 30035, HasSelection, HasToggle, HasValue,
            Value, 30046, 30070, 30079, 30086, HasContainer
        };
        static readonly int[] WatchFields = { Name, AutomationId, Bounds, 30003, 30010, 30013, 30022, Value };
        static readonly string[] Roles = {
            "button","calendar","checkbox","combobox","textfield","link","image","option","listbox","menu",
            "menubar","menuitem","progressbar","radio","scrollbar","slider","spinbutton","status","tablist","tab",
            "statictext","toolbar","tooltip","tree","treeitem","custom","group","thumb","grid","row",
            "document","splitbutton","window","pane","header","columnheader","table","group","separator","group","appbar"
        };
        static readonly HashSet<string> Controls = new HashSet<string> {
            "button","checkbox","combobox","textfield","link","option","listbox","menuitem","radio","scrollbar",
            "slider","spinbutton","tablist","tab","tree","treeitem","grid","row","document","splitbutton","table"
        };
        static readonly HashSet<string> States = new HashSet<string> {
            "disabled","focused","checked","readonly","selected","expanded","collapsed","offscreen","visible","secure",
            "focusable","indeterminate"
        };
        [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
        [DllImport("user32.dll")] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
        readonly IUIAutomation2 client = (IUIAutomation2)new CUIAutomation8();
        readonly IUIAutomationCacheRequest cache, lookup, detail, ancestor, shallow, countOnly;
        readonly SHA256 hash = SHA256.Create();

        Worker() {
            // Pattern Invoke, Toggle and Select must not implicitly activate background windows.
            client.AutoSetFocus = 0;
            client.ConnectionTimeout = 500;
            client.TransactionTimeout = 1500;
            cache = Cache(Subtree,Fields);
            lookup = Cache(Subtree,new int[]{30000,Bounds,30002,30003,Name,AutomationId,Password,Value,30013});
            detail = Cache(Element,Fields);
            shallow = cache.Clone();
            shallow.TreeScope = Element | Children;
            // Read direct control-view children in one cache update. Counting needs
            // neither properties nor live references to the unexpanded layer.
            countOnly = Cache(Element | Children,new int[0]);
            countOnly.AutomationElementMode = 0;
            ancestor = lookup.Clone();
            ancestor.TreeScope = Element;
        }

        IUIAutomationCacheRequest Cache(int scope, int[] ids) {
            var request = client.CreateCacheRequest();
            request.TreeScope = scope;
            request.TreeFilter = client.ControlViewCondition;
            foreach (int id in ids) request.AddProperty(id);
            return request;
        }

        static string S(Map args, string name) {
            object o;
            return args.TryGetValue(name, out o) ? o as string ?? "" : "";
        }
        static int N(Map args, string name, int defaultValue = 0) {
            object o;
            return args.TryGetValue(name, out o) && o is int ? (int)o : defaultValue;
        }
        static bool B(Map args, string name) {
            object o;
            return args.TryGetValue(name, out o) && true.Equals(o);
        }
        static Map Ok(object data) {
            return new Map { {"ok",true}, {"engine","uia3"}, {"data",data} };
        }
        static Map Fail(string code, string message) {
            return new Map { {"ok",false}, {"engine","uia3"}, {"error",new {code, message}} };
        }
        static Map Stale() {
            return Fail("STALE_REF", "The live control or its owner changed. Refresh with gui_find or gui_snapshot.");
        }
        static Map Unsupported() {
            return new Map { {"ok",false}, {"fallback",true} };
        }
        static T Pattern<T>(IUIAutomationElement el, int id) where T : class {
            try { return el.GetCurrentPattern(id) as T; }
            catch (COMException) { return null; }
        }
        static string Clip(string s, int limit) {
            if (s == null || s.Length <= limit) return s ?? "";
            return s.Substring(0, Char.IsHighSurrogate(s[limit-1]) ? limit-1 : limit);
        }
        static bool Owner(IntPtr hwnd, int pid) {
            uint live;
            return pid > 0 && hwnd != IntPtr.Zero && GetWindowThreadProcessId(hwnd, out live) != 0 && live == pid;
        }
        static string WindowKey(IntPtr hwnd, int pid) {
            if (!Owner(hwnd,pid)) throw new InvalidOperationException();
            using (Process p = Process.GetProcessById(pid))
                return hwnd.ToInt64() + "/" + pid + "/" + p.StartTime.ToUniversalTime().Ticks;
        }
        string Digest(string key) {
            return Convert.ToBase64String(hash.ComputeHash(Encoding.UTF8.GetBytes(key)));
        }

        static string CanonicalRole(Map args) {
            string role = S(args,"role").Trim().ToLowerInvariant();
            switch (role) {
                case "edit": case "textbox": role = "textfield"; break;
                case "listitem": role = "option"; break;
                case "list": role = "listbox"; break;
                case "text": role = "statictext"; break;
                case "hyperlink": role = "link"; break;
                case "radiobutton": role = "radio"; break;
            }
            return role;
        }

        sealed class Node {
            public IUIAutomationElement El;
            public Node Parent;
            public List<Node> Children = new List<Node>();
            public string Key, Route, Role, Label, Text, Help, Id;
            public int Depth, ChildCount;
            public bool Strong;
            public int[] Rect;
            public bool Secure, Interactive, Container, Enabled, Focusable, Expandable, Toggle, Selectable;
            public List<string> Flags = new List<string>();
            public List<string> Actions = new List<string>();

            object Cached(int id) { return El.GetCachedPropertyValue(id); }
            bool Flag(int id) { return true.Equals(Cached(id)); }
            string Str(int id) { return Cached(id) as string ?? ""; }
            public bool Ghost { get { return Rect == null || Rect[2] <= 1 || Rect[3] <= 1; } }
            // Empty containers can carry real children. Keep their structure,
            // but never advertise or invoke actions on a known empty target.
            static bool Empty(int[] rect) {
                return rect != null && (rect[2] <= 0 || rect[3] <= 0);
            }
            public bool ReadOnlyRef { get { return !Strong || Empty(Rect); } }
            public static int[] PixelRect(double[] bounds) {
                if (bounds == null || bounds.Length != 4 ||
                    !Array.TrueForAll(bounds, v => Math.Abs(v) < Int32.MaxValue)) return null;
                int[] rect = Array.ConvertAll(bounds, v => (int)Math.Round(v));
                // Do not round away a positive subpixel width or height.
                for (int i = 2; i < 4; i++) if (bounds[i] > 0 && rect[i] == 0) rect[i] = 1;
                return rect;
            }
            public bool CanWriteNow() {
                return !ReadOnlyRef && !Empty(PixelRect(El.GetCurrentPropertyValue(Bounds) as double[]));
            }
            public object Box {
                get { return Rect == null ? null : new {x=Rect[0], y=Rect[1], width=Rect[2], height=Rect[3]}; }
            }

            public Node(IUIAutomationElement el, Node parent, int index, string window, Worker w, bool light) {
                El = el; Parent = parent;
                Route = parent == null ? "0" : (index < 0 || parent.Route == null ? null : parent.Route + "/" + index);
                Depth = parent == null ? 0 : parent.Depth + 1;
                int type = Convert.ToInt32(Cached(30003)) - 50000;
                Role = type >= 0 && type < Roles.Length ? Roles[type] : "custom";
                Secure = Flag(Password);
                Id = Secure ? "" : Str(AutomationId);
                Label = Secure ? "" : Str(Name);
                Text = Secure ? "" : Str(Value);
                Help = Secure ? "" : Str(30013);
                var ids = Cached(30000) as int[] ?? el.GetRuntimeId();
                // Some MSAA link/list children expose an empty SAFEARRAY. Require a unique
                // named child under an identified parent (View.Index rejects duplicates).
                if (ids == null) ids = new int[0];
                if (ids.Length == 0 && (parent == null || (Label == "" && Id == "")))
                    throw new InvalidOperationException();
                Strong = ids.Length > 0 && (parent == null || parent.Strong);
                // Include every ancestor RuntimeId and the provider's identity fields.
                // The ordinal route is a hint, never authority to bind a replacement sibling.
                string root = parent == null ? window : parent.Key;
                Key = w.Digest(root + "|" + String.Join(".",ids) + "|" + Cached(30002) + "|" + type
                    + "|" + Secure + "|" + Id.Length + ":" + Id + (type == 32 ? "" : Label));

                Rect = PixelRect(Cached(Bounds) as double[]);
                if (light) return;
                Enabled = Flag(30010);
                Focusable = Flag(30009);
                Expandable = Flag(HasExpand) && !3.Equals(Cached(30070));
                Toggle = Flag(HasToggle);
                Selectable = Flag(HasSelection);
                Container = Flag(HasContainer);
                if (Secure) Flags.Add("secure");
                if (!Enabled) Flags.Add("disabled");
                if (Flag(30008)) Flags.Add("focused");
                if (Flag(30022)) Flags.Add("offscreen");
                if (Selectable && Flag(30079)) Flags.Add("selected");
                if (Expandable) Flags.Add(0.Equals(Cached(30070)) ? "collapsed" : "expanded");
                if (Toggle && 1.Equals(Cached(30086))) Flags.Add("checked");
                if (Toggle && 2.Equals(Cached(30086))) Flags.Add("indeterminate");
                if (Flag(HasValue)) {
                    if (Flag(30046)) Flags.Add("readonly");
                    else if (!Secure) Actions.Add("SetValue");
                }
                if (Flag(HasInvoke)) Actions.Add("Click");
                if (Focusable) Actions.Add("SetFocus");
                if (Toggle) Actions.Add("Toggle");
                if (Selectable) Actions.Add("Select");
                if (Expandable) Actions.Add("ExpandCollapse");
                if (Flag(30035)) Actions.Add("ScrollIntoView");
                if (Flag(30034)) Actions.Add("Scroll");
                Interactive = Controls.Contains(Role) || Actions.Count != 0 || Container;
            }

            public bool Editable {
                get {
                    if (Secure || !Enabled || Flags.Contains("readonly") ||
                        (Role != "textfield" && Role != "document" && Role != "combobox")) return false;
                    if (Flag(HasValue)) return false.Equals(Cached(30046));
                    // Focusable documents include web pages and PDF viewers. Require an
                    // explicit false for IsReadOnly. Mixed and unsupported are not proof.
                    if (Role == "combobox") return false;
                    try {
                        var pattern = Pattern<IText>(El,10014);
                        var range = pattern != null ? pattern.DocumentRange : null;
                        return range != null && false.Equals(range.GetAttributeValue(40015));
                    } catch (COMException) { return false; }
                }
            }
            public bool Is(string state) {
                if (state == "visible") return !Ghost && !Flags.Contains("offscreen");
                if (state == "focusable") return Focusable;
                if (state == "enabled") return Enabled;
                return Flags.Contains(state);
            }
            public bool Applicable(string property) {
                if (property == "checked") return Toggle;
                if (property == "selected") return Selectable;
                if (property == "expanded") return Expandable;
                return true;
            }
            static bool Match(string field, string needle, bool exact) {
                if (needle.Length == 0) return true;
                if (exact) return String.Equals(field.Trim(),needle.Trim(),StringComparison.OrdinalIgnoreCase);
                return field.IndexOf(needle.Trim(),StringComparison.OrdinalIgnoreCase) >= 0;
            }
            public bool Matches(Map args) {
                // Unknown geometry cannot prove a matching control has disappeared.
                // A known zero area is still a hidden/ghost element.
                if (Rect == null && B(args,"gone") && MatchesFields(args))
                    throw new InvalidOperationException("Cannot determine target bounds");
                if (Ghost) return false;
                object region;
                if (args.TryGetValue("region", out region) && region != null) {
                    IList r = (IList)region;
                    long x = Convert.ToInt64(r[0]), y = Convert.ToInt64(r[1]);
                    if (Rect[0] >= x + Convert.ToInt64(r[2]) || Rect[1] >= y + Convert.ToInt64(r[3])
                        || (long)Rect[0] + Rect[2] <= x || (long)Rect[1] + Rect[3] <= y) return false;
                }
                return MatchesFields(args);
            }
            bool MatchesFields(Map args) {
                string state = S(args,"state");
                if (state != "" && Is(state.Split('=')[0]) == state.EndsWith("=false")) return false;
                bool exact = B(args,"exact");
                string role = CanonicalRole(args), text = S(args,"text");
                return Match(Role,role,exact) && Match(Label,S(args,"name"),exact)
                    && Match(Text,S(args,"value"),exact) && Match(Id,S(args,"native_id"),exact)
                    && Match(Help,S(args,"description"),exact) && (Match(Label,text,exact)
                    || Match(Text,text,exact) || Match((Label+" "+Text+" "+Help).Trim(),text,exact));
            }
            public Map Export(bool simple) {
                var item = new Map {
                    {"role",Role}, {"name",Clip(Label,2048)}, {"bounds",Box}, {"states",Flags},
                    {"_uia_key",Key}, {"depth",Depth}, {"interactive",Interactive}
                };
                if (Text != "") item["value"] = Clip(Text,simple ? 256 : 4096);
                if (Id != "") item["native_id"] = new { kind="automation_id", value=Clip(Id,512) };
                if (!simple) {
                    item["available_actions"] = ReadOnlyRef ? new List<string>() : Actions;
                    if (Help != "") item["description"] = Clip(Help,1024);
                }
                if (ReadOnlyRef) item["read_only_ref"] = true;
                if (Secure) item["is_password"] = true;
                return item;
            }
        }

        // The per-window live index is bounded by both recency and total element count.
        // Every action reconciles against a new cached tree; stale RCWs never authorize a write.
        sealed class View {
            public bool Light, Shallow, CountChildren;
            public int MaxDepth;
            public string Window;
            public Node Root;
            public Dictionary<string,Node> Index = new Dictionary<string,Node>();
            public long LastUse = Environment.TickCount & 0xffffffffL;

            public Node Read(IUIAutomationElement el, Node parent, int index, Worker worker) {
                if (Index.Count >= MaxNodes || (parent != null && parent.Depth >= 80))
                    throw new InvalidOperationException();
                var node = new Node(el,parent,index,Window,worker,Light);
                Index.Add(node.Key,node); // Invalid provider identity: fall back instead of aliasing refs.
                if (!node.Secure) {
                    if (Shallow && node.Depth == MaxDepth) {
                        if (!CountChildren) return node;
                        var direct = el.BuildUpdatedCache(worker.countOnly).GetCachedChildren();
                        node.ChildCount = direct == null ? 0 : direct.Length;
                        return node;
                    }
                    var children = el.GetCachedChildren();
                    if (children != null) {
                        node.ChildCount = children.Length;
                        if (node.Depth >= MaxDepth) return node;
                        for (int i=0; i<node.ChildCount; i++)
                            node.Children.Add(Read(children.GetElement(i),node,i,worker));
                    }
                }
                return node;
            }
        }
        readonly LinkedList<View> views = new LinkedList<View>();
        int retained;

        void Remember(View view) {
            if (view.Index.Count == 0) return;
            views.AddFirst(view);
            retained += view.Index.Count;
            while (views.Count > 12 || retained > MaxNodes) {
                retained -= views.Last.Value.Index.Count;
                views.RemoveLast();
            }
        }

        Node CachedTarget(string window, string key) {
            if (key == "") return null;
            long now = Environment.TickCount & 0xffffffffL;
            for (var p = views.First; p != null; p = p.Next) {
                Node target;
                if (p.Value.Window == window && ((now - p.Value.LastUse) & 0xffffffffL) <= 300000
                    && p.Value.Index.TryGetValue(key,out target)) {
                    p.Value.LastUse = now;
                    views.Remove(p);
                    views.AddFirst(p);
                    return target;
                }
            }
            return null;
        }

        void LimitRead(Request r, long until) {
            long left = until-clock.ElapsedMilliseconds;
            if (r.Cancelled || left <= 0) throw new InvalidOperationException();
            // UIA rejects transaction timeouts below 50 ms. The absolute
            // deadline is still checked between reads and before returning.
            client.TransactionTimeout = (uint)Math.Min(10000L,Math.Max(50L,left));
        }
        // Prove membership by walking the *current* control-view parents to the
        // requested HWND. A cached COM object alone is insufficient after recycling.
        Node Attached(IUIAutomationElement el, IUIAutomationElement root, string window,
                      Request guard=null, long until=0) {
            var parents = new Stack<IUIAutomationElement>();
            var cur = el;
            while (!SameElement(root,cur)) {
                if (parents.Count >= 80) throw new InvalidOperationException();
                if (until > 0) LimitRead(guard,until);
                cur = client.ControlViewWalker.GetParentElementBuildCache(cur,ancestor);
                if (cur == null) throw new InvalidOperationException();
                parents.Push(cur);
            }
            Node parent = null;
            while (parents.Count > 0) {
                parent = new Node(parents.Pop(),parent,-1,window,this,true);
                if (parent.Secure) return null;
            }
            return new Node(el,parent,-1,window,this,false);
        }

        View Scoped(Request r, Node old, string window, long until=0) {
            bool subtree = r.Op == "snapshot" || r.Op == "find" || (r.Op == "select" && S(r.Args,"value") != "");
            bool shallowRoot = subtree && N(r.Args,"max_depth",80) == 1;
            var el = old.El.BuildUpdatedCache(shallowRoot ? shallow : subtree ? cache : detail);
            if (until > 0) LimitRead(r,until);
            var live = Attached(el,client.ElementFromHandle(r.Hwnd),window,r,until);
            if (live == null || !live.Strong || live.Key != old.Key || !Owner(r.Hwnd,r.Pid)) return null;
            var view = new View {Window=window, Shallow=shallowRoot, CountChildren=r.Op == "snapshot",
                MaxDepth=live.Depth+N(r.Args,"max_depth",80)};
            if (subtree) {
                view.Root = view.Read(el,live.Parent,-1,this);
                Remember(view);
            } else {
                view.Root = live;
                view.Index.Add(live.Key,live);
            }
            return view;
        }

        View Reacquire(Request r, string window) {
            // Exact provider properties are candidate hints only. Recompute the full key
            // (including each live ancestor) before accepting a single unambiguous match.
            string hint = S(r.Args,"hint_id");
            int property = AutomationId;
            if (hint == "") { property = Name; hint = S(r.Args,"hint_name"); }
            if (hint == "") return null;
            var root = client.ElementFromHandle(r.Hwnd);
            var condition = client.CreateAndCondition(client.ControlViewCondition,
                client.CreatePropertyCondition(property,hint));
            // A direct child cannot share a strong ancestry key with a deeper
            // match. Avoid walking an unrelated document after worker restart.
            foreach (int scope in new int[] {Element | Children, Subtree}) {
                LimitRead(r,r.Deadline);
                var matches = root.FindAllBuildCache(scope,condition,detail);
                if (matches == null || matches.Length > MaxNodes) return null;
                Node found = null;
                int count = matches.Length;
                for (int i=0; i<count; i++) {
                    if (r.Cancelled || clock.ElapsedMilliseconds >= r.Deadline) return null;
                    var n = Attached(matches.GetElement(i),root,window,r,r.Deadline);
                    if (n == null || !n.Strong || n.Key != S(r.Args,"key")) continue;
                    if (found != null) return null;
                    found = n;
                }
                if (found != null) {
                    LimitRead(r,r.Deadline);
                    return Scoped(r,found,window,r.Deadline);
                }
            }
            return null;
        }

        View Capture(Request r, out Node previous) {
            string window = WindowKey(r.Hwnd,r.Pid);
            previous = CachedTarget(window,S(r.Args,"key"));
            if (previous != null && previous.Strong && r.Op != "click") {
                try {
                    View scoped = Scoped(r,previous,window);
                    if (scoped != null) return scoped;
                } catch (COMException) {}
                  catch (InvalidOperationException) {}
                // Detached/defunct COM provider: reacquire only the identical key.
                previous = null;
            }
            if (previous == null && S(r.Args,"key") != "") {
                try {
                    View rebound = Reacquire(r,window);
                    if (rebound != null) return rebound;
                } catch (COMException) {}
                  catch (InvalidOperationException) {}
                LimitRead(r,r.Deadline);
            }
            // Ask for pattern availability only on returned controls. This is particularly
            // important on UIA events, where most of the tree is unrelated to the change.
            bool light = r.Op != "snapshot" && r.Op != "select" && !B(r.Args,"realize")
                && S(r.Args,"state") == "" && (r.Op != "find" || S(r.Args,"name") != ""
                || S(r.Args,"native_id") != "" || N(r.Args,"limit") == 1);
            int limit = S(r.Args,"key") == "" ? N(r.Args,"max_depth",Int32.MaxValue) : Int32.MaxValue;
            var view = new View { Window=window, Light=light && limit != 1, MaxDepth=limit,
                Shallow=limit == 1, CountChildren=r.Op == "snapshot" };
            try {
                var el = client.ElementFromHandleBuildCache(r.Hwnd,view.Shallow ? shallow : light ? lookup : cache);
                view.Root = view.Read(el,null,0,this);
            } catch (Exception ex) {
                if (!(ex is InvalidOperationException || ex is COMException)) throw;
                if (previous == null || !previous.Strong || r.Op != "click") throw;
                // A targeted query can find a control even when its window exceeds
                // the full-tree budget. Revalidate the live handle independently.
                View scoped = Scoped(r,previous,window);
                if (scoped == null) throw;
                return scoped;
            }
            if (!Owner(r.Hwnd,r.Pid)) throw new InvalidOperationException();
            Remember(view);
            return view;
        }

        Node Details(View view, Node n) {
            if (!view.Light) return n;
            var live = new Node(n.El.BuildUpdatedCache(detail),n.Parent,0,view.Window,this,false);
            if (live.Key != n.Key) throw new InvalidOperationException();
            return live;
        }

        static Map Snapshot(Node node, int depth, bool skeleton, bool interactive, bool root, ref int count) {
            var children = new List<Map>();
            if (depth > 0 && !(skeleton && node.Children.Count > 24 && !root)) {
                foreach (Node child in node.Children) {
                    Map part = Snapshot(child,depth-1,skeleton,interactive,false,ref count);
                    if (part != null) children.Add(part);
                }
            }
            if (interactive && !root && !node.Interactive && children.Count == 0 &&
                !(node.ChildCount > 0 && (skeleton || depth == 0))) return null;
            Map item = node.Export(skeleton);
            item["children"] = children;
            if (node.ChildCount > 0 && (depth == 0 || skeleton)) item["children_count"] = node.ChildCount;
            count++;
            return item;
        }
        static void Search(Node n, Map args, int depth, List<Node> results) {
            if (n.Matches(args)) results.Add(n);
            if (depth > 0)
                foreach (Node child in n.Children) Search(child,args,depth-1,results);
        }
        static void PruneLabels(List<Node> matches) {
            // WPF exposes a button/option and its text label as two nodes. Preserve
            // explicit text searches, but never number a matching decoration as a
            // second control. The child can even disagree on its parent's visibility.
            if (matches.Count < 2) return;
            var controls = new HashSet<string>();
            foreach (var node in matches)
                if (Controls.Contains(node.Role)) controls.Add(node.Key);
            matches.RemoveAll(x => x.Role == "statictext" && x.Parent != null &&
                x.Label != "" && x.Label == x.Parent.Label && controls.Contains(x.Parent.Key));
        }
        static Map Find(List<Node> matches, int limit) {
            var results = new List<Map>();
            foreach (Node node in matches) {
                if (limit > 0 && results.Count >= limit) break;
                results.Add(node.Export(false));
            }
            return Ok(new Map { {"matches",results}, {"count",results.Count}, {"total_matches",matches.Count},
                {"truncated",results.Count < matches.Count} });
        }
        static void Containers(Node node, int depth, List<Node> result) {
            if (depth < 1 || node.Secure) return;
            if (node.Container) result.Add(node);
            foreach (Node child in node.Children) Containers(child,depth-1,result);
        }
        static bool ItemRole(Node n) {
            return n.Role == "option" || n.Role == "row" || n.Role == "treeitem";
        }
        static List<Node> ItemMatches(Request r, Node list, int depth) {
            var hits = new List<Node>();
            foreach (Node child in list.Children) Search(child,r.Args,depth-1,hits);
            // A matching button or label inside another item is not itself
            // a virtual item. Keep nested items (such as tree nodes) eligible.
            hits.RemoveAll(n => {
                if (ItemRole(n)) return false;
                for (Node p=n.Parent; p!=null && p!=list; p=p.Parent)
                    if (ItemRole(p)) return true;
                return false;
            });
            PruneLabels(hits);
            return hits;
        }
        // After scrolling, an exact label is usually a direct list item.
        // Only use the fast path if its live owner is still the verified list.
        View ItemView(Request r, Node list, int depth, string window, long until) {
            IUIAutomationElementArray matches;
            try {
                // Substring matching includes labels with surrounding whitespace.
                // ItemMatches below still applies all exact filters.
                var condition = client.CreateAndCondition(client.ControlViewCondition,
                    client.CreatePropertyConditionEx(Name,S(r.Args,"name").Trim(),3));
                int scope = depth == 1 ? Children : Subtree;
                matches = list.El.FindAllBuildCache(scope,condition,detail);
            } catch (ArgumentException) { return null; }
              catch (COMException) { return null; }
            LimitRead(r,until);
            if (matches == null || matches.Length == 0 || matches.Length > 8) return null;
            var root = client.ElementFromHandle(r.Hwnd);
            Node item = null;
            for (int i=0; i<matches.Length; i++) {
                LimitRead(r,until);
                Node n = Attached(matches.GetElement(i),root,window,r,until);
                if (n == null || !n.Strong || n.Parent == null) return null;
                if (n.Parent.Key != list.Key) {
                    // ItemMatches ignores labels inside another item.
                    if (!ItemRole(n) && ItemRole(n.Parent) && n.Parent.Parent != null &&
                        n.Parent.Parent.Key == list.Key) continue;
                    return null;
                }
                if (!ItemRole(n) || item != null || !SameElement(n.Parent.El,list.El)) return null;
                item = n;
            }
            if (item == null || !Owner(r.Hwnd,r.Pid)) return null;
            var view = new View {Window=window, Root=item.Parent};
            view.Root.Children.Add(item);
            view.Index.Add(item.Key,item);
            Remember(view);
            return view;
        }
        Map Realize(Request r, Node root, int depth) {
            var containers = new List<Node>();
            Containers(root,depth,containers);
            if (containers.Count != 1)
                return Fail("ITEM_CONTAINER_REQUIRED","Use the ref of one virtualized list as root.");
            Node list = containers[0];
            if (list.ReadOnlyRef) return Stale();
            depth -= list.Depth-root.Depth;
            int limit = N(r.Args,"limit",50);
            var hits = ItemMatches(r,list,depth);
            if (hits.Exists(x => x.Is("visible"))) {
                hits.RemoveAll(x => !x.Is("visible"));
                return Find(hits,limit);
            }
            if (hits.Count > 1) return Fail("OPTION_NOT_UNIQUE","Several offscreen items match.");
            Node offscreen = hits.Count == 0 ? null : hits[0];
            var container = Pattern<IItemContainer>(list.El,10019);
            if (container == null) return Fail("UNSUPPORTED_PATTERN","This control has no ItemContainer pattern.");
            if (offscreen != null && !offscreen.Strong) return Stale();
            var item = offscreen != null ? offscreen.El : container.FindItemByProperty(null,Name,S(r.Args,"name"));
            if (item == null) return Find(new List<Node>(),1);
            var virtualItem = Pattern<IVirtualizedItem>(item,10020);
            var scroll = Pattern<IScrollItem>(item,10017);
            if (virtualItem == null && scroll == null)
                return Fail("UNSUPPORTED_PATTERN","This provider cannot realize the requested item.");
            if (!list.CanWriteNow()) return Stale();
            r.BeforeWrite();
            if (offscreen != null && scroll != null) scroll.ScrollIntoView();
            else if (virtualItem != null) virtualItem.Realize();
            else scroll.ScrollIntoView();
            // Recycled children cannot be reused. Refresh only the verified list,
            // allowing up to two extra layout passes, never a second scroll.
            string window = WindowKey(r.Hwnd,r.Pid);
            long until = r.Deadline;
            for (int attempt=0; ; attempt++) {
                if (attempt > 0 && until-clock.ElapsedMilliseconds < 50) break;
                LimitRead(r,until);
                View current = ItemView(r,list,depth,window,until);
                if (current == null) {
                    LimitRead(r,until);
                    current = Scoped(r,list,window,until);
                }
                LimitRead(r,until);
                if (current == null || !SameElement(list.El,current.Root.El)) throw new InvalidOperationException();
                hits = ItemMatches(r,current.Root,depth);
                hits.RemoveAll(x => !x.Is("visible"));
                if (r.Cancelled || clock.ElapsedMilliseconds >= until) throw new InvalidOperationException();
                if (hits.Count != 0 || attempt >= 2) break;
                if (attempt == 0) until = Math.Min(until,clock.ElapsedMilliseconds+220);
                if (clock.ElapsedMilliseconds+66 >= until) break;
                Thread.Sleep(16);
            }
            var result = Find(hits,limit);
            result["realized"] = true;
            if (hits.Count == 0)
                result["hint"] = "The provider is refreshing its viewport. Run gui_find again without realize.";
            return result;
        }

        static Map Get(Request r, Node node) {
            string prop = S(r.Args,"property");
            if (r.Op == "is") return Ok(new { property=prop, result=node.Is(prop), applicable=node.Applicable(prop) });
            object value;
            switch (prop) {
                case "bounds": value = node.Box; break;
                case "states": value = node.Flags; break;
                case "role": value = node.Role; break;
                case "value": value = node.Text; break;
                case "text": value = node.Text.Length != 0 ? node.Text : node.Label; break;
                case "title": value = node.Label; break;
                default: return Unsupported();
            }
            return Ok(new {property=prop, value, live=true});
        }
        static Map Act(Request r, Node n) {
            if (n.Secure) return Fail("PROTECTED_CONTROL","Sensitive controls require manual input.");
            if (!n.Enabled) return Fail("DISABLED","The control is disabled.");
            string op = r.Op;
            Action perform = null;
            if (op == "click") {
                var invoke = Pattern<IInvoke>(n.El,10000);
                if (invoke != null) perform = invoke.Invoke;
                else if (n.Toggle) op = "toggle";
                else if (n.Selectable) op = "select";
                else if (n.Expandable) op = n.Is("expanded") ? "collapse" : "expand";
                else if (n.Focusable && n.Role == "textfield") perform = n.El.SetFocus;
                else if (n.Is("visible") && (n.Role == "button" || n.Role == "link" ||
                        n.Role == "menuitem" || n.Role == "tab" || n.Role == "option" || n.Role == "radio"))
                    return Ok(new {pointer=true,bounds=n.Box});
            }
            if (op == "focus" || op == "set-value" || op == "clear") {
                if (!n.Editable) return Fail("NOT_EDITABLE","This control is not an editable field.");
                if (op == "focus") perform = n.El.SetFocus;
            }
            if (op == "toggle" || op == "check" || op == "uncheck") {
                var toggle = Pattern<IToggle>(n.El,10015);
                if (toggle != null) {
                    if (op != "toggle") {
                        int desired = op == "check" ? 1 : 0;
                        int state = toggle.CurrentToggleState;
                        if (state == desired) return Ok(new {action=op,changed=false});
                        // A three-state checkbox may need two transitions. Never retry
                        // a transition that did not produce an observable state change.
                        for (int i=0; i<2; i++) {
                            if (!r.BeforeWrite(n)) return Stale();
                            toggle.Toggle();
                            int after = toggle.CurrentToggleState;
                            if (after == desired) return Ok(new {action=op,changed=true});
                            if (after == state) break;
                            state = after;
                        }
                        return Fail("STATE_NOT_CONFIRMED","Verify the checkbox state before another action.");
                    }
                    perform = toggle.Toggle;
                }
            } else if (op == "select") {
                string value = S(r.Args,"value");
                if (value != "") {
                    var hits = new List<Node>();
                    Search(n,new Map { {"name",value}, {"exact",true} },80,hits);
                    hits.RemoveAll(x => !x.Selectable || x.Secure || !x.Enabled);
                    if (hits.Count != 1)
                        return Fail("OPTION_NOT_UNIQUE","Expand and find the exact option, then click its ref.");
                    n = hits[0];
                    if (!n.Strong) return Stale();
                }
                var selection = Pattern<ISelectionItem>(n.El,10010);
                if (selection != null) perform = selection.Select;
            } else if (op == "expand" || op == "collapse") {
                var expand = Pattern<IExpandCollapse>(n.El,10005);
                if (expand != null) {
                    if (op == "expand") perform = expand.Expand;
                    else perform = expand.Collapse;
                }
            } else if (op == "clear" || op == "set-value") {
                if (op == "set-value" && S(r.Args,"value").Length == 0)
                    return Fail("INVALID_INPUT","Use clear to empty a field.");
                var value = Pattern<IValue>(n.El,10002);
                if (value != null && value.CurrentIsReadOnly == 0)
                    perform = delegate { value.SetValue(op == "clear" ? "" : S(r.Args,"value")); };
            } else if (op == "scroll-to") {
                var scroll = Pattern<IScrollItem>(n.El,10017);
                if (scroll != null) perform = scroll.ScrollIntoView;
            } else if (op == "scroll") {
                var scroll = Pattern<IScroll>(n.El,10004);
                if (scroll != null) {
                    string direction = S(r.Args,"direction");
                    int step = direction == "down" || direction == "right" ? 4 : 1;
                    bool vertical = direction == "up" || direction == "down";
                    for (int i=0; i<N(r.Args,"amount",1); i++) {
                        if (!r.BeforeWrite(n)) return Stale();
                        scroll.Scroll(vertical ? 2 : step, vertical ? step : 2);
                    }
                    return Ok(new {action=op,changed=true});
                }
            }
            if (perform == null) return Fail("UNSUPPORTED_PATTERN","Use a supported action for this control.");
            if (!r.BeforeWrite(n)) return Stale();
            perform();
            return Ok(new {action=op,changed=true});
        }

        // Push common lookup predicates into UIA. Rebuild only the matches' control-view
        // ancestry so a ref returned by wait has exactly the same key as in a full snapshot.
        Map TargetedFind(Request r) {
            Map args = r.Args;
            var text = S(args,"name").Trim();
            int property = Name;
            if (text == "") {
                property = AutomationId;
                text = S(args,"native_id").Trim();
            }
            string role = CanonicalRole(args);
            int type = B(args,"exact") && role != "custom" ? Array.IndexOf(Roles,role) : -1;
            // Some UIA control types share one public role. Preserve all of them.
            if (type >= 0 && Array.LastIndexOf(Roles,role) != type) type = -1;
            if (text == "" && type < 0) return null;
            string window = WindowKey(r.Hwnd,r.Pid);
            var root = client.ElementFromHandle(r.Hwnd);
            var condition = client.ControlViewCondition;
            if (type >= 0)
                condition = client.CreateAndCondition(condition,client.CreatePropertyCondition(30003,50000+type));
            if (text != "")
                condition = client.CreateAndCondition(condition,
                    client.CreatePropertyConditionEx(property,text,3)); // IgnoreCase | MatchSubstring
            int scope = N(args,"max_depth",80) == 1 ? Element | Children : Subtree;
            var matches = root.FindAllBuildCache(scope,condition,detail);
            if (matches == null || matches.Length > 12) return null;
            var hits = new List<Node>();
            var seen = new HashSet<string>();
            int count = matches.Length;
            for (int i=0; i<count; i++) {
                var el = matches.GetElement(i);
                var node = Attached(el,root,window);
                if (node == null) continue;
                if (!seen.Add(node.Key)) return null;
                if (node.Depth <= N(args,"max_depth",80) && node.Matches(args)) hits.Add(node);
            }
            if (!Owner(r.Hwnd,r.Pid)) return Stale();
            PruneLabels(hits);
            var partial = new View { Window=window };
            foreach (var hit in hits) partial.Index.Add(hit.Key,hit);
            Remember(partial);
            return Find(hits,N(args,"limit",50));
        }

        Map Execute(Request r) {
            if (r.Op == "ping") return Ok(new {pid=Process.GetCurrentProcess().Id, waits=waits.Count, retained});
            Map args = r.Args;
            string state = S(args,"state");
            if (state != "" && !States.Contains(state.Split('=')[0])) return Unsupported();
            if (r.Op == "wait" || (r.Op == "find" && S(args,"key") == "" && !B(args,"realize"))) {
                try {
                    Map fast = TargetedFind(r);
                    if (fast != null) return fast;
                } catch (COMException) {} // Older providers may not support substring conditions.
                  catch (ArgumentException) {}
                // TargetedFind can also return null for a broad query. All
                // fallbacks share the original budget, including after a timeout.
                long left = r.Deadline-clock.ElapsedMilliseconds;
                if (r.Cancelled || left <= 0) {
                    if (r.Op == "wait") return WaitExpired(r);
                    throw new InvalidOperationException();
                }
                client.TransactionTimeout = (uint)Math.Min(r.Op == "wait" ? 1500L : 10000L,Math.Max(50L,left));
            }
            Node previous;
            View view = Capture(r,out previous);
            Node root = view.Root;
            string key = S(args,"key");
            bool refreshed = false;
            if (key != "") {
                if (!view.Index.TryGetValue(key,out root)) return Stale();
                refreshed = previous == null || (r.Op == "click" && previous.Route != null &&
                    root.Route != null && previous.Route != root.Route);
                if (previous != null && root.Strong && !SameElement(previous.El,root.El)) return Stale();
            }
            int depth = N(args,"max_depth",80);
            if (r.Op == "snapshot") {
                int count = 0;
                var tree = Snapshot(root,depth,B(args,"skeleton"),B(args,"interactive"),true,ref count);
                return Ok(new {tree,ref_count=count});
            }
            if (r.Op == "find" || r.Op == "wait") {
                if (B(args,"realize")) return Realize(r,root,depth);
                var matches = new List<Node>();
                Search(root,args,depth,matches);
                PruneLabels(matches);
                int limit = N(args,"limit",50);
                if (view.Light) {
                    for (int i=0; i<matches.Count && (limit==0 || i<limit); i++) {
                        matches[i] = Details(view,matches[i]);
                        if (!matches[i].Matches(args)) throw new InvalidOperationException();
                    }
                }
                return Find(matches,limit);
            }
            if (key == "") return Stale();
            root = Details(view,root);
            if (root.ReadOnlyRef && r.Op != "get" && r.Op != "is") return Stale();
            if (r.Op == "input-ready") {
                bool editable = root.Editable;
                bool ready = editable && root.Is("focused") && SameElement(root.El,client.GetFocusedElement());
                return Ok(new {ready,editable});
            }
            if (r.Op == "hit-test") {
                var point = new Point { X=N(args,"x"), Y=N(args,"y") };
                var hit = client.ElementFromPoint(point);
                if (root.Secure || !root.Enabled || !root.Is("visible")) return Stale();
                for (int i=0; i<24 && hit!=null; i++) {
                    if (true.Equals(hit.GetCurrentPropertyValue(Password))) return Stale();
                    if (SameElement(hit,root.El)) return Ok(new {verified=true});
                    // Allow decoration such as a button's own label, never a different
                    // interactable control or a password field inside the target node.
                    int type = Convert.ToInt32(hit.GetCurrentPropertyValue(30003));
                    if ((type != 50020 && type != 50006) || true.Equals(hit.GetCurrentPropertyValue(30009))
                        || true.Equals(hit.GetCurrentPropertyValue(HasInvoke))) return Stale();
                    hit = client.ControlViewWalker.GetParentElement(hit);
                }
                return Stale();
            }
            Map result = r.Op == "get" || r.Op == "is" ? Get(r,root) : Act(r,root);
            if (refreshed) result["refreshed"] = true;
            return result;
        }

        bool SameElement(IUIAutomationElement a, IUIAutomationElement b) {
            try { return client.CompareElements(a,b) != 0; }
            catch (COMException) { return false; }
        }

        static readonly Stopwatch clock = Stopwatch.StartNew();
        sealed class Request {
            public long Id, Deadline, VerifyAt;
            public int Pid;
            public IntPtr Hwnd;
            public string Op;
            public Map Args;
            public volatile bool Cancelled;
            public bool Started;
            public IUIAutomationElement Root;
            public ChangeSink Sink;
            public bool Structure, Property;
            public volatile int Checks;
            public Timer Expiry;

            public Request(Map frame) {
                Id = Convert.ToInt64(frame["id"]);
                Op = S(frame,"method");
                Args = (Map)frame["params"];
                Pid = N(Args,"pid");
                Hwnd = new IntPtr(Args.ContainsKey("hwnd") ? Convert.ToInt64(Args["hwnd"]) : 0L);
                long budget = N(Args,"timeout_ms",5000);
                if (Args.ContainsKey("deadline_utc_ms")) {
                    long now = DateTime.UtcNow.Ticks / TimeSpan.TicksPerMillisecond - 62135596800000L;
                    budget = Math.Min(budget,Convert.ToInt64(Args["deadline_utc_ms"])-now);
                }
                Deadline = clock.ElapsedMilliseconds + Math.Max(0L,budget);
                // Reserve time to complete the one last provider read. Keep event
                // subscriptions active until Deadline, even when that read missed.
                VerifyAt = Deadline - Math.Min(70L,Math.Max(0L,budget/4));
            }
            // A first toggle or wheel step can synchronously hide its own target.
            // Once dispatch began, preserve the caller's no-retry semantics.
            public bool BeforeWrite(Node target) {
                if (!target.CanWriteNow()) {
                    if (Started) throw new InvalidOperationException();
                    return false;
                }
                BeforeWrite();
                return true;
            }
            public void BeforeWrite() {
                if (Cancelled || clock.ElapsedMilliseconds >= Deadline || !Owner(Hwnd,Pid))
                    throw new InvalidOperationException();
                Started = true;
            }
        }

        readonly Dictionary<long,Request> waits = new Dictionary<long,Request>();
        readonly ConcurrentDictionary<long,Request> active = new ConcurrentDictionary<long,Request>();
        readonly BlockingCollection<Action> inbox = new BlockingCollection<Action>();
        readonly JavaScriptSerializer json = Serializer();
        bool stopping;
        // Match uia3_bridge._MAX_FRAME in UTF-8 bytes, including the line terminator.
        const int MaxFrame = 16 * 1024 * 1024;
        static JavaScriptSerializer Serializer() {
            return new JavaScriptSerializer { MaxJsonLength=MaxFrame, RecursionLimit=200 };
        }

        void Subscribe(Request r) {
            if (waits.Count >= 16 || !Owner(r.Hwnd,r.Pid)) throw new InvalidOperationException();
            r.Root = client.ElementFromHandle(r.Hwnd);
            r.Sink = new ChangeSink();
            r.Sink.signal = delegate { inbox.Add(delegate {
                Interlocked.Exchange(ref r.Sink.queued,0);
                if (waits.ContainsKey(r.Id)) Dispatch(r);
            }); };
            waits.Add(r.Id,r);
            client.AddStructureChangedEventHandler(r.Root,Subtree,null,r.Sink);
            r.Structure = true;
            client.AddPropertyChangedEventHandler(r.Root,Subtree,null,r.Sink,WatchFields);
            r.Property = true;
        }
        void Detach(Request r) {
            if (!waits.Remove(r.Id)) return;
            try {
                // Cleanup runs after replying. Reusing a near-expired query's
                // tiny COM timeout can tear down the worker and lose the next call.
                client.TransactionTimeout = 1500;
                if (r.Property) client.RemovePropertyChangedEventHandler(r.Root,r.Sink);
            } catch (COMException) { stopping = true; }
            try {
                if (r.Structure) client.RemoveStructureChangedEventHandler(r.Root,r.Sink);
            } catch (COMException) { stopping = true; }
        }

        void Finish(Request r, Map result) {
            Request removed;
            if (!active.TryRemove(r.Id,out removed)) return;
            if (r.Expiry != null) r.Expiry.Dispose();
            if (r.Cancelled) { Detach(r); return; }
            string response;
            try {
                response = json.Serialize(new {jsonrpc="2.0",id=r.Id,result});
                if (Encoding.UTF8.GetByteCount(response) + Environment.NewLine.Length > MaxFrame)
                    throw new InvalidOperationException();
            } catch (InvalidOperationException) {
                response = json.Serialize(new {jsonrpc="2.0",id=r.Id,result=r.Started ?
                    Fail("ACTION_UNCERTAIN","Inspect the window before retrying.") : Unsupported()});
            }
            // A provider can stall during unregistration. No callers, including
            // short waits, have to pay that latency on their critical path.
            try {
                Console.WriteLine(response);
                Console.Out.Flush();
            } finally { Detach(r); }
        }
        static Map WaitExpired(Request r) {
            var timeout = Find(new List<Node>(),1);
            timeout["satisfied"] = false;
            timeout["checks"] = r.Checks;
            return timeout;
        }
        // COM providers can block the MTA during a query or unsubscription.
        // Only publish the timeout off-thread. All UIA access stays on the MTA.
        void ExpireWait(object value) {
            var r = (Request)value;
            long left = r.Deadline-clock.ElapsedMilliseconds;
            if (left > 0) {
                try { r.Expiry.Change(left,Timeout.Infinite); } catch (ObjectDisposedException) {}
                return;
            }
            Request removed;
            if (!active.TryRemove(r.Id,out removed)) return;
            r.Expiry.Dispose();
            bool reply = !r.Cancelled;
            r.Cancelled = true;
            inbox.Add(delegate { Detach(r); });
            if (!reply) return;
            try {
                Console.WriteLine(Serializer().Serialize(new {jsonrpc="2.0",id=r.Id,result=WaitExpired(r)}));
                Console.Out.Flush();
            } catch (System.IO.IOException) {} // The parent closed its pipe.
        }
        void Dispatch(Request r) {
            if (r.Cancelled) { Finish(r,null); return; }
            Map result;
            try {
                if (r.Op == "wait") {
                    if (clock.ElapsedMilliseconds >= r.Deadline) {
                        Finish(r,WaitExpired(r));
                        return;
                    }
                    if (r.Sink == null) {
                        client.TransactionTimeout = (uint)Math.Min(1500L,Math.Max(50L,r.Deadline-clock.ElapsedMilliseconds));
                        Subscribe(r); // subscribe before checking current state
                        if (r.Cancelled || clock.ElapsedMilliseconds >= r.Deadline) {
                            Finish(r,WaitExpired(r));
                            return;
                        }
                    }
                    if (clock.ElapsedMilliseconds >= r.VerifyAt) r.VerifyAt = r.Deadline;
                }
                // Large providers may legitimately need more than 1.5s to count a
                // wide set of children. Never extend the caller's original budget.
                long remaining = Math.Max(50L,r.Deadline-clock.ElapsedMilliseconds);
                bool wide = r.Op == "snapshot" || r.Op == "find" || S(r.Args,"key") != "";
                client.TransactionTimeout = (uint)Math.Min(wide ? 10000 : 1500,remaining);
                long started = clock.ElapsedMilliseconds;
                if (r.Op == "wait") r.Checks++;
                result = Execute(r);
                if (r.Op == "wait" && B(result,"ok") && !result.ContainsKey("satisfied")) {
                    if (r.Checks == 1 && r.VerifyAt < r.Deadline) {
                        // Allow a slow provider time for its final read plus a timer tick.
                        // Leave the subscription live for events up to the real deadline.
                        long now = clock.ElapsedMilliseconds;
                        long reserve = Math.Min(300L,Math.Min((now-started)*2+32,(r.Deadline-now)/2));
                        r.VerifyAt = Math.Min(r.VerifyAt,r.Deadline-reserve);
                    }
                    var data = (Map)result["data"];
                    bool met = (N(data,"count") > 0) != B(r.Args,"gone");
                    if (!met && clock.ElapsedMilliseconds < r.Deadline) return;
                    result["satisfied"] = met && clock.ElapsedMilliseconds <= r.Deadline;
                    result["checks"] = r.Checks;
                }
            } catch (Exception) {
                if (r.Op == "wait" && clock.ElapsedMilliseconds >= r.Deadline) {
                    Finish(r,WaitExpired(r));
                    return;
                }
                result = r.Started ? Fail("ACTION_UNCERTAIN","UIA action failed during dispatch. Inspect before retrying.")
                                   : Unsupported();
            }
            Finish(r,result);
        }

        void ReadInput() {
            try {
                string line;
                var decoder = Serializer();
                while ((line = Console.ReadLine()) != null) {
                    var frame = decoder.Deserialize<Map>(line);
                    if (S(frame,"method") == "cancel") {
                        Request target;
                        var id = Convert.ToInt64(((Map)frame["params"])["target"]);
                        if (active.TryGetValue(id,out target)) {
                            target.Cancelled = true;
                            inbox.Add(delegate { Finish(target,null); });
                        }
                    } else {
                        var request = new Request(frame);
                        if (!active.TryAdd(request.Id,request)) break;
                        if (request.Op == "wait") {
                            request.Expiry = new Timer(ExpireWait,request,Timeout.Infinite,Timeout.Infinite);
                            request.Expiry.Change(Math.Max(0L,request.Deadline-clock.ElapsedMilliseconds),Timeout.Infinite);
                        }
                        inbox.Add(delegate { Dispatch(request); });
                    }
                }
            } catch (Exception) {
                // Lost or malformed parent pipe: never process an outstanding write.
            } finally {
                foreach (Request r in active.Values) r.Cancelled = true;
                inbox.Add(delegate { stopping = true; });
            }
        }

        void Loop() {
            new Thread(ReadInput) { IsBackground=true }.Start();
            try {
                while (!stopping) {
                    // No timer-driven tree polling. Only callbacks, commands, and one
                    // deadline check for providers that fail to raise a final event.
                    long next = Int64.MaxValue;
                    foreach (Request r in new List<Request>(waits.Values)) {
                        if (r.VerifyAt <= clock.ElapsedMilliseconds) Dispatch(r);
                        if (waits.ContainsKey(r.Id)) next = Math.Min(next,r.VerifyAt);
                    }
                    if (stopping) break;
                    Action work;
                    int ms = next == Int64.MaxValue ? -1 : (int)Math.Max(0,next-clock.ElapsedMilliseconds);
                    if (inbox.TryTake(out work,ms)) work();
                }
            } finally {
                foreach (Request r in new List<Request>(waits.Values)) Detach(r);
                client.RemoveAllEventHandlers();
            }
        }

        public static void Run() {
            try { SetThreadDpiAwarenessContext(new IntPtr(-4)); } catch (EntryPointNotFoundException) {}
            new Worker().Loop();
        }
    }
}
'@
[WinGuiSidecar.Worker]::Run()
