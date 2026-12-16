"""One local, test-only browser per suite. Never create a profile per test.

Keep the profile between runs to avoid bursts of Chromium first-run setup on Windows.
Dispose the entire browsing context after each test.
"""
from __future__ import annotations

import atexit
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import stat
from urllib.parse import urlsplit
import subprocess
import time
import unittest

import cdp_bridge
import desktop_scope


BROWSERS = {"auto": ("chrome", "msedge"), "chrome": ("chrome",), "edge": ("msedge",), "none": ()}


def executable(requested="auto"):
    if requested not in BROWSERS:
        raise ValueError("Unknown browser selection")
    for name in BROWSERS[requested]:
        try:
            path = desktop_scope.launch_executable(name)
            # Shell shortcuts and command wrappers may drop the profile flags.
            if isinstance(path, Path) and path.name.casefold() == f"{name}.exe" and path.is_file():
                return path
        except (OSError, ValueError):
            continue
    return None


def check_identity(exe: Path, product: str) -> str:
    """Require the chosen binary AND a matching product in /json/version."""
    name = {"chrome.exe": "chrome", "msedge.exe": "edge"}.get(exe.name.casefold())
    vendor, _, version = (product or "").partition("/")
    reported = {"Chrome": "chrome", "HeadlessChrome": "chrome",
                "Edg": "edge", "Edge": "edge", "Microsoft Edge": "edge"}.get(vendor)
    if not name or name != reported or not version[:1].isdigit():
        raise RuntimeError(f"CDP product does not match requested browser ({name})")
    return name


def _profile(exe):
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache")
    root = base / "windows-gui-mcp" / ("test-" + exe.stem.lower() + "-v1")
    marker = root / ".test-browser"
    try:
        root.mkdir(parents=True)
    except FileExistsError:
        # Path.is_junction() was only added in 3.12. Also reject redirected
        # profiles on 3.10/3.11, before opening any files inside the directory.
        attrs = getattr(root.lstat(), "st_file_attributes", 0)
        if (attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT or root.is_symlink()
                or marker.is_symlink() or not marker.is_file()):
            raise RuntimeError("Refusing to use an unowned browser profile")
    else:
        marker.touch(exist_ok=False)
    return root


