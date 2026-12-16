"""Single-HWND Windows Graphics Capture. No picker, install or message loop required.

The tiny ABI surface below uses the Windows SDK interface order. All WinRT and
D3D resources belong to one MTA thread. Only a detached Pillow image escapes.
"""
from __future__ import annotations

import atexit
import ctypes as ct
import functools
import math
import struct
import sys
import threading
import time
import uuid
from contextlib import ExitStack

from PIL import Image

_P = ct.c_void_p
_U = ct.c_uint32
_HR = ct.c_int32
_B8G8R8A8, _FP16 = 87, 10
# WGC work can outlive session.Close() on Windows thread-pool threads. Do
# not tear down the process MTA between single shots (including hot reload).
if "_gate" not in globals():
    _gate = threading.Lock()
    _cookie = _P()


def _keep_mta():
    if not _cookie:
        dll = ct.WinDLL("ole32")
        _check(dll.CoIncrementMTAUsage(ct.byref(_cookie)))
        atexit.register(dll.CoDecrementMTAUsage, _cookie)


class _Size(ct.Structure):
    _fields_ = [("width", ct.c_int32), ("height", ct.c_int32)]


class _Texture(ct.Structure):
    _fields_ = [(name, _U) for name in (
        "width", "height", "levels", "array", "format", "samples", "quality",
        "usage", "bind", "cpu_access", "misc",
    )]


class _Mapped(ct.Structure):
    _fields_ = [("data", _P), ("pitch", _U), ("depth", _U)]


class _DisplayID(ct.Structure):
    _fields_ = [("low", _U), ("high", _U), ("id", _U)]


class _Path(ct.Structure):
    # DISPLAYCONFIG_PATH_INFO, including source mode/flags and target signal data.
    _fields_ = [("source", _DisplayID), ("source_info", _U * 2),
                ("target", _DisplayID), ("target_info", _U * 9), ("flags", _U)]


class _DeviceInfo(ct.Structure):
    _fields_ = [("type", _U), ("size", _U), ("display", _DisplayID),
                ("payload", _U * 16)]


def _device_info(user, display, kind, size):
    packet = _DeviceInfo(kind, 20 + size, display)
    if user.DisplayConfigGetDeviceInfo(ct.byref(packet)):
        return None
    return packet.payload


def hdr_white(hwnd: int) -> float | None:
    """Return the target monitor SDR white in scRGB units, or None for SDR."""
    if sys.platform != "win32":
        return None
    try:
        user = ct.WinDLL("user32")
        if not user.IsWindow(_P(hwnd)):
            return None
        user.MonitorFromWindow.restype = _P
        monitor = user.MonitorFromWindow(_P(hwnd), 2)
        info = (_U * 26)(104)  # MONITORINFOEXW
        if not monitor or not user.GetMonitorInfoW(_P(monitor), info):
            return None
        name = ct.wstring_at(ct.addressof(info) + 40, 32).split("\0")[0]
        n, m = _U(), _U()
        if user.GetDisplayConfigBufferSizes(2, ct.byref(n), ct.byref(m)):
            return None
        paths, modes = (_Path * n.value)(), (ct.c_uint64 * (8 * m.value))()
        if user.QueryDisplayConfig(2, ct.byref(n), paths, ct.byref(m), modes, None):
            return None
        for path in paths[:n.value]:
            source = _device_info(user, path.source, 1, 64)
            if source is None or ct.wstring_at(source, 32).split("\0")[0] != name:
                continue
            color = _device_info(user, path.target, 9, 12)
            if color is not None and color[0] & 2:  # advancedColorEnabled
                white = _device_info(user, path.target, 11, 4)
                return max(1.0, white[0] / 1000.0) if white is not None else 1.0
    except (AttributeError, OSError, ValueError):
        pass
    return None


@functools.lru_cache(maxsize=4)
def _linear_lut(white):
    # Map linear half floats to sRGB, retaining SDR UI contrast on HDR monitors.
    def transfer(bits):
        v, = struct.unpack("<e", struct.pack("<H", bits))
        if not math.isfinite(v) or v <= 0:
            return 0
        v = min(1.0, v / white)
        return round(255 * (12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055))
    return [transfer(i) for i in range(65536)]


