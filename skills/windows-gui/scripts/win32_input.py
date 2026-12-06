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
import time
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
        raise ctypes.WinError(err) if err else RuntimeError(f"SendInput sent {sent}/{len(items)} events.")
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
def press_key(combo: str, repeat: int = 1, hold_ms: int = 0) -> dict:
    """Press and release a key or shortcut combo using Win32 SendInput."""
    if not 1 <= repeat <= 50:
        raise ValueError("repeat must be between 1 and 50.")
    if not 0 <= hold_ms <= 10000:
        raise ValueError("hold_ms must be between 0 and 10000.")

    mod_vks, main_vk, main_ext = parse_key_combo(combo)
    mods_down = [_kb_input(vk, key_up=False) for vk in mod_vks]
    mods_up = [_kb_input(vk, key_up=True) for vk in reversed(mod_vks)]

    if mods_down:
        _send_inputs(mods_down)
    try:
        for i in range(repeat):
            _send_inputs([_kb_input(main_vk, key_up=False, extended=main_ext)])
            if hold_ms > 0:
                time.sleep(hold_ms / 1000.0)
            _send_inputs([_kb_input(main_vk, key_up=True, extended=main_ext)])
            if i + 1 < repeat:
                time.sleep(0.025)
    finally:
        if mods_up:
            _send_inputs(mods_up)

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


def key_down(key: str) -> dict:
    """Hold down a single key (pair with key_up to release)."""
    vk, _, is_ext = _resolve_single_key(key)
    _send_inputs([_kb_input(vk, key_up=False, extended=is_ext)])
    return {"ok": True, "engine": "win32_sendinput", "action": "key_down", "key": key, "vk": vk}


def key_up(key: str) -> dict:
    """Release a previously held key."""
    vk, _, is_ext = _resolve_single_key(key)
    _send_inputs([_kb_input(vk, key_up=True, extended=is_ext)])
    return {"ok": True, "engine": "win32_sendinput", "action": "key_up", "key": key, "vk": vk}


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


def type_unicode(
    text: str,
    delay_ms: int = 0,
    press_enter: bool = False,
    cancel_check=None,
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

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    effective_delay_ms = _effective_unicode_delay_ms(normalized, delay_ms)
    char_count = 0

    def _emit_batch(events: list[INPUT]):
        if events:
            _send_inputs(events)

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
            time.sleep(effective_delay_ms / 1000.0)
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
        _send_inputs([_kb_input(0x0D, False, False)])
        time.sleep(0.015)
        _send_inputs([_kb_input(0x0D, True, False)])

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


def _abs_virtual_coords(x: int, y: int) -> tuple[int, int]:
    vx = _get_system_metrics(SM_XVIRTUALSCREEN)
    vy = _get_system_metrics(SM_YVIRTUALSCREEN)
    vw = max(1, _get_system_metrics(SM_CXVIRTUALSCREEN))
    vh = max(1, _get_system_metrics(SM_CYVIRTUALSCREEN))
    nx = int(round((int(x) - vx) * 65535.0 / max(1, vw - 1)))
    ny = int(round((int(y) - vy) * 65535.0 / max(1, vh - 1)))
    return max(0, min(65535, nx)), max(0, min(65535, ny))


def _move_pointer_abs(x: int, y: int):
    nx, ny = _abs_virtual_coords(x, y)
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


def mouse_move(x: int, y: int) -> dict:
    """Move cursor smoothly to exact physical screen coordinate (x, y)."""
    _move_pointer_abs(x, y)
    return {"ok": True, "engine": "win32_sendinput", "action": "mouse_move", "x": int(x), "y": int(y)}


def mouse_down(
    x: int | None = None,
    y: int | None = None,
    button: str = "left",
    modifiers: Iterable[str] | None = None,
) -> dict:
    """Press and hold a mouse button at (x, y) or current pointer position."""
    down_flag, _, mdata = _button_spec(button)
    mod_vks = resolve_modifier_vks(modifiers)
    if x is not None and y is not None:
        _move_pointer_abs(x, y)
        time.sleep(0.01)
    if mod_vks:
        _send_inputs([_kb_input(vk, False) for vk in mod_vks])
    _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=mdata, dwFlags=down_flag, time=0, dwExtraInfo=0))])
    return {
        "ok": True,
        "engine": "win32_sendinput",
        "action": "mouse_down",
        "button": button,
        "x": x,
        "y": y,
        "modifiers": list(modifiers or []),
    }


def mouse_up(
    x: int | None = None,
    y: int | None = None,
    button: str = "left",
    modifiers: Iterable[str] | None = None,
) -> dict:
    """Release a mouse button at (x, y) or current pointer position."""
    _, up_flag, mdata = _button_spec(button)
    mod_vks = resolve_modifier_vks(modifiers)
    if x is not None and y is not None:
        _move_pointer_abs(x, y)
        time.sleep(0.01)
    _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=mdata, dwFlags=up_flag, time=0, dwExtraInfo=0))])
    if mod_vks:
        _send_inputs([_kb_input(vk, True) for vk in reversed(mod_vks)])
    return {
        "ok": True,
        "engine": "win32_sendinput",
        "action": "mouse_up",
        "button": button,
        "x": x,
        "y": y,
        "modifiers": list(modifiers or []),
    }