class TestBrowser:
    """Serial use only. Even after a failure the suite never retries a launch."""
    __test__ = False

    def __init__(self):
        self.requested = "auto"
        self.identity = self.product = None
        self.attempted = False
        self.proc = self.lock = self.ws = None
        self.port = None
        self.contexts = 0
        self.anchor = None
        self.target_id = None
        self.active = False

    def start(self):
        if self.attempted:
            if self.ws and self.proc.poll() is None:
                return
            raise RuntimeError("Test browser unavailable. Refusing to relaunch it in this suite.")
        exe = executable(self.requested)
        if exe is None:
            if self.requested in ("chrome", "edge"):
                raise RuntimeError(f"Requested {self.requested} executable unavailable")
            reason = "Browser disabled for this lane" if self.requested == "none" else "Chromium unavailable"
            raise unittest.SkipTest(reason)
        self.attempted = True
        profile = _profile(exe)
        try:
            self.lock = (profile / ".suite.lock").open("a+b")
            self.lock.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            active = profile / "DevToolsActivePort"
            # Only accept an endpoint newly published by our own live process.
            previous = active.read_bytes() if active.is_file() else None
            # Edge otherwise relaunches through its compatibility layer on some
            # builds. Keep the owned child as the CDP process and lock owner.
            flags = ["--edge-skip-compat-layer-relaunch"] if exe.name.lower() == "msedge.exe" else []
            self.proc = subprocess.Popen([
                str(exe), "--headless=new", "--disable-gpu", "--no-first-run",
                "--no-default-browser-check", "--disable-background-networking",
                "--disable-sync", "--site-per-process", "--remote-debugging-port=0",
                f"--user-data-dir={profile}", *flags, "about:blank",
            ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            until = time.monotonic() + 15
            while self.proc.poll() is None and time.monotonic() < until:
                try:
                    data = active.read_bytes()
                    port, path = data.decode("ascii").splitlines()
                    if data != previous and path.startswith("/devtools/browser/"):
                        port = int(port)
                        ws = f"ws://127.0.0.1:{port}{path}"
                        info = cdp_bridge.discover(port=port, timeout=.5)
                        if (info.get("tabs") and info["endpoints"][0]["browser_ws_url"] == ws
                                and self.proc.poll() is None):
                            if len(info["tabs"]) != 1 or info["tabs"][0]["url"] != "about:blank":
                                raise RuntimeError("Unexpected initial tabs in dedicated test profile")
                            self.product = info["endpoints"][0].get("browser")
                            self.identity = check_identity(exe, self.product)
                            if self.requested not in ("auto", self.identity):
                                raise RuntimeError("Browser does not match test lane")
                            self.anchor = info["tabs"][0]
                            self.port, self.ws = port, ws
                            return
                except (OSError, ValueError):
                    pass
                time.sleep(.08)
            raise RuntimeError("Dedicated test browser did not publish a new CDP endpoint")
        except BaseException:
            self.close()
            raise

    def _cleanup(self, browser, ctx):
        # Older bridges use short-lived connections instead of a pool.
        if hasattr(cdp_bridge, "clear_connections"):
            cdp_bridge.clear_connections(port=self.port)
        browser.send("Target.disposeBrowserContext", {"browserContextId": ctx})
        # /json/new has no browserContextId. A popup fallback can therefore
        # escape into the dedicated default context. Never carry it to another test.
        def pages():
            return {t["targetId"]: t["url"] for t in browser.send("Target.getTargets")["targetInfos"]
                    if t["type"] == "page"}

        keep = self.anchor["id"]
        opened = pages()
        if opened.pop(keep, None) != "about:blank":
            raise RuntimeError("Test browser's blank tab unexpectedly changed")
        for tab_id in opened:
            try:
                browser.send("Target.closeTarget", {"targetId": tab_id})
            except RuntimeError:
                # A popup can disappear between enumeration and close.
                if tab_id in pages():
                    raise
        until = time.monotonic() + 4
        while pages() != {keep: "about:blank"}:
            if time.monotonic() >= until:
                raise RuntimeError("Extra test pages remained open")
            time.sleep(.04)
        # Include previous origins, even when a popup navigated away or
        # closed itself before teardown. Events are local to this CDP session.
        origins = set()
        for event in browser.events:
            info = event.get("params", {}).get("targetInfo", {})
            if info.get("type") != "page" or info.get("browserContextId") == ctx:
                continue
            parts = urlsplit(info.get("url", ""))
            if parts.scheme in ("http", "https"):
                origins.add(f"{parts.scheme}://{parts.netloc}")
        if not (opened or origins):
            return
        with cdp_bridge.CDPSession(self.anchor["ws_url"]) as anchor:
            for origin in origins:
                anchor.send("Storage.clearDataForOrigin", {"origin": origin, "storageTypes": "all"})
            anchor.send("Network.clearBrowserCookies")
            anchor.send("Network.clearBrowserCache")

    @contextmanager
    def page(self):
        if self.active:
            raise RuntimeError("Nested use of the test browser is not supported")
        self.start()
        self.active = True
        try:
            with cdp_bridge.CDPSession(self.ws) as browser:
                browser.send("Target.setDiscoverTargets", {"discover": True})
                ctx = browser.send("Target.createBrowserContext", {"disposeOnDetach": True})["browserContextId"]
                try:
                    target = browser.send("Target.createTarget", {
                        "url": "about:blank", "browserContextId": ctx})["targetId"]
                    browser.send("Target.activateTarget", {"targetId": target})
                    # Some tests intentionally exercise default-tab selection. The idle
                    # blank tab in the original context keeps Chromium alive between them.
                    until = time.monotonic() + 4
                    while time.monotonic() < until:
                        tabs = cdp_bridge.discover(port=self.port, timeout=.5).get("tabs")
                        if tabs and tabs[0]["id"] == target:
                            break
                        time.sleep(.04)
                    else:
                        raise RuntimeError("Isolated test tab did not become the default target")
                    self.contexts += 1
                    self.target_id = target
                    yield self.port
                finally:
                    try:
                        self.target_id = None
                        self._cleanup(browser, ctx)
                    except BaseException:
                        self.close()
                        raise
        finally:
            self.active = False

    def close(self):
        try:
            if self.proc and self.proc.poll() is None:
                if self.ws:
                    with suppress(Exception), cdp_bridge.CDPSession(self.ws, timeout=2) as browser:
                        browser.send("Browser.close", timeout=2)
                try:
                    self.proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    self.proc.terminate()
                    self.proc.wait(timeout=4)
        finally:
            self.ws = None
            if self.lock and (self.proc is None or self.proc.poll() is not None):
                self.lock.close()
                self.lock = None


suite_browser = TestBrowser()
atexit.register(suite_browser.close)