def _scrgb(rgbx, size, white):
    lut = _linear_lut(white)
    channels = []
    for offset in (0, 2, 4):
        plane = bytearray(2 * size[0] * size[1])
        plane[::2], plane[1::2] = rgbx[offset::8], rgbx[offset + 1::8]
        bits = Image.frombytes("I;16", size, bytes(plane))
        channels.append(bits.convert("I").point(lut, mode="L"))
    return Image.merge("RGB", channels)


def _iid(value):
    return ct.pointer((_U * 4).from_buffer_copy(uuid.UUID(value).bytes_le))


def _check(hr):
    if hr < 0:
        raise OSError(f"WGC HRESULT 0x{hr & 0xffffffff:08x}")


def _call(obj, index, restype, *argtypes):
    table = ct.cast(obj, ct.POINTER(ct.POINTER(_P)))[0]
    return ct.WINFUNCTYPE(restype, _P, *argtypes)(table[index])


def _method(obj, index, *args):
    _check(_call(obj, index, _HR, *(type(a) for a in args))(obj, *args))


def _release(obj):
    _call(obj, 2, _U)(obj)


def _close(obj):
    closable = _P()
    try:
        _method(obj, 0, _iid("30d5a829-7fa4-4026-83bb-d75bae4ea99e"), ct.pointer(closable))
        _method(closable, 6)
    except OSError:
        pass
    finally:
        if closable:
            _release(closable)


def _own(stack, obj, *, close=False):
    if not obj:
        raise OSError("Missing WGC object")
    stack.callback(_release, obj)
    if close:
        stack.callback(_close, obj)
    return obj


def _get(stack, obj, index, *args, close=False):
    out = _P()
    _method(obj, index, *args, ct.pointer(out))
    return _own(stack, out, close=close)


def _factory(stack, rt, name, iid):
    string, result = _P(), _P()
    name = "Windows.Graphics.Capture." + name
    _check(rt.WindowsCreateString(name, len(name), ct.byref(string)))
    try:
        _check(rt.RoGetActivationFactory(string, _iid(iid), ct.byref(result)))
        return _own(stack, result)
    finally:
        rt.WindowsDeleteString(string)


def _device(stack):
    dll = ct.WinDLL("d3d11")
    device, context, wrapped = _P(), _P(), _P()
    for driver in (1, 5):  # hardware, then WARP
        hr = dll.D3D11CreateDevice(None, driver, None, 0x20, None, 0, 7,
                                   ct.byref(device), None, ct.byref(context))
        if hr >= 0:
            break
    _check(hr)
    _own(stack, device)
    _own(stack, context)
    dxgi = _get(stack, device, 0, _iid("54ec77fa-1377-44e6-8c32-88fd5f44c84c"))
    _check(dll.CreateDirect3D11DeviceFromDXGIDevice(dxgi, ct.byref(wrapped)))
    return device, context, _own(stack, wrapped, close=True)


def _readback(stack, frame, device, context, size, fmt, white):
    surface = _get(stack, frame, 6)
    access = _get(stack, surface, 0, _iid("a9b3d012-3df2-4ee3-b8d1-8695f457d3c1"))
    texture = _get(stack, access, 3, _iid("6f15aaf2-d208-4e89-9ab4-489535d34f9c"))
    desc = _Texture()
    _call(texture, 10, None, _P)(texture, ct.byref(desc))
    if (desc.width, desc.height) != size or desc.format != fmt:
        raise OSError("Window resized during capture")
    desc.usage, desc.cpu_access, desc.bind, desc.misc = 3, 0x20000, 0, 0
    staging = _get(stack, device, 5, ct.pointer(desc), _P())
    _call(context, 47, None, _P, _P)(context, staging, texture)  # CopyResource
    mapped = _Mapped()
    _method(context, 14, staging, _U(0), _U(1), _U(0), ct.pointer(mapped))  # Map READ
    try:
        stride = size[0] * (8 if fmt == _FP16 else 4)
        if not mapped.data or mapped.pitch < stride:
            raise OSError("Invalid texture stride")
        raw = b"".join(ct.string_at(mapped.data + y * mapped.pitch, stride) for y in range(size[1]))
    finally:
        _call(context, 15, None, _P, _U)(context, staging, 0)
    if fmt == _FP16:
        return _scrgb(raw, size, white)
    return Image.frombytes("RGB", size, raw, "raw", "BGRX")