def mouse_click(
    x: int,
    y: int,
    button: str = "left",
    count: int = 1,
    modifiers: Iterable[str] | None = None,
    smooth_ms: int = 0,
    settle_ms: int = 0,
    cancel_check=None,
) -> dict:
    """Click physical screen coordinate (x, y) with optional smooth glide, pre-click settle, and modifiers."""
    if count not in (1, 2, 3):
        raise ValueError("Click count must be 1, 2, or 3.")
    down_flag, up_flag, mdata = _button_spec(button)
    mod_vks = resolve_modifier_vks(modifiers)

    if smooth_ms > 0:
        mouse_glide_to(x, y, duration_ms=smooth_ms, settle_ms=settle_ms, cancel_check=cancel_check)
    else:
        if cancel_check is not None:
            cancel_check()
        _move_pointer_abs(x, y)
    time.sleep(0.012)
    if cancel_check is not None:
        cancel_check()
    if mod_vks:
        _send_inputs([_kb_input(vk, False) for vk in mod_vks])
        time.sleep(0.015)
    try:
        for i in range(count):
            _send_inputs(
                [
                    INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=mdata, dwFlags=down_flag, time=0, dwExtraInfo=0)),
                    INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=mdata, dwFlags=up_flag, time=0, dwExtraInfo=0)),
                ]
            )
            if i + 1 < count:
                time.sleep(0.045)
    finally:
        if mod_vks:
            time.sleep(0.015)
            _send_inputs([_kb_input(vk, True) for vk in reversed(mod_vks)])

    return {
        "ok": True,
        "engine": "win32_sendinput",
        "action": "mouse_click",
        "button": button,
        "count": count,
        "x": int(x),
        "y": int(y),
        "modifiers": list(modifiers or []),
    }


def mouse_wheel(
    x: int,
    y: int,
    dx: int = 0,
    dy: int = 0,
    modifiers: Iterable[str] | None = None,
) -> dict:
    """Scroll vertical (dy) / horizontal (dx) wheel notches at (x, y) with optional modifiers (e.g. ['ctrl'] to zoom)."""
    mod_vks = resolve_modifier_vks(modifiers)
    _move_pointer_abs(x, y)
    time.sleep(0.012)
    if mod_vks:
        _send_inputs([_kb_input(vk, False) for vk in mod_vks])
        time.sleep(0.015)
    try:
        if dy != 0:
            step = 1 if dy > 0 else -1
            for _ in range(abs(int(dy))):
                delta = ctypes.c_uint32(step * WHEEL_DELTA).value
                _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=delta, dwFlags=MOUSEEVENTF_WHEEL, time=0, dwExtraInfo=0))])
                time.sleep(0.012)
        if dx != 0:
            step = 1 if dx > 0 else -1
            for _ in range(abs(int(dx))):
                delta = ctypes.c_uint32(step * WHEEL_DELTA).value
                _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=delta, dwFlags=MOUSEEVENTF_HWHEEL, time=0, dwExtraInfo=0))])
                time.sleep(0.012)
    finally:
        if mod_vks:
            time.sleep(0.015)
            _send_inputs([_kb_input(vk, True) for vk in reversed(mod_vks)])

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
    mod_vks = resolve_modifier_vks(modifiers)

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
    if cancel_check is not None:
        cancel_check()
    _move_pointer_abs(start_x, start_y)
    time.sleep(0.02)
    if mod_vks:
        _send_inputs([_kb_input(vk, False) for vk in mod_vks])
        time.sleep(0.015)

    _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=mdata, dwFlags=down_flag, time=0, dwExtraInfo=0))])
    time.sleep(0.025)
    try:
        per_step_s = max(0.002, (duration_ms / 1000.0) / max(1, len(interpolated)))
        for px, py in interpolated:
            if cancel_check is not None:
                cancel_check()
            _move_pointer_abs(px, py)
            time.sleep(per_step_s)
        time.sleep(0.03)
    finally:
        _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=mdata, dwFlags=up_flag, time=0, dwExtraInfo=0))])
        if mod_vks:
            time.sleep(0.015)
            _send_inputs([_kb_input(vk, True) for vk in reversed(mod_vks)])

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


def release_all_inputs() -> dict:
    """
    Emergency safety cleanup: release any depressed modifier keys (Ctrl/Shift/Alt/Win)
    or mouse buttons (left/right/middle) so an emergency Esc stop never leaves stuck keys.
    """
    get_key = user32.GetAsyncKeyState
    get_key.argtypes = [ctypes.c_int]
    get_key.restype = ctypes.c_short

    mod_vks = [
        (0xA2, "lctrl"), (0xA3, "rctrl"), (0x11, "ctrl"),
        (0xA0, "lshift"), (0xA1, "rshift"), (0x10, "shift"),
        (0xA4, "lalt"), (0xA5, "ralt"), (0x12, "alt"),
        (0x5B, "lwin"), (0x5C, "rwin"),
    ]
    mouse_checks = [
        (0x01, MOUSEEVENTF_LEFTUP, "left"),
        (0x02, MOUSEEVENTF_RIGHTUP, "right"),
        (0x04, MOUSEEVENTF_MIDDLEUP, "middle"),
    ]
    released_keys: list[str] = []
    released_buttons: list[str] = []
    events: list[INPUT] = []

    for vk, label in mod_vks:
        if get_key(vk) & 0x8000:
            events.append(_kb_input(vk, key_up=True))
            released_keys.append(label)
    for vk, up_flag, label in mouse_checks:
        if get_key(vk) & 0x8000:
            events.append(INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=0, dwFlags=up_flag, time=0, dwExtraInfo=0)))
            released_buttons.append(label)

    if events:
        try:
            _send_inputs(events)
        except Exception:
            pass

    return {
        "ok": True,
        "released_keys": released_keys,
        "released_buttons": released_buttons,
    }
