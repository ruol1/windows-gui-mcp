"""
Full-featured Win32 SendInput keyboard & mouse engine (zero external dependencies).

Provides capabilities beyond agent-desktop's restricted key/mouse layer:
  - Complete keyboard support: all OEM punctuation (=, +, -, /, ., ,, ;, ', [, ], \\, `),
    Numpad keys, PrintScreen, Insert, Apps/Menu, F1-F24, Media/Volume/Browser keys.
  - Independent key_down / key_up hold-and-release & key repeat / hold_ms.
  - Direct Unicode typing (KEYEVENTF_UNICODE) including CJK & UTF-16 surrogate-pair Emoji
    without touching the Windows clipboard (for password fields, RDP, terminals, games).
  - Modifier-assisted mouse actions (Ctrl/Shift/Alt + Click, Scroll, Drag).
  - Independent mouse_move / mouse_down / mouse_up (left, right, middle, x1, x2).
  - Smooth multi-point polyline/curve drag (mouse_drag_path) with virtual-desktop DPI accuracy.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import threading
import time
from dataclasses import dataclass, field
from contextlib import contextmanager
from typing import Iterable

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# Prefer Per-Monitor V2 DPI awareness so GetSystemMetrics & SendInput match physical pixels.
try:
    _set_dpi_ctx = user32.SetProcessDpiAwarenessContext
    _set_dpi_ctx.argtypes = [ctypes.c_void_p]
    _set_dpi_ctx.restype = wintypes.BOOL
    _set_dpi_ctx(ctypes.c_void_p(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
except Exception:
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass

# ---------------------------------------------------------------------------
# Win32 SendInput structures (exact 32/64-bit Windows ABI layout)
# ---------------------------------------------------------------------------
ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

XBUTTON1 = 0x0001
XBUTTON2 = 0x0002

WHEEL_DELTA = 120

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

MAPVK_VK_TO_VSC = 0


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_u",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_u", _INPUT_UNION),
    ]


_send_input = user32.SendInput
_send_input.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
_send_input.restype = wintypes.UINT

_map_virtual_key = user32.MapVirtualKeyW
_map_virtual_key.argtypes = [wintypes.UINT, wintypes.UINT]
_map_virtual_key.restype = wintypes.UINT

_vk_key_scan = user32.VkKeyScanW
_vk_key_scan.argtypes = [wintypes.WCHAR]
_vk_key_scan.restype = ctypes.c_short

_get_system_metrics = user32.GetSystemMetrics
_get_system_metrics.argtypes = [ctypes.c_int]
_get_system_metrics.restype = ctypes.c_int

_get_cursor_pos = user32.GetCursorPos
_get_cursor_pos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_get_cursor_pos.restype = wintypes.BOOL

_set_cursor_pos = user32.SetCursorPos
_set_cursor_pos.argtypes = [ctypes.c_int, ctypes.c_int]
_set_cursor_pos.restype = wintypes.BOOL


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


_get_last_input_info = user32.GetLastInputInfo
_get_last_input_info.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
_get_last_input_info.restype = wintypes.BOOL

_get_tick_count = kernel32.GetTickCount
_get_tick_count.argtypes = []
_get_tick_count.restype = wintypes.DWORD

_LAST_AI_INPUT_TICK: int = 0
_LAST_AI_INPUT_MONO: float = 0.0


def get_tick_count() -> int:
    """Return current 32-bit Win32 tick count in milliseconds (same clock as GetLastInputInfo)."""
    try:
        return int(_get_tick_count()) & 0xFFFFFFFF
    except Exception:
        return 0


def get_system_last_input_tick() -> int:
    """Return Win32 GetLastInputInfo().dwTime (ms tick of last mouse/keyboard input), or 0 on error."""
    try:
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if _get_last_input_info(ctypes.byref(info)):
            return int(info.dwTime) & 0xFFFFFFFF
    except Exception:
        pass
    return 0


def _tick_diff_ms(later_tick: int, earlier_tick: int) -> int:
    """Unsigned 32-bit wrap-safe difference (later - earlier) in ms; negative if earlier is ahead."""
    diff = (int(later_tick) - int(earlier_tick)) & 0xFFFFFFFF
    if diff >= 0x80000000:
        return diff - 0x100000000
    return diff


def mark_ai_input() -> int:
    """Record timestamp of an AI-injected keyboard/mouse action to distinguish it from real user input."""
    global _LAST_AI_INPUT_TICK, _LAST_AI_INPUT_MONO
    tick = get_system_last_input_tick() or get_tick_count()
    _LAST_AI_INPUT_TICK = int(tick) & 0xFFFFFFFF
    _LAST_AI_INPUT_MONO = time.monotonic()
    return _LAST_AI_INPUT_TICK


def last_ai_input_info() -> tuple[int, float]:
    """Return (last_ai_tick_ms, last_ai_monotonic_s)."""
    return _LAST_AI_INPUT_TICK, _LAST_AI_INPUT_MONO


def has_real_user_input_since(
    since_tick: int,
    *,
    ai_grace_ms: int = 120,
    max_age_ms: int | None = None,
) -> tuple[bool, int, int]:
    """
    Determine whether real (non-AI-injected) physical mouse/keyboard input occurred after `since_tick`.
    Returns (is_real_user_input, last_input_tick, age_ms).
    """
    last_tick = get_system_last_input_tick()
    now_tick = get_tick_count()
    if not last_tick:
        return False, 0, 0
    age_ms = max(0, _tick_diff_ms(now_tick, last_tick))
    if since_tick and _tick_diff_ms(last_tick, since_tick) <= 0:
        return False, last_tick, age_ms
    if _LAST_AI_INPUT_TICK and _tick_diff_ms(last_tick, _LAST_AI_INPUT_TICK) <= int(ai_grace_ms):
        return False, last_tick, age_ms
    if max_age_ms is not None and age_ms > int(max_age_ms):
        return False, last_tick, age_ms
    return True, last_tick, age_ms


def ms_since_last_real_user_input(
    *,
    since_tick: int = 0,
    ai_grace_ms: int = 120,
) -> int | None:
    """
    Return milliseconds elapsed since the most recent real user input strictly newer than both
    `since_tick` and the last AI-injected input (+ ai_grace_ms). Returns None if no such input exists.
    """
    ok, _tick, age_ms = has_real_user_input_since(since_tick, ai_grace_ms=ai_grace_ms, max_age_ms=None)
    return age_ms if ok else None


# ---------------------------------------------------------------------------
# Complete Virtual-Key Table & Modifier Normalization
# ---------------------------------------------------------------------------
MODIFIER_ALIASES: dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "lctrl": "lctrl",
    "lcontrol": "lctrl",
    "rctrl": "rctrl",
    "rcontrol": "rctrl",
    "shift": "shift",
    "lshift": "lshift",
    "rshift": "rshift",
    "alt": "alt",
    "option": "alt",
    "menu": "alt",
    "lalt": "lalt",
    "ralt": "ralt",
    "win": "win",
    "lwin": "lwin",
    "rwin": "rwin",
    "cmd": "win",
    "command": "win",
    "super": "win",
    "meta": "win",
}

VK_MAP: dict[str, int] = {
    # Modifiers
    "ctrl": 0x11,
    "lctrl": 0xA2,
    "rctrl": 0xA3,
    "shift": 0x10,
    "lshift": 0xA0,
    "rshift": 0xA1,
    "alt": 0x12,
    "lalt": 0xA4,
    "ralt": 0xA5,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
    # Control / Editing / Navigation
    "backspace": 0x08,
    "back": 0x08,
    "tab": 0x09,
    "clear": 0x0C,
    "return": 0x0D,
    "enter": 0x0D,
    "pause": 0x13,
    "capslock": 0x14,
    "caps": 0x14,
    "escape": 0x1B,
    "esc": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "select": 0x29,
    "print": 0x2A,
    "printscreen": 0x2C,
    "prtsc": 0x2C,
    "prtscn": 0x2C,
    "snapshot": 0x2C,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "forwarddelete": 0x2E,
    "help": 0x2F,
    "apps": 0x5D,
    "contextmenu": 0x5D,
    "menu_key": 0x5D,
    "sleep": 0x5F,
    # Locks
    "numlock": 0x90,
    "scrolllock": 0x91,
    # Numpad
    "numpad0": 0x60,
    "numpad1": 0x61,
    "numpad2": 0x62,
    "numpad3": 0x63,
    "numpad4": 0x64,
    "numpad5": 0x65,
    "numpad6": 0x66,
    "numpad7": 0x67,
    "numpad8": 0x68,
    "numpad9": 0x69,
    "numpad_multiply": 0x6A,
    "multiply": 0x6A,
    "numpad_add": 0x6B,
    "add": 0x6B,
    "numpad_separator": 0x6C,
    "numpad_subtract": 0x6D,
    "subtract": 0x6D,
    "numpad_decimal": 0x6E,
    "decimal": 0x6E,
    "numpad_divide": 0x6F,
    "divide": 0x6F,
    "numpad_enter": 0x0D,
    # OEM Punctuation (US keyboard standard VKs; shifted symbols handled via VkKeyScanW too)
    ";": 0xBA,
    "semicolon": 0xBA,
    "=": 0xBB,
    "equal": 0xBB,
    "equals": 0xBB,
    ",": 0xBC,
    "comma": 0xBC,
    "-": 0xBD,
    "minus": 0xBD,
    "hyphen": 0xBD,
    ".": 0xBE,
    "period": 0xBE,
    "dot": 0xBE,
    "/": 0xBF,
    "slash": 0xBF,
    "`": 0xC0,
    "backtick": 0xC0,
    "grave": 0xC0,
    "[": 0xDB,
    "lbracket": 0xDB,
    "leftbracket": 0xDB,
    "\\": 0xDC,
    "backslash": 0xDC,
    "]": 0xDD,
    "rbracket": 0xDD,
    "rightbracket": 0xDD,
    "'": 0xDE,
    "quote": 0xDE,
    "apostrophe": 0xDE,
    # Browser & Media keys
    "browser_back": 0xA6,
    "browser_forward": 0xA7,
    "browser_refresh": 0xA8,
    "browser_stop": 0xA9,
    "browser_search": 0xAA,
    "browser_favorites": 0xAB,
    "browser_home": 0xAC,
    "volume_mute": 0xAD,
    "mute": 0xAD,
    "volume_down": 0xAE,
    "volume_up": 0xAF,
    "media_next": 0xB0,
    "media_prev": 0xB1,
    "media_stop": 0xB2,
    "media_play_pause": 0xB3,
    "play_pause": 0xB3,
}

# Letters a-z and digits 0-9
for _ch in "abcdefghijklmnopqrstuvwxyz":
    VK_MAP[_ch] = ord(_ch.upper())
for _ch in "0123456789":
    VK_MAP[_ch] = ord(_ch)
# Function keys F1-F24
for _n in range(1, 25):
    VK_MAP[f"f{_n}"] = 0x6F + _n

# Virtual keys that require KEYEVENTF_EXTENDEDKEY on Windows
EXTENDED_VKS: set[int] = {
    0xA3,  # VK_RCONTROL
    0xA5,  # VK_RMENU
    0x5B,  # VK_LWIN
    0x5C,  # VK_RWIN
    0x5D,  # VK_APPS
    0x21,  # VK_PRIOR (PageUp)
    0x22,  # VK_NEXT (PageDown)
    0x23,  # VK_END
    0x24,  # VK_HOME
    0x25,  # VK_LEFT
    0x26,  # VK_UP
    0x27,  # VK_RIGHT
    0x28,  # VK_DOWN
    0x2C,  # VK_SNAPSHOT (PrintScreen)
    0x2D,  # VK_INSERT
    0x2E,  # VK_DELETE
    0x6F,  # VK_DIVIDE
    0x90,  # VK_NUMLOCK
    0xA6, 0xA7, 0xA8, 0xA9, 0xAA, 0xAB, 0xAC,  # Browser
    0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB2, 0xB3,  # Media / Volume
}

# Basic keys supported natively by agent-desktop.exe (used to decide when to route directly here)
AGENT_DESKTOP_BASIC_KEYS: set[str] = (
    set("abcdefghijklmnopqrstuvwxyz0123456789")
    | {f"f{n}" for n in range(1, 13)}
    | {
        "return", "escape", "tab", "space", "delete", "forwarddelete",
        "home", "end", "pageup", "pagedown", "left", "right", "up", "down",
        "cmd", "shift", "alt", "ctrl",
    }
)


def is_basic_agent_desktop_combo(combo: str) -> bool:
    """Return True only if agent-desktop.exe natively supports every token in `combo`."""
    raw = combo.strip()
    if not raw or raw == "+" or raw.endswith("++"):
        return False
    parts = [p.strip().lower() for p in raw.split("+")]
    return bool(parts) and all(p in AGENT_DESKTOP_BASIC_KEYS for p in parts)


def _send_inputs(items: list[INPUT]) -> int:
    if not items:
        return 0
    arr = (INPUT * len(items))(*items)
    sent = _send_input(len(items), arr, ctypes.sizeof(INPUT))
    if sent != len(items):
        err = ctypes.get_last_error()
        exc = ctypes.WinError(err) if err else RuntimeError(f"SendInput sent {sent}/{len(items)} events.")
        exc.sent = int(sent)
        raise exc
    mark_ai_input()
    return int(sent)


def _kb_input(vk: int, key_up: bool = False, extended: bool | None = None) -> INPUT:
    ext = (vk in EXTENDED_VKS) if extended is None else extended
    scan = int(_map_virtual_key(vk, MAPVK_VK_TO_VSC)) & 0xFFFF
    flags = 0
    if ext:
        flags |= KEYEVENTF_EXTENDEDKEY
    if key_up:
        flags |= KEYEVENTF_KEYUP
    return INPUT(
        type=INPUT_KEYBOARD,
        ki=KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0),
    )


def _resolve_single_key(token: str) -> tuple[int, list[int], bool]:
    """
    Resolve a single key token into (vk, implied_modifier_vks, is_extended).
    Supports named keys, OEM punctuation, Numpad, Media keys, and shifted ASCII chars via VkKeyScanW.
    """
    raw = token.strip()
    if not raw:
        raise ValueError("Empty key token.")
    low = raw.lower()
    if low == "plus":
        raw = "+"
        low = "+"
    if low == "numpad_enter":
        return 0x0D, [], True
    if low in MODIFIER_ALIASES:
        canonical = MODIFIER_ALIASES[low]
        vk = VK_MAP[canonical]
        return vk, [], vk in EXTENDED_VKS
    if low in VK_MAP:
        vk = VK_MAP[low]
        return vk, [], vk in EXTENDED_VKS
    if len(raw) == 1:
        vk_scan = int(_vk_key_scan(raw))
        if vk_scan != -1:
            vk = vk_scan & 0xFF
            shift_state = (vk_scan >> 8) & 0xFF
            implied: list[int] = []
            if shift_state & 1:
                implied.append(VK_MAP["shift"])
            if shift_state & 2:
                implied.append(VK_MAP["ctrl"])
            if shift_state & 4:
                implied.append(VK_MAP["alt"])
            return vk, implied, vk in EXTENDED_VKS
    raise ValueError(f"Unsupported key token: {token!r}")


def parse_key_combo(combo: str) -> tuple[list[int], int, bool]:
    """
    Parse a key combo string such as 'ctrl+c', 'shift+=', 'ctrl++', '+', 'win+.', 'ctrl+shift+/'
    into (modifier_vks, main_vk, main_is_extended).
    """
    raw = combo.strip()
    if not raw:
        raise ValueError("Provide a non-empty key or shortcut combo.")

    if raw == "+":
        mod_tokens: list[str] = []
        main_token = "+"
    elif raw.endswith("++"):
        prefix = raw[:-2]
        mod_tokens = [p.strip() for p in prefix.split("+") if p.strip()]
        main_token = "+"
    else:
        parts = [p.strip() for p in raw.split("+")]
        if any(p == "" for p in parts):
            raise ValueError(f"Invalid key combo syntax: {combo!r}")
        mod_tokens = parts[:-1]
        main_token = parts[-1]

    mod_vks: list[int] = []
    for mt in mod_tokens:
        ml = mt.lower()
        if ml not in MODIFIER_ALIASES:
            raise ValueError(f"Unknown modifier {mt!r} in combo {combo!r}. Use ctrl, shift, alt, or win.")
        vk = VK_MAP[MODIFIER_ALIASES[ml]]
        if vk not in mod_vks:
            mod_vks.append(vk)

    main_vk, implied_mods, is_ext = _resolve_single_key(main_token)
    for ivk in implied_mods:
        if ivk not in mod_vks:
            mod_vks.append(ivk)

    return mod_vks, main_vk, is_ext


def resolve_modifier_vks(modifiers: Iterable[str] | None) -> list[int]:
    if not modifiers:
        return []
    out: list[int] = []
    for m in modifiers:
        ml = str(m).strip().lower()
        if not ml:
            continue
        if ml not in MODIFIER_ALIASES:
            raise ValueError(f"Unknown modifier: {m!r}. Valid modifiers: ctrl, shift, alt, win.")
        vk = VK_MAP[MODIFIER_ALIASES[ml]]
        if vk not in out:
            out.append(vk)
    return out


# ---------------------------------------------------------------------------
# Public Keyboard API
# ---------------------------------------------------------------------------
def validate_key_action(key, action, repeat, hold_ms):
    if not isinstance(key, str) or not key.strip() or len(key.strip()) > 64:
        raise ValueError("Provide a key or shortcut such as ctrl+c.")
    if type(repeat) is not int or not 1 <= repeat <= 50:
        raise ValueError("repeat must be an integer between 1 and 50.")
    if type(hold_ms) is not int or not 0 <= hold_ms <= 10000:
        raise ValueError("hold_ms must be an integer between 0 and 10000.")
    if action == "press":
        return parse_key_combo(key)
    if action not in ("down", "up") or repeat != 1 or hold_ms:
        raise ValueError("Use press for repeats or holds, or down/up for one key.")
    return _resolve_single_key(key)


_request_owner = globals().get("_request_owner") or threading.local()


@dataclass(eq=False)
class _Flight:
    active: bool = True
    admitted: tuple | None = None
    claimed: bool = False


_INPUT_IN_USE = (object(),)


def capture_inputs(session_id, *, nonblocking=False):
    """Keep strong references so even a same-key replacement is distinguishable."""
    if not _KEY_LOCK.acquire(blocking=not nonblocking):
        return _INPUT_IN_USE
    try:
        # Button modifiers share the button's lifetime and its flight.
        keys = (item for item in _HELD_KEYS.values()
                if item[0] == session_id and not isinstance(item[1], _ButtonHold))
        return tuple(keys) + tuple(hold for hold in _HELD_BUTTONS.values() if hold.session_id == session_id)
    finally:
        _KEY_LOCK.release()


def admission_current(session_id):
    flight = _flight()
    if flight is None:
        return True
    if flight.admitted is _INPUT_IN_USE:
        return False
    actual = capture_inputs(session_id, nonblocking=True)
    if actual is _INPUT_IN_USE:
        return False
    if flight.claimed:
        # An action may yield its lease between steps. Never adopt a new
        # DOWN from another request which finished while this one waited.
        return all(getattr(item, "flight", None) is flight for item in actual)
    return len(actual) == len(flight.admitted) and all(
        a is b for a, b in zip(actual, flight.admitted))


def _flight():
    return getattr(_request_owner, "flight", None)


def _peer_hold(item):
    origin = getattr(item, "flight", None)
    return bool(origin and origin.active and origin is not _flight())


class _HeldKey(tuple):
    """Only an explicit DOWN can be continued by a later request."""

    def __new__(cls, session_id, scope, *, temporary=False):
        entry = super().__new__(cls, (session_id, scope))
        entry.flight = _flight()
        entry.temporary = temporary
        entry.closing = False
        return entry

    def releasable(self):
        return (not self.temporary or self.closing) and not _peer_hold(self)


@contextmanager
def input_request(session_id, scope_provider, check, *, admitted=None, check_activation=None):
    """Supply ownership to legacy helpers without changing their public API."""
    previous = getattr(_request_owner, "current", None)
    root = _flight() is None
    if root:
        initial = capture_inputs(session_id, nonblocking=True) if admitted is None else admitted
        _request_owner.flight = _Flight(admitted=initial)
    _request_owner.current = session_id, scope_provider, check, check_activation or check
    try:
        yield
    finally:
        if root:
            _request_owner.flight.active = False
            _request_owner.flight = None
        _request_owner.current = previous


def check_request():
    """Called immediately before a non-keyboard side effect in the current request."""
    request = getattr(_request_owner, "current", None)
    if request and request[2] is not None:
        request[2]()


def check_activation():
    """Activation itself changes the foreground. Still honour cancellation and deadlines."""
    request = getattr(_request_owner, "current", None)
    if request and request[3] is not None:
        request[3]()


def _input_defaults(session_id, scope, check):
    current = getattr(_request_owner, "current", None)
    if current is None:
        return session_id or "default", scope, check
    sid, scope_provider, edge, _ = current
    return (session_id or sid, scope if scope is not None else scope_provider(), check or edge)


def press_key(combo: str, repeat: int = 1, hold_ms: int = 0, *,
              cancel_check=None, verify_target=None, session_id=None, scope=None, check_edge=None) -> dict:
    """Check the original recipient before each down. Releases never depend on focus."""
    session_id, scope, check_edge = _input_defaults(session_id, scope, check_edge)
    mod_vks, main_vk, main_ext = validate_key_action(combo, "press", repeat, hold_ms)
    with _KEY_LOCK:
        if (input_blocked(session_id) or _held_identity(main_vk, main_ext) in _HELD_KEYS
                or any(sid != session_id for sid, _ in _HELD_KEYS.values())):
            return _key_error("KEY_BUSY")
        needed = _new_modifiers(mod_vks)
    down = _kb_input(main_vk, extended=main_ext)

    owner = _HeldKey(session_id, scope, temporary=True)

    def release(keys):
        return _release_owned_keys(owner, keys)

    held = []
    completed = 0
    error = None

    def valid():
        if cancel_check:
            cancel_check()
        return verify_target is None or verify_target()

    def wait_for_release():
        if not hold_ms:
            return True
        deadline = time.monotonic() + hold_ms / 1000.0
        while valid():
            left = deadline - time.monotonic()
            if left <= 0:
                return True
            time.sleep(min(.025, left) if cancel_check or verify_target else left)
        return False

    def send_down(item):
        if not valid():
            return "TARGET_CHANGED"
        with _KEY_LOCK:
            if check_edge:
                check_edge()
            try:
                _tracked_key_down(item, owner)
            except (OSError, RuntimeError):
                return "ACTION_UNCERTAIN"
        return None

    try:
        for vk in needed:
            error = send_down(_kb_input(vk))
            if error:
                break
            held.append((vk, vk in EXTENDED_VKS))
        while not error and completed < repeat:
            error = send_down(down)
            if error:
                break
            try:
                if not wait_for_release():
                    error = "TARGET_CHANGED"
            finally:
                if not release([(main_vk, main_ext)]):
                    error = "ACTION_UNCERTAIN"
            if not error:
                completed += 1
                if completed < repeat:
                    time.sleep(.025)
    finally:
        if held and not release(held):
            error = "ACTION_UNCERTAIN"
    if error:
        return {"ok": False, "error_code": error, "do_not_retry": True, "count": completed,
                "error": "Key target changed." if error == "TARGET_CHANGED" else "Key input not confirmed."}

    return {
        "ok": True,
        "engine": "win32_sendinput",
        "action": "press",
        "key": combo,
        "vk": main_vk,
        "modifiers_vk": mod_vks,
        "repeat": repeat,
        "hold_ms": hold_ms,
    }


# Physical key state is global. Remember only the virtual keys this process
# actually held, with a session and a short-lived operation identity for cleanup.
_KEY_LOCK = threading.RLock()
_HELD_KEYS = {}
_HELD_BUTTONS = {}


# Generic Ctrl, Alt and Shift are dispatched as their left-hand keys.
# Preserve the exact VK for the UP but compare physical identities.
_LEFT_ALIAS = {0xA2: 0x11, 0xA0: 0x10, 0xA4: 0x12}


def _held_identity(vk, ext):
    if vk in _LEFT_ALIAS or vk in _LEFT_ALIAS.values():
        for key in _HELD_KEYS:
            if key[1] == ext and _LEFT_ALIAS.get(key[0], key[0]) == _LEFT_ALIAS.get(vk, vk):
                return key
    return vk, ext


def _new_modifiers(vks):
    taken = {_LEFT_ALIAS.get(vk, vk) for vk, _ in _HELD_KEYS}
    result = []
    for vk in vks:
        label = _LEFT_ALIAS.get(vk, vk)
        if label not in taken:
            result.append(vk)
            taken.add(label)
    return result


def has_held_keys() -> bool:
    return bool(_HELD_KEYS)


def _key_error(code="ACTION_UNCERTAIN"):
    return {"ok": False, "do_not_retry": True, "error_code": code, "count": 0,
            "error": "A required key is already held." if code == "KEY_BUSY" else "Key input not confirmed."}


def _tracked_key_down(item, owner):
    identity = (item.ki.wVk, bool(item.ki.dwFlags & KEYEVENTF_EXTENDEDKEY))
    with _KEY_LOCK:
        try:
            _send_inputs([item])
        except (OSError, RuntimeError) as exc:
            if getattr(exc, "sent", 0):
                _HELD_KEYS.setdefault(identity, owner)
            raise
        _HELD_KEYS.setdefault(identity, owner)


def _release_owned_keys(owner, keys):
    with _KEY_LOCK:
        # A delayed finally cannot release an identical key pressed after cancellation.
        return _release_keys([key for key in keys if _HELD_KEYS.get(key) is owner])


def key_down(key: str, *, session_id="default", scope=None, check_edge=None) -> dict:
    """Hold down a single key (pair with key_up to release)."""
    vk, _, ext = _resolve_single_key(key)
    with _KEY_LOCK:
        if input_blocked(session_id) or _HELD_BUTTONS or any(sid != session_id for sid, _ in _HELD_KEYS.values()):
            return _key_error("KEY_BUSY")
        if _held_identity(vk, ext) in _HELD_KEYS:
            return _key_error("KEY_BUSY")
        if check_edge:
            check_edge()
        try:
            _tracked_key_down(_kb_input(vk, extended=ext), _HeldKey(session_id, scope))
        except (OSError, RuntimeError):
            return _key_error()
    return {"ok": True, "engine": "win32_sendinput", "action": "key_down", "key": key, "vk": vk}


def key_up(key: str, *, session_id="default", paired_only=False, scope=None) -> dict | None:
    """A matching release is cleanup, even if the original target no longer exists."""
    vk, _, ext = _resolve_single_key(key)
    with _KEY_LOCK:
        vk, ext = _held_identity(vk, ext)
        current = _HELD_KEYS.get((vk, ext))
        if not current:
            if paired_only:
                return None
            return {"ok": False, "do_not_retry": True, "count": 0, "error_code": "NO_HELD_KEY",
                    "error": "No matching key down for this session."}
        if current[0] != session_id or not isinstance(current, _HeldKey) or not current.releasable():
            return _key_error("KEY_BUSY")
        if current and scope is not None:
            # This call takes responsibility for an earlier press if UP fails.
            _HELD_KEYS[(vk, ext)] = _HeldKey(session_id, scope)
        if not _release_keys([(vk, ext)]):
            return _key_error()
    return {"ok": True, "engine": "win32_sendinput", "action": "key_up", "key": key, "vk": vk}


def _release_keys(keys, *, pending_owner=None):
    # Preserve a failed UP for scope or emergency cleanup. A successful
    # compensating UP still reports uncertainty, but must never be replayed.
    clean = True
    for vk, ext in reversed(keys):
        remaining = []
        if not _release_inputs([_kb_input(vk, True, ext)], remaining):
            clean = False
        if pending_owner is None and not remaining:
            _HELD_KEYS.pop((vk, ext), None)
        elif remaining:
            item = _HELD_KEYS.get((vk, ext), pending_owner)
            if item and not isinstance(item[1], _ButtonHold):
                if not isinstance(item, _HeldKey):
                    item = _HELD_KEYS[(vk, ext)] = _HeldKey(*item)
                item.closing = True
    return clean


def release_key_scope(scope, *, end_session=None, buttons_only=False) -> bool:
    with _KEY_LOCK:
        # Release buttons before keys. Button-owned modifiers are released
        # with their button, never again by the outer scope.
        keys = [] if buttons_only else [
            key for key, (sid, token) in _HELD_KEYS.items()
            if not isinstance(token, _ButtonHold) and (token is scope or sid == end_session)]
        clean = True
        for name, hold in list(_HELD_BUTTONS.items()):
            if (hold.scope is scope or hold.session_id == end_session) and not _release_button(name):
                clean = False
        return _release_keys(keys) and clean


def capture_release(session_id, action, params, *, guard_gesture=False):
    """Snapshot the exact UP counterpart before validating a batch/script step.

    A malformed UP must never turn the next key into a shortcut. Compensation
    cannot release an identical key or button acquired by a later operation.
    """
    value = params.get("action", "press" if action == "press" else "click")
    up = isinstance(value, str) and value.strip().casefold() == "up"
    keyboard = action == "key_up" or (action == "press" and (guard_gesture or value not in ("press", "down")))
    mouse = action == "mouse_up" or (action == "mouse_click" and (guard_gesture or value not in ("click", "move", "down")))
    if not keyboard and not mouse:
        return None
    key = owner = button = None
    with _KEY_LOCK:
        if not has_held_inputs(session_id):
            return None
        if not admission_current(session_id):
            return lambda **kw: False if kw.get("mark_only") else _key_error("KEY_BUSY")
        if keyboard and (up or action == "key_up"):
            try:
                vk, _, ext = _resolve_single_key(params.get("key"))
                key = _held_identity(vk, ext)
                item = _HELD_KEYS.get(key)
                if isinstance(item, _HeldKey) and item[0] == session_id and item.releasable():
                    owner = item
            except Exception:
                # Unsupported characters and bad tokens still require a stop.
                pass
        elif mouse and (up or action == "mouse_up"):
            name = params.get("button", "left")
            item = _HELD_BUTTONS.get(name.lower().strip()) if isinstance(name, str) else None
            if item and item.session_id == session_id and not _peer_hold(item):
                button = item

    def abort(*, mark_only=False):
        with _KEY_LOCK:
            key_live = owner is not None and _HELD_KEYS.get(key) is owner and not _peer_hold(owner)
            button_live = (button is not None and not _peer_hold(button)
                           and any(h is button for h in _HELD_BUTTONS.values()))
            if mark_only:
                # Invalid wire requests must not inject an UP before validation.
                if key_live:
                    owner.closing = True
                if button_live:
                    button.closing = True
                return key_live or button_live
            clean = True
            if key_live:
                clean = _release_keys([key])
            if button_live:
                clean = release_held(button)
        message = ("Stopped after an invalid input release. Check the held input before continuing."
                   if clean else "Could not confirm release of held input.")
        return {"ok": False, "do_not_retry": True, "retryable": False, "partial_execution": True,
                "error_code": "INPUT_PAIR_INTERRUPTED" if clean else "ACTION_UNCERTAIN",
                "message": message, "error": message}
    return abort


def release_session_inputs(session_id) -> bool:
    return release_key_scope(object(), end_session=session_id)


def _effective_unicode_delay_ms(text: str, delay_ms: int) -> int:
    """
    Auto-pace non-ASCII / CJK text when delay_ms=0 so Qt/Electron/IME message queues
    never drop or transpose characters from an atomic multi-character SendInput burst.
    """
    if delay_ms > 0:
        return int(delay_ms)
    if any(ord(ch) > 127 for ch in text):
        return 5
    return 0


def _release_partial_text(events, sent, session_id, scope):
    # SendInput reports the length of the delivered prefix. Never repeat a DOWN.
    pending = {}
    for item in events[:sent]:
        key = item.ki
        token = (key.wVk, key.wScan)
        if key.dwFlags & KEYEVENTF_KEYUP:
            pending.pop(token, None)
        else:
            pending[token] = key.dwFlags
    for (vk, scan), flags in pending.items():
        if flags & KEYEVENTF_UNICODE:
            up = KEYBDINPUT(wVk=0, wScan=scan, dwFlags=flags | KEYEVENTF_KEYUP)
            _release_inputs([INPUT(type=INPUT_KEYBOARD, ki=up)])
        else:
            with _KEY_LOCK:
                _release_keys([(vk, bool(flags & KEYEVENTF_EXTENDEDKEY))], pending_owner=(session_id, scope))


def type_unicode(
    text: str,
    delay_ms: int = 0,
    press_enter: bool = False,
    cancel_check=None,
    *,
    before_send=None,
    on_sent=None,
    session_id=None,
    scope=None,
) -> dict:
    """
    Type exact Unicode text (ASCII, Chinese/CJK, and surrogate-pair Emoji) directly via
    Win32 SendInput KEYEVENTF_UNICODE without touching the Windows clipboard.
    Auto-paces non-ASCII/CJK characters (5ms/char when delay_ms=0) to prevent IME/Qt queue drops.
    """
    if not text or len(text) > 16000 or "\x00" in text:
        raise ValueError("Provide 1-16000 Unicode characters without a null character.")
    if not 0 <= delay_ms <= 500:
        raise ValueError("delay_ms must be between 0 and 500.")

    session_id, scope, edge = _input_defaults(session_id, scope, None)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    effective_delay_ms = _effective_unicode_delay_ms(normalized, delay_ms)
    char_count = 0

    def _emit_batch(events: list[INPUT]):
        if events:
            if before_send:
                before_send()
            with _KEY_LOCK:
                if edge:
                    edge()
                try:
                    _send_inputs(events)
                except (OSError, RuntimeError) as exc:
                    _release_partial_text(events, getattr(exc, "sent", 0), session_id, scope)
                    raise
            if on_sent:
                on_sent(char_count)

    def wait(seconds):
        if not cancel_check or seconds <= .025:
            time.sleep(seconds)
            return
        until = time.monotonic() + seconds
        while (left := until - time.monotonic()) > 0:
            time.sleep(min(left, .025))
            cancel_check()

    batch: list[INPUT] = []
    for ch in normalized:
        if cancel_check is not None:
            cancel_check()
        char_count += 1
        if ch == "\n":
            ev = [_kb_input(0x0D, False, False), _kb_input(0x0D, True, False)]
        elif ch == "\t":
            ev = [_kb_input(0x09, False, False), _kb_input(0x09, True, False)]
        else:
            raw_u16 = ch.encode("utf-16-le")
            units = [int.from_bytes(raw_u16[i : i + 2], "little") for i in range(0, len(raw_u16), 2)]
            if len(units) == 1:
                u = units[0]
                ev = [
                    INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=u, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)),
                    INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=u, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)),
                ]
            else:
                # Astral plane character (e.g. Emoji): send surrogate pair downs followed by ups.
                hi, lo = units[0], units[1]
                ev = [
                    INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=hi, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)),
                    INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=lo, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)),
                    INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=hi, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)),
                    INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=lo, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)),
                ]
        if effective_delay_ms > 0:
            _emit_batch(ev)
            wait(effective_delay_ms / 1000.0)
        else:
            batch.extend(ev)
            if len(batch) >= 16:
                _emit_batch(batch)
                batch.clear()
                time.sleep(0.004)

    if batch:
        if cancel_check is not None:
            cancel_check()
        _emit_batch(batch)

    if press_enter:
        if cancel_check is not None:
            cancel_check()
        time.sleep(0.05)
        if cancel_check is not None:
            cancel_check()
        if before_send:
            before_send()
        if not press_key("return", hold_ms=15, cancel_check=cancel_check,
                         session_id=session_id, scope=scope).get("ok"):
            raise RuntimeError("Enter was not confirmed.")

    return {
        "ok": True,
        "engine": "win32_sendinput",
        "action": "type_unicode",
        "length": char_count,
        "effective_delay_ms": effective_delay_ms,
        "clipboard_touched": False,
        "enter_sent": press_enter,
    }


# ---------------------------------------------------------------------------
# Public Mouse API (Virtual Desktop Physical Coordinates)
# ---------------------------------------------------------------------------
_BUTTON_FLAGS: dict[str, tuple[int, int, int]] = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, 0),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP, 0),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, 0),
    "x1": (MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, XBUTTON1),
    "x2": (MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, XBUTTON2),
}


def _abs_virtual_coords(x: int, y: int, *, strict=False) -> tuple[int, int]:
    vx = _get_system_metrics(SM_XVIRTUALSCREEN)
    vy = _get_system_metrics(SM_YVIRTUALSCREEN)
    vw = _get_system_metrics(SM_CXVIRTUALSCREEN)
    vh = _get_system_metrics(SM_CYVIRTUALSCREEN)
    if strict and not (vx <= x < vx + vw and vy <= y < vy + vh):
        raise ValueError("Point is outside the current virtual desktop.")
    nx = int(round((int(x) - vx) * 65535.0 / max(1, vw - 1)))
    ny = int(round((int(y) - vy) * 65535.0 / max(1, vh - 1)))
    return max(0, min(65535, nx)), max(0, min(65535, ny))


def _move_pointer_abs(x: int, y: int, *, before_send=None):
    nx, ny = _abs_virtual_coords(x, y, strict=before_send is not None)
    if before_send is not None:
        before_send()
    # Native motion, including every point of a glide or drag, is just as
    # deadline-sensitive as the following button press. UP never moves here.
    request = getattr(_request_owner, "current", None)
    if request and request[2] is not before_send:
        request[2]()
    _send_inputs(
        [
            INPUT(
                type=INPUT_MOUSE,
                mi=MOUSEINPUT(
                    dx=nx,
                    dy=ny,
                    mouseData=0,
                    dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                    time=0,
                    dwExtraInfo=0,
                ),
            )
        ]
    )


def _button_spec(button: str) -> tuple[int, int, int]:
    bl = button.strip().lower()
    if bl not in _BUTTON_FLAGS:
        raise ValueError(f"Unsupported mouse button: {button!r}. Use left, right, middle, x1, or x2.")
    return _BUTTON_FLAGS[bl]


def get_cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    if user32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    return 0, 0


def mouse_glide_to(
    x: int,
    y: int,
    duration_ms: int = 200,
    settle_ms: int = 0,
    cancel_check=None,
) -> dict:
    """
    Smoothly glide pointer to physical screen coordinate (x, y) along an ease-out cubic curve,
    optionally pausing `settle_ms` on target before clicking so users can see the exact aim
    and press Esc to cancel before the click lands.
    Skips animation automatically for tiny distances (<24px) or duration_ms <= 0.
    """
    tx, ty = int(x), int(y)
    sx, sy = get_cursor_pos()
    dist = math.hypot(tx - sx, ty - sy)
    if duration_ms <= 0 or dist < 24.0:
        if cancel_check is not None:
            cancel_check()
        _move_pointer_abs(tx, ty)
        return {
            "ok": True,
            "engine": "win32_sendinput",
            "action": "mouse_glide",
            "steps": 1,
            "settle_ms": 0,
            "x": tx,
            "y": ty,
        }

    # Scale smoothly with distance: short hop ~110-160ms, medium/long hop full duration_ms (~200ms)
    eff_ms = max(90, min(int(duration_ms), int(round(90 + dist * 0.25))))
    steps = max(10, min(28, eff_ms // 8))
    step_s = (eff_ms / 1000.0) / steps
    for i in range(1, steps + 1):
        if cancel_check is not None:
            cancel_check()
        t = i / float(steps)
        eased = 1.0 - (1.0 - t) ** 3  # ease-out cubic
        px = int(round(sx + (tx - sx) * eased))
        py = int(round(sy + (ty - sy) * eased))
        _move_pointer_abs(px, py)
        if i < steps:
            time.sleep(step_s)

    # Interruptible pre-click settle pause after reaching target position
    actual_settle = max(0, int(settle_ms))
    if actual_settle > 0:
        deadline = time.monotonic() + (actual_settle / 1000.0)
        while True:
            if cancel_check is not None:
                cancel_check()
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            time.sleep(min(0.015, rem))

    return {
        "ok": True,
        "engine": "win32_sendinput",
        "action": "mouse_glide",
        "steps": steps,
        "settle_ms": actual_settle,
        "x": tx,
        "y": ty,
    }


def mouse_move(x: int, y: int, *, before_send=None) -> dict:
    """Move cursor smoothly to exact physical screen coordinate (x, y)."""
    if before_send is None:
        _move_pointer_abs(x, y)
    else:
        _move_pointer_abs(x, y, before_send=before_send)
    return {"ok": True, "engine": "win32_sendinput", "action": "mouse_move", "x": int(x), "y": int(y)}


@dataclass(eq=False, slots=True)
class _ButtonHold:
    session_id: str
    scope: object
    target: dict | None
    closing: bool = False
    button_released: bool = False
    flight: _Flight | None = field(default_factory=_flight)


def has_held_button():
    # Hook callbacks must not wait for the input lock during SendInput.
    return bool(_HELD_BUTTONS)


def held_button(button=None):
    with _KEY_LOCK:
        if button is None:
            return next(iter(_HELD_BUTTONS.values()), None)
        return _HELD_BUTTONS.get(button)


def claim_input():
    """Transfer an earlier DOWN to the request actually using it, under the sequence lock."""
    request = getattr(_request_owner, "current", None)
    if not request:
        return True
    sid = request[0]
    with _KEY_LOCK:
        if not admission_current(sid) or input_blocked(sid, releasing=True):
            return False
        _flight().claimed = True
        _flight().admitted = None
        for item in _HELD_KEYS.values():
            if isinstance(item, _HeldKey) and item[0] == sid:
                item.flight = _flight()
        for hold in _HELD_BUTTONS.values():
            if hold.session_id == sid:
                hold.flight = _flight()
        return True


def fence_script_input(session_id, valid):
    """A Python exception can occur while evaluating arguments, before the tool wrapper."""
    with _KEY_LOCK:
        if not has_held_inputs(session_id) or not admission_current(session_id) or not valid(session_id):
            return False
        for entry in _HELD_KEYS.values():
            if isinstance(entry, _HeldKey) and entry[0] == session_id and entry.releasable():
                entry.closing = True
        for hold in _HELD_BUTTONS.values():
            if hold.session_id == session_id and not _peer_hold(hold):
                hold.closing = True
        return True


def input_blocked(session_id, *, releasing=False):
    """Active peers and failed releases cannot be reused as modifiers."""
    with _KEY_LOCK:
        if (any(item[0] == session_id and _peer_hold(item) for item in _HELD_KEYS.values())
                or any(h.session_id == session_id and _peer_hold(h) for h in _HELD_BUTTONS.values())):
            return "KEY_BUSY"
        if not releasing and any(item[0] == session_id and getattr(item, "closing", False)
                                 for item in _HELD_KEYS.values()):
            return "ACTION_UNCERTAIN"
        return None


def has_held_inputs(session_id):
    with _KEY_LOCK:
        return (any(h.session_id == session_id for h in _HELD_BUTTONS.values())
                or any(sid == session_id for sid, _ in _HELD_KEYS.values()))


def _release_button(button):
    """Under _KEY_LOCK release only the button and keys introduced by this DOWN."""
    hold = _HELD_BUTTONS[button]
    hold.closing = True
    clean = True
    if not hold.button_released:
        _, flag, data = _button_spec(button)
        remaining = []
        up = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(mouseData=data, dwFlags=flag))
        clean = _release_inputs([up], remaining)
        hold.button_released = not remaining
    # Until the last UP is confirmed, only cleanup may use this gesture.
    keys = [key for key, (_, owner) in _HELD_KEYS.items() if owner is hold]
    clean = _release_keys(keys) and clean
    if hold.button_released and not any(key in _HELD_KEYS for key in keys):
        del _HELD_BUTTONS[button]
    return clean


def mouse_down(
    x: int | None = None, y: int | None = None,
    button: str = "left", modifiers: Iterable[str] | None = None, **kwargs,
) -> dict:
    """Share the click path up to and including the first DOWN."""
    if x is None or y is None:
        x, y = get_cursor_pos()
    return mouse_click(x, y, button=button, modifiers=modifiers, hold=True, **kwargs)


def move_held(target, x, y, check_edge):
    """A cancelled gesture or a moved pointer must never be pulled back."""
    with _KEY_LOCK:
        current = _HELD_BUTTONS.get(target["button"])
        if not current or current.target is not target or current.closing or get_cursor_pos() != target["xy"]:
            return False
        check_edge()
        if (x, y) != target["xy"]:
            _move_pointer_abs(x, y)
        return True


def release_held(entry):
    with _KEY_LOCK:
        for button, current in _HELD_BUTTONS.items():
            if current is entry and not _peer_hold(entry) and admission_current(entry.session_id):
                return _release_button(button)
        return False


def mouse_up(
    x: int | None = None, y: int | None = None,
    button: str = "left", modifiers: Iterable[str] | None = None,
    *, session_id="default", position=None,
) -> dict:
    """Never activate the old target to release a held button."""
    button = button.strip().lower()
    _button_spec(button)
    entry = held_button(button)
    if not entry or entry.session_id != session_id or _peer_hold(entry):
        return {"ok": False, "error_code": "BUTTON_BUSY" if entry else "NO_HELD_BUTTON",
                "error": "No matching mouse down for this session.", "do_not_retry": True}
    valid = True
    try:
        if entry.closing:
            valid = False  # Cleanup only. Never move a button after an invalid UP.
        elif position:
            valid = position(entry.target)
        elif x is not None and y is not None:
            _move_pointer_abs(x, y)
    finally:
        with _KEY_LOCK:
            released = _HELD_BUTTONS.get(button) is entry and _release_button(button)
    if not released or not valid:
        return {"ok": False, "do_not_retry": True, "error_code": "TARGET_CHANGED" if released else "ACTION_UNCERTAIN",
                "error": "Released in place after target change." if released else "Mouse release not fully confirmed."}
    return {"ok": True, "engine": "win32_sendinput", "action": "mouse_up", "button": button,
            "x": x, "y": y, "modifiers": list(modifiers or [])}


def mouse_click(
    x: int,
    y: int,
    button: str = "left",
    count: int = 1,
    modifiers: Iterable[str] | None = None,
    smooth_ms: int = 0,
    settle_ms: int = 0,
    cancel_check=None,
    *, verify_positioned=None, session_id=None, scope=None, hold=False, target=None, check_edge=None,
) -> dict:
    """Click a screen point. With verify_positioned the caller already moved
    the cursor. Never pull it back if the user takes over during the pause.
    """
    session_id, scope, check_edge = _input_defaults(session_id, scope, check_edge)
    if count not in (1, 2, 3):
        raise ValueError("Click count must be 1, 2, or 3.")
    if hold and count != 1:
        raise ValueError("A separate mouse down only accepts count=1.")
    button = button.strip().lower()
    down_flag, up_flag, mdata = _button_spec(button)
    mod_vks = resolve_modifier_vks(modifiers)
    with _KEY_LOCK:
        if input_blocked(session_id) or _HELD_BUTTONS or any(sid != session_id for sid, _ in _HELD_KEYS.values()):
            return _key_error("KEY_BUSY")
        mod_vks = _new_modifiers(mod_vks)

    if verify_positioned is None:
        if smooth_ms > 0:
            mouse_glide_to(x, y, duration_ms=smooth_ms, settle_ms=settle_ms, cancel_check=cancel_check)
        else:
            if cancel_check is not None:
                cancel_check()
            _move_pointer_abs(x, y, before_send=check_edge)
    time.sleep(0.012)

    def check_target():
        valid = verify_positioned()
        if cancel_check is not None:
            cancel_check()
        return valid

    def failed(code, message):
        return {"ok": False, "count": completed, "error_code": code, "error": message,
                "do_not_retry": bool(completed or held) or code == "ACTION_UNCERTAIN"}

    if cancel_check is not None:
        cancel_check()
    completed = 0
    held = []
    owner = _HeldKey(session_id, scope, temporary=True)
    pair = [INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=mdata, dwFlags=flag,
                                                  time=0, dwExtraInfo=0)) for flag in (down_flag, up_flag)]
    error = None
    try:
        for vk in mod_vks:
            if verify_positioned and not check_target():
                error = failed("TARGET_CHANGED", "The click target changed.")
                break
            if cancel_check is not None:
                cancel_check()
            with _KEY_LOCK:
                if check_edge:
                    check_edge()
                try:
                    _tracked_key_down(_kb_input(vk, False), owner)
                except (OSError, RuntimeError):
                    if not verify_positioned:
                        raise
                    error = failed("ACTION_UNCERTAIN", "Modifier input was not fully confirmed.")
                    break
                held.append(vk)
        if held:
            time.sleep(0.015)
        for i in range(count):
            if error:
                break
            if cancel_check is not None:
                cancel_check()
            if verify_positioned and not check_target():
                error = failed("TARGET_CHANGED", "The click target changed.")
                break
            if hold:
                with _KEY_LOCK:
                    if _HELD_BUTTONS:
                        return _key_error("KEY_BUSY")
                    if check_edge:
                        check_edge()
                    try:
                        _send_inputs(pair[:1])
                    except (OSError, RuntimeError) as exc:
                        if getattr(exc, "sent", 0):
                            _HELD_BUTTONS[button] = _ButtonHold(session_id, scope, target, closing=True)
                            _release_button(button)
                        error = failed("ACTION_UNCERTAIN", "Mouse down not confirmed.")
                        break
                    entry = _ButtonHold(session_id, scope, target)
                    _HELD_BUTTONS[button] = entry
                    for vk in held:
                        _HELD_KEYS[(vk, vk in EXTENDED_VKS)] = (session_id, entry)
                    held.clear()
                completed += 1
                break
            with _KEY_LOCK:
                if check_edge:
                    check_edge()
                try:
                    _send_inputs(pair)
                except (OSError, RuntimeError) as exc:
                    if getattr(exc, "sent", 0) == 1:
                        # The button went down. Keep a record if the emergency UP fails.
                        _HELD_BUTTONS[button] = _ButtonHold(session_id, scope, target, closing=True)
                        _release_button(button)
                    if not verify_positioned:
                        raise
                    error = failed("ACTION_UNCERTAIN", "Mouse input was not fully confirmed.")
                    break
            completed += 1
            if completed < count:
                time.sleep(0.045)
    finally:
        if held:
            time.sleep(0.015)
            with _KEY_LOCK:
                released = _release_owned_keys(owner, [(vk, vk in EXTENDED_VKS) for vk in held])
            if not released:
                if not verify_positioned:
                    raise RuntimeError("Modifier release was not fully confirmed.")
                error = failed("ACTION_UNCERTAIN", "Modifier release was not fully confirmed.")
    if error:
        return error

    return {
        "ok": True,
        "engine": "win32_sendinput",
        "action": "mouse_down" if hold else "mouse_click",
        "button": button,
        "count": count,
        "x": int(x),
        "y": int(y),
        "modifiers": list(modifiers or []),
    }


def _release_modifiers(owner, held: list[int]) -> bool:
    """Preserve batched key-up ordering and retain only the missing suffix."""
    with _KEY_LOCK:
        keys = [(vk, vk in EXTENDED_VKS) for vk in reversed(held)]
        keys = [k for k in keys if _HELD_KEYS.get(k) is owner]
        remaining = []
        clean = _release_inputs([_kb_input(vk, True, ext) for vk, ext in keys], remaining)
        missing = {(item.ki.wVk, bool(item.ki.dwFlags & KEYEVENTF_EXTENDEDKEY)) for item in remaining}
        for key in keys:
            if _HELD_KEYS.get(key) is owner:
                if key in missing:
                    owner.closing = True
                else:
                    del _HELD_KEYS[key]
        return clean


def _release_inputs(pending: list[INPUT], remaining=None) -> bool:
    """Attempt the remaining UP events without replaying actions or masking cancellation."""
    clean = True
    while pending:
        try:
            _send_inputs(pending)
            break
        except (OSError, RuntimeError) as exc:
            clean = False
            sent = getattr(exc, "sent", 0)
            if sent > 0:
                pending = pending[sent:]
                continue
            # When a batch makes no progress, try each remaining key once.
            for up in pending:
                try:
                    _send_inputs([up])
                except (OSError, RuntimeError):
                    if remaining is not None:
                        remaining.append(up)
            break
    return clean


def mouse_wheel(
    x: int,
    y: int,
    dx: int = 0,
    dy: int = 0,
    modifiers: Iterable[str] | None = None,
    *, cancel_check=None, verify_positioned=None, check_edge=None, session_id="default", scope=None,
) -> dict:
    """Verify the wheel target after moving, before modifiers and before each notch."""
    if blocked := input_blocked(session_id):
        return _key_error(blocked)
    mod_vks = _new_modifiers(resolve_modifier_vks(modifiers))
    owner = _HeldKey(session_id, scope, temporary=True)
    completed = 0
    held = []

    def verified():
        if cancel_check:
            cancel_check()
        valid = not verify_positioned or verify_positioned()
        if cancel_check:
            cancel_check()
        return valid

    def failed(code="ACTION_UNCERTAIN"):
        return {"ok": False, "error_code": code, "count": completed,
                "do_not_retry": bool(completed) or code == "ACTION_UNCERTAIN",
                "error": "Wheel target changed." if code == "TARGET_CHANGED" else "Wheel input not confirmed."}

    if cancel_check:
        cancel_check()
    _move_pointer_abs(x, y)
    time.sleep(0.012)
    if mod_vks and not verified():
        return failed("TARGET_CHANGED")
    error = None
    try:
        for vk in mod_vks:
            if cancel_check:
                cancel_check()
            with _KEY_LOCK:
                if check_edge:
                    check_edge()
                try:
                    _tracked_key_down(_kb_input(vk), owner)
                except (OSError, RuntimeError):
                    error = failed()
                    break
                held.append(vk)
        if held:
            time.sleep(0.015)
        for n, flag in ((dy, MOUSEEVENTF_WHEEL), (dx, MOUSEEVENTF_HWHEEL)):
            delta = ctypes.c_uint32(WHEEL_DELTA if n > 0 else -WHEEL_DELTA).value
            event = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(mouseData=delta, dwFlags=flag))
            for _ in range(abs(int(n))):
                if error:
                    break
                if not verified():
                    error = failed("TARGET_CHANGED")
                    break
                try:
                    _send_inputs([event])
                except (OSError, RuntimeError):
                    error = failed()
                    break
                completed += 1
                time.sleep(0.012)
    finally:
        if not _release_modifiers(owner, held):
            error = failed()
    if error:
        return error

    return {
        "ok": True,
        "engine": "win32_sendinput",
        "action": "mouse_wheel",
        "x": int(x),
        "y": int(y),
        "dx": int(dx),
        "dy": int(dy),
        "modifiers": list(modifiers or []),
    }


def mouse_drag_path(
    points: list[tuple[int, int]],
    duration_ms: int = 300,
    button: str = "left",
    modifiers: Iterable[str] | None = None,
    cancel_check=None,
    *, already_positioned=False, verify_positioned=None, verify_destination=None,
    check_edge=None, session_id="default", scope=None,
) -> dict:
    """
    Smoothly drag through 2 or more physical screen waypoints [(x1, y1), (x2, y2), ...].
    Distributes intermediate samples proportionally to segment length over duration_ms.
    """
    if len(points) < 2:
        raise ValueError("Provide at least 2 points for drag path.")
    if len(points) > 200:
        raise ValueError("Maximum 200 waypoints supported in a single drag path.")
    if not 50 <= duration_ms <= 10000:
        raise ValueError("duration_ms must be between 50 and 10000.")

    down_flag, up_flag, mdata = _button_spec(button)
    if blocked := input_blocked(session_id):
        return _key_error(blocked)
    mod_vks = _new_modifiers(resolve_modifier_vks(modifiers))
    owner = _HeldKey(session_id, scope, temporary=True)

    # Calculate segment lengths to distribute interpolation steps smoothly
    seg_lengths = [
        math.hypot(points[i + 1][0] - points[i][0], points[i + 1][1] - points[i][1])
        for i in range(len(points) - 1)
    ]
    total_len = sum(seg_lengths) or 1.0
    target_total_steps = max(len(points) * 4, min(180, int(duration_ms / 10)))

    interpolated: list[tuple[int, int]] = []
    for i, slen in enumerate(seg_lengths):
        x0, y0 = points[i]
        x1, y1 = points[i + 1]
        steps = max(2, int(round(target_total_steps * (slen / total_len))))
        for s in range(1, steps + 1):
            t = s / float(steps)
            interpolated.append((int(round(x0 + (x1 - x0) * t)), int(round(y0 + (y1 - y0) * t))))

    start_x, start_y = points[0]
    held = []
    pressed = False
    error = None

    def check():
        if cancel_check is not None:
            cancel_check()

    def positioned():
        check()
        ready = not verify_positioned or verify_positioned()
        check()
        return ready

    def failed(code="ACTION_UNCERTAIN"):
        return {"ok": False, "error_code": code, "do_not_retry": code == "ACTION_UNCERTAIN",
                "error": "Drag target changed." if code == "TARGET_CHANGED" else "Drag input not confirmed."}

    def mouse(flag):
        return INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(mouseData=mdata, dwFlags=flag))

    check()
    if not already_positioned:
        _move_pointer_abs(start_x, start_y)
        time.sleep(0.02)
    if not positioned():
        return failed("TARGET_CHANGED")
    try:
        for vk in mod_vks:
            check()
            with _KEY_LOCK:
                if check_edge:
                    check_edge()
                try:
                    _tracked_key_down(_kb_input(vk), owner)
                except (OSError, RuntimeError):
                    error = failed()
                    break
                held.append(vk)
        if held and not error:
            time.sleep(0.015)
            if not positioned():
                error = failed("TARGET_CHANGED")
        if not error:
            check()
            with _KEY_LOCK:
                if check_edge:
                    check_edge()
                if _HELD_BUTTONS:
                    return _key_error("BUTTON_BUSY")
                entry = _ButtonHold(session_id, scope, None, closing=True)
                try:
                    _send_inputs([mouse(down_flag)])
                    pressed = True
                except (OSError, RuntimeError) as exc:
                    pressed = bool(getattr(exc, "sent", 0))
                    error = failed()
                if pressed:
                    _HELD_BUTTONS[button] = entry
        if pressed and not error:
            time.sleep(0.025)
            per_step_s = max(0.002, duration_ms / 1000.0 / len(interpolated))
            for px, py in interpolated:
                check()
                try:
                    _move_pointer_abs(px, py)
                except (OSError, RuntimeError):
                    error = failed()
                    break
                time.sleep(per_step_s)
            if not error:
                time.sleep(0.03)
                check()
                if verify_destination and not verify_destination():
                    error = failed()
                check()
    finally:
        try:
            if pressed:
                with _KEY_LOCK:
                    if _HELD_BUTTONS.get(button) is entry and not _release_button(button):
                        error = failed()
        finally:
            if not _release_modifiers(owner, held):
                error = failed()
    if error:
        return error

    return {
        "ok": True,
        "engine": "win32_sendinput",
        "action": "drag_path",
        "button": button,
        "waypoints": [[int(x), int(y)] for x, y in points],
        "sample_count": len(interpolated),
        "duration_ms": duration_ms,
        "modifiers": list(modifiers or []),
    }


def release_all_inputs(*, active=None, session_id=None) -> dict:
    """Release only inputs we actually injected. Physical state has no owner information."""
    released_buttons = []
    with _KEY_LOCK:
        if active is not None and not active():
            return {"ok": True, "released_keys": [], "released_buttons": []}
        keys = {key: record for key, record in _HELD_KEYS.items()
                if session_id is None or record[0] == session_id}
        buttons = {name: entry for name, entry in _HELD_BUTTONS.items()
                   if session_id is None or entry.session_id == session_id}
        clean = True
        for name in buttons:
            if not _release_button(name):
                clean = False
            if name not in _HELD_BUTTONS:
                released_buttons.append(name)
        ordinary = [k for k, (_, owner) in keys.items() if not isinstance(owner, _ButtonHold)]
        clean = _release_keys(ordinary) and clean
        pending_buttons = {name: entry for name, entry in buttons.items() if _HELD_BUTTONS.get(name) is entry}
        pending_keys = {key: keys[key] for key in ordinary if _HELD_KEYS.get(key) is keys[key]}

    # A stop has discarded the old lease. Retry *only* its outstanding
    # records, never a new press of the same key, even in the same session.
    for delay in (.04, .16):
        if not pending_buttons and not pending_keys:
            break
        time.sleep(delay)
        with _KEY_LOCK:
            if active is not None and not active():
                break
            for name, entry in list(pending_buttons.items()):
                if _HELD_BUTTONS.get(name) is entry:
                    _release_button(name)
                    if name not in _HELD_BUTTONS:
                        released_buttons.append(name)
                if _HELD_BUTTONS.get(name) is not entry:
                    pending_buttons.pop(name)
            _release_keys([k for k, entry in pending_keys.items() if _HELD_KEYS.get(k) is entry])
            pending_keys = {k: v for k, v in pending_keys.items() if _HELD_KEYS.get(k) is v}

    with _KEY_LOCK:
        released_keys = [next((name for name, code in VK_MAP.items() if code == k[0]), f"vk_{k[0]}")
                         for k, record in keys.items() if _HELD_KEYS.get(k) is not record]
    return {
        "ok": clean,
        "released_keys": released_keys,
        "released_buttons": released_buttons,
    }