def _frame(hwnd, white, deadline, probe=False):
    with ExitStack() as stack:
        _keep_mta()
        rt = ct.WinDLL("combase")
        _check(rt.RoInitialize(1))
        stack.callback(rt.RoUninitialize)
        statics = _factory(stack, rt, "GraphicsCaptureSession", "2224a540-5974-49aa-b232-0882536f4cb5")
        supported = ct.c_ubyte()
        _method(statics, 6, ct.pointer(supported))
        if probe:
            return bool(supported.value)
        if not supported.value:
            raise OSError("GraphicsCaptureSession is unavailable")
        interop = _factory(stack, rt, "GraphicsCaptureItem", "3628e81b-3cac-4c60-b7f4-23ce0e0c3356")
        item = _get(stack, interop, 3, _P(hwnd), _iid("79c3f95b-31f7-4ec2-a464-632ef5d30760"))
        size = _Size()
        _method(item, 7, ct.pointer(size))
        dims = size.width, size.height
        if min(dims) <= 0 or size.width * size.height > 40_000_000:
            raise OSError("Ineligible capture size")
        device, context, wrapped = _device(stack)
        pools = _factory(stack, rt, "Direct3D11CaptureFramePool", "589b103f-6bbc-5df5-a991-02e28b3b66d5")
        fmt = _FP16 if white else _B8G8R8A8
        pool = _get(stack, pools, 6, wrapped, _U(fmt), _U(2), size, close=True)
        session = _get(stack, pool, 10, item, close=True)
        try:
            cursor = _get(stack, session, 0, _iid("2c39ae40-7d2e-5044-804e-8b6799d4cf9e"))
            _method(cursor, 7, ct.c_ubyte(0))
        except OSError:  # IsCursorCaptureEnabled was added after 1903.
            pass
        if time.monotonic() >= deadline:
            raise TimeoutError()
        _method(session, 6)  # StartCapture
        while time.monotonic() < deadline:
            frame = _P()
            _method(pool, 7, ct.pointer(frame))  # TryGetNextFrame
            if frame:
                _own(stack, frame, close=True)
                actual = _Size()
                _method(frame, 8, ct.pointer(actual))
                if (actual.width, actual.height) != dims:
                    raise OSError("Window resized during capture")
                return _readback(stack, frame, device, context, dims, fmt, white)
            time.sleep(0.008)
        raise TimeoutError()


def _supported(hwnd):
    if sys.platform != "win32" or sys.getwindowsversion().build < 18362 or not hwnd:
        return False
    user = ct.WinDLL("user32")
    if not user.IsWindowVisible(_P(hwnd)) or user.IsIconic(_P(hwnd)):
        return False
    user.OpenInputDesktop.restype = _P
    desktop = user.OpenInputDesktop(0, 0, 1)  # DESKTOP_READOBJECTS
    if not desktop:
        return False
    user.CloseDesktop(_P(desktop))
    return True


def is_supported(hwnd: int) -> bool:
    """Probe the OS separately so a supported system returning no frame is detectable."""
    return capture(hwnd, _probe=True).get("available", False)


def capture(hwnd: int, *, timeout_s: float = 1.5, white=None, _probe=False) -> dict:
    """Best effort. Bound caller latency and concurrent GPU work even on a stuck driver."""
    result = {"available": False}
    if not _supported(hwnd) or not _gate.acquire(blocking=False):
        return result
    deadline = time.monotonic() + max(0.05, min(3.0, timeout_s))

    def run():
        try:
            level = hdr_white(hwnd) if white is None else white
            image = _frame(hwnd, level, deadline, _probe)
            if _probe:
                result.update(available=image)
            else:
                result.update(available=True, image=image, hdr=bool(level))
        except (OSError, AttributeError, ValueError, RuntimeError, ct.ArgumentError):
            pass
        finally:
            _gate.release()

    worker = threading.Thread(target=run, daemon=True, name="WGC single frame")
    try:
        worker.start()
    except RuntimeError:
        _gate.release()
        return result
    worker.join(max(0.0, deadline - time.monotonic()))
    return {"available": False} if worker.is_alive() else result
