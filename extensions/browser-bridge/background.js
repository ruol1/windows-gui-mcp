// Windows GUI MCP Optional Chrome/Edge Manifest V3 Browser Bridge (v2.6.4)
// Loopback-only (127.0.0.1) long-poll client authenticated with local Bearer token.

const EXT_VERSION = "2.6.4";
const DEFAULT_BASE_URL = "http://127.0.0.1:18765";
const KEEPALIVE_ALARM = "wgui-bridge-keepalive";

let polling = false;
let pollGeneration = 0;
let pollAbortController = null;
let cachedClientId = "";
let lastConnected = false;
let lastError = "";

function isAllowedLoopback(urlStr) {
  try {
    const u = new URL(urlStr);
    return u.protocol === "http:" && (u.hostname === "127.0.0.1" || u.hostname === "localhost");
  } catch {
    return false;
  }
}

async function ensureClientId() {
  if (cachedClientId) return cachedClientId;
  try {
    const data = await chrome.storage.local.get({ clientId: "" });
    const existing = String((data && data.clientId) || "").trim();
    if (existing) {
      cachedClientId = existing.slice(0, 64);
      return cachedClientId;
    }
  } catch {}
  let gen = "";
  try {
    if (typeof crypto !== "undefined" && crypto && typeof crypto.randomUUID === "function") {
      gen = `ext-${crypto.randomUUID()}`;
    }
  } catch {}
  if (!gen) {
    gen = `ext-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
  }
  cachedClientId = gen.slice(0, 64);
  try {
    await chrome.storage.local.set({ clientId: cachedClientId });
  } catch {}
  return cachedClientId;
}

async function getConfig() {
  const data = await chrome.storage.local.get({
    enabled: false,
    baseUrl: DEFAULT_BASE_URL,
    token: "",
  });
  return {
    enabled: Boolean(data.enabled),
    baseUrl: String(data.baseUrl || DEFAULT_BASE_URL).replace(/\/+$/, ""),
    token: String(data.token || "").trim(),
  };
}

function updateBadge(connected, enabled, connecting = false) {
  if (!enabled) {
    chrome.action.setBadgeText({ text: "" });
    return;
  }
  if (connected) {
    chrome.action.setBadgeText({ text: "ON" });
    chrome.action.setBadgeBackgroundColor({ color: "#059669" });
    return;
  }
  if (connecting) {
    chrome.action.setBadgeText({ text: "..." });
    chrome.action.setBadgeBackgroundColor({ color: "#D97706" });
    return;
  }
  chrome.action.setBadgeText({ text: "!" });
  chrome.action.setBadgeBackgroundColor({ color: "#DC2626" });
}

function sleepMs(ms, signal = null) {
  return new Promise((resolve) => {
    if (signal && signal.aborted) {
      resolve();
      return;
    }
    let onAbort = null;
    const tid = setTimeout(() => {
      if (signal && onAbort) {
        try {
          signal.removeEventListener("abort", onAbort);
        } catch {}
      }
      resolve();
    }, ms);
    if (signal && typeof signal.addEventListener === "function") {
      onAbort = () => {
        clearTimeout(tid);
        resolve();
      };
      signal.addEventListener("abort", onAbort, { once: true });
    }
  });
}

function abortActivePoll() {
  if (pollAbortController) {
    const ctrl = pollAbortController;
    pollAbortController = null;
    try {
      ctrl.abort();
    } catch {}
  }
}

function stopPollLoop() {
  pollGeneration += 1;
  abortActivePoll();
  polling = false;
}

function restartPollLoop() {
  stopPollLoop();
  pollLoop();
}

function raceWithTimeout(promise, ms, sentinel) {
  let timerId = null;
  const timeoutPromise = new Promise((resolve) => {
    timerId = setTimeout(() => resolve(sentinel), ms);
  });
  return Promise.race([
    promise.finally(() => {
      if (timerId !== null) clearTimeout(timerId);
    }),
    timeoutPromise,
  ]);
}

async function listTabSummaries(filterUrl = "", filterTitle = "") {
  const tabs = await chrome.tabs.query({});
  const uSub = String(filterUrl || "").toLowerCase();
  const tSub = String(filterTitle || "").toLowerCase();
  const out = [];
  for (const t of tabs) {
    const url = String(t.url || "");
    const title = String(t.title || "");
    if (uSub && !url.toLowerCase().includes(uSub)) continue;
    if (tSub && !title.toLowerCase().includes(tSub)) continue;
    out.push({
      id: String(t.id),
      title,
      url,
      active: Boolean(t.active),
      discarded: Boolean(t.discarded),
      window_id: t.windowId,
    });
  }
  return out;
}

async function resolveTabId(params) {
  if (params.tab_id) {
    const n = Number(params.tab_id);
    if (Number.isFinite(n) && n > 0) return n;
  }
  const tabs = await chrome.tabs.query({});
  const uSub = String(params.tab_url || "").toLowerCase();
  const tSub = String(params.tab_title || "").toLowerCase();
  if (uSub || tSub) {
    const match = tabs.find(
      (t) =>
        (!uSub || String(t.url || "").toLowerCase().includes(uSub)) &&
        (!tSub || String(t.title || "").toLowerCase().includes(tSub))
    );
    if (match && match.id) return match.id;
  }
  const active =
    tabs.find((t) => t.active && String(t.url || "").startsWith("http")) ||
    tabs.find((t) => t.active) ||
    tabs[0];
  if (!active || !active.id) {
    throw new Error("No matching browser tab found.");
  }
  return active.id;
}

async function snapshotTabIds() {
  const tabs = await chrome.tabs.query({});
  return new Set(tabs.map((t) => t.id));
}

async function diffOpenedTabs(beforeIds) {
  const tabs = await chrome.tabs.query({});
  const opened = [];
  for (const t of tabs) {
    if (!beforeIds.has(t.id)) {
      opened.push({
        tab_id: String(t.id),
        url: String(t.url || t.pendingUrl || ""),
        title: String(t.title || ""),
      });
    }
  }
  return opened;
}

async function probeTabHidden(tabId, timeoutMs = 600) {
  try {
    const tabInfo = await chrome.tabs.get(tabId);
    const tabUrl = String((tabInfo && tabInfo.url) || "");
    if (!tabInfo || tabInfo.discarded || /^(chrome|edge|about|devtools|chrome-extension):/i.test(tabUrl)) {
      return { hidden: false, visibility_state: "visible", text_len: -1 };
    }
  } catch {
    return { hidden: false, visibility_state: "visible", text_len: -1 };
  }
  const STALLED = Symbol("probe_hidden_stalled");
  try {
    const res = await raceWithTimeout(
      chrome.scripting.executeScript({
        target: { tabId },
        world: "ISOLATED",
        func: () => ({
          hidden: Boolean(document.hidden),
          visibility_state: String(document.visibilityState || (document.hidden ? "hidden" : "visible")),
          text_len: String((document.body && (document.body.innerText || document.body.textContent)) || "").trim().length,
        }),
      }),
      timeoutMs,
      STALLED
    );
    if (res !== STALLED && Array.isArray(res) && res[0] && res[0].result) {
      return res[0].result;
    }
  } catch {}
  return { hidden: false, visibility_state: "visible", text_len: -1 };
}

// ---------------------------------------------------------------------------
// Unified Per-Tab chrome.debugger Session Manager & Occluded-Tab Background Wake
// ---------------------------------------------------------------------------
const RESTRICTED_INTERNAL_URL_RE = /^(chrome|edge|about|devtools|chrome-extension):/i;

function clampWakeTtlMs(raw) {
  const n = Number(raw);
  if (!Number.isFinite(n) || n <= 0) return 15000;
  return Math.max(3000, Math.min(60000, Math.round(n)));
}

const TabDebuggerManager = {
  tabSessions: new Map(),

  _getOrCreate(tabId) {
    const tid = Number(tabId);
    let sess = this.tabSessions.get(tid);
    if (!sess) {
      sess = {
        tabId: tid,
        attached: false,
        inFlight: 0,
        wakeActive: false,
        screencastActive: false,
        focusEmulated: false,
        pageEnabled: false,
        wakeTtlMs: 15000,
        wakeExpiresAt: 0,
        idleTimer: null,
        attachPromise: null,
      };
      this.tabSessions.set(tid, sess);
    }
    return sess;
  },

  _clearTimer(sess) {
    if (sess && sess.idleTimer !== null) {
      clearTimeout(sess.idleTimer);
      sess.idleTimer = null;
    }
  },

  _resetFlags(sess) {
    this._clearTimer(sess);
    sess.attached = false;
    sess.wakeActive = false;
    sess.screencastActive = false;
    sess.focusEmulated = false;
    sess.pageEnabled = false;
    sess.wakeExpiresAt = 0;
    sess.attachPromise = null;
  },

  getSession(tabId) {
    return this.tabSessions.get(Number(tabId)) || null;
  },

  isWakeActive(tabId) {
    const sess = this.tabSessions.get(Number(tabId));
    return Boolean(sess && sess.wakeActive && sess.attached);
  },

  touchWake(tabId, overrideTtlMs = null) {
    const tid = Number(tabId);
    const sess = this.tabSessions.get(tid);
    if (!sess || !sess.wakeActive) return false;
    const ttl = overrideTtlMs !== null ? clampWakeTtlMs(overrideTtlMs) : sess.wakeTtlMs;
    sess.wakeTtlMs = ttl;
    sess.wakeExpiresAt = Date.now() + ttl;
    this._clearTimer(sess);
    sess.idleTimer = setTimeout(() => {
      sess.idleTimer = null;
      releaseWakeTab(tid).catch(() => {});
    }, ttl);
    return true;
  },

  handleExternalDetach(tabId) {
    const tid = Number(tabId);
    const sess = this.tabSessions.get(tid);
    if (!sess) return;
    this._resetFlags(sess);
    if (sess.inFlight <= 0) {
      this.tabSessions.delete(tid);
    }
  },

  handleTabRemoved(tabId) {
    const tid = Number(tabId);
    const sess = this.tabSessions.get(tid);
    if (!sess) return;
    this._resetFlags(sess);
    this.tabSessions.delete(tid);
  },

  async ensureAttached(tabId, timeoutMs = 2500) {
    if (!chrome.debugger || typeof chrome.debugger.attach !== "function") {
      return { ok: false, reason: "no_debugger_api", session: null };
    }
    const tid = Number(tabId);
    const sess = this._getOrCreate(tid);
    if (sess.attached) {
      return { ok: true, session: sess, alreadyAttached: true };
    }
    const capMs = Math.max(250, Math.min(8000, Number(timeoutMs) || 2500));
    const TIMED_OUT = Symbol("dbg_attach_timeout");
    const target = { tabId: tid };

    if (!sess.attachPromise) {
      sess.attachPromise = chrome.debugger
        .attach(target, "1.3")
        .then(() => {
          sess.attached = true;
          return { ok: true };
        })
        .catch((err) => ({ ok: false, err }))
        .finally(() => {
          sess.attachPromise = null;
        });
    }

    const activePromise = sess.attachPromise;
    const res = await raceWithTimeout(activePromise, capMs, TIMED_OUT);
    if (res === TIMED_OUT) {
      // If the underlying attach finishes later when nobody holds this session, auto-detach so no yellow bar leaks
      activePromise.then((late) => {
        if (late && late.ok && !sess.wakeActive && sess.inFlight <= 0 && sess.attached) {
          chrome.debugger.detach(target).catch(() => {});
          this._resetFlags(sess);
          this.tabSessions.delete(tid);
        }
      });
      return { ok: false, reason: "attach_timeout", session: sess };
    }
    if (!res || !res.ok) {
      const msg = String(res && res.err && res.err.message ? res.err.message : (res && res.err) || "attach_failed").slice(0, 160);
      return { ok: false, reason: `attach_error:${msg}`, error: msg, session: sess };
    }
    return { ok: true, session: sess, alreadyAttached: false };
  },

  async detachIfIdle(tabId, detachTimeoutMs = 500) {
    const tid = Number(tabId);
    const sess = this.tabSessions.get(tid);
    if (!sess) return;
    if (sess.inFlight > 0 || sess.wakeActive) return;
    const wasAttached = sess.attached;
    this._resetFlags(sess);
    this.tabSessions.delete(tid);
    if (wasAttached && chrome.debugger && typeof chrome.debugger.detach === "function") {
      try {
        await raceWithTimeout(chrome.debugger.detach({ tabId: tid }).catch(() => {}), detachTimeoutMs, null);
      } catch {}
    }
  },

  async withTabDebugger(tabId, fn, { timeoutMs = 2500, detachTimeoutMs = 450 } = {}) {
    if (!chrome.debugger || typeof chrome.debugger.attach !== "function") {
      return { ok: false, reason: "no_debugger_api" };
    }
    const tid = Number(tabId);
    const sess = this._getOrCreate(tid);
    sess.inFlight += 1;
    try {
      const att = await this.ensureAttached(tid, timeoutMs);
      if (!att.ok) {
        return { ok: false, reason: att.reason, error: att.error };
      }
      if (sess.wakeActive) {
        this.touchWake(tid);
      }
      return await fn({ target: { tabId: tid }, session: sess });
    } finally {
      sess.inFlight = Math.max(0, sess.inFlight - 1);
      if (sess.wakeActive) {
        this.touchWake(tid);
      } else if (sess.inFlight === 0) {
        await this.detachIfIdle(tid, detachTimeoutMs);
      }
    }
  },

  async sweepExpiredWakeSessions() {
    const now = Date.now();
    const expired = [];
    for (const [tid, sess] of this.tabSessions.entries()) {
      if (sess.wakeActive && sess.wakeExpiresAt > 0 && now >= sess.wakeExpiresAt) {
        expired.push(tid);
      }
    }
    for (const tid of expired) {
      await releaseWakeTab(tid).catch(() => {});
    }
    return expired.length;
  },
};

if (chrome.debugger && chrome.debugger.onDetach && typeof chrome.debugger.onDetach.addListener === "function") {
  chrome.debugger.onDetach.addListener((source, _reason) => {
    if (source && source.tabId != null) {
      TabDebuggerManager.handleExternalDetach(source.tabId);
    }
  });
}

if (chrome.tabs && chrome.tabs.onRemoved && typeof chrome.tabs.onRemoved.addListener === "function") {
  chrome.tabs.onRemoved.addListener((tabId) => {
    TabDebuggerManager.handleTabRemoved(tabId);
  });
}

if (chrome.debugger && chrome.debugger.onEvent && typeof chrome.debugger.onEvent.addListener === "function") {
  chrome.debugger.onEvent.addListener((source, method, params) => {
    if (method === "Page.screencastFrame" && source && source.tabId != null && params && params.sessionId != null) {
      try {
        chrome.debugger
          .sendCommand({ tabId: Number(source.tabId) }, "Page.screencastFrameAck", { sessionId: params.sessionId })
          .catch(() => {});
      } catch {}
    }
  });
}

async function wakeTabViaDebugger(tabId, ttlMs = 15000) {
  if (!chrome.debugger || typeof chrome.debugger.attach !== "function") {
    return {
      ok: false,
      bridge: "extension",
      error_code: "EXTENSION_PERMISSION_MISSING",
      tab_id: String(tabId),
      error: "Extension 'debugger' permission is not active. Reload the extension in chrome://extensions.",
    };
  }
  const tid = Number(tabId);
  const clampedTtl = clampWakeTtlMs(ttlMs);

  let tabInfo = null;
  try {
    tabInfo = await chrome.tabs.get(tid);
  } catch (err) {
    return {
      ok: false,
      bridge: "extension",
      tab_id: String(tid),
      error: `Tab ${tid} not found: ${String(err && err.message ? err.message : err)}`,
    };
  }
  const tabUrl = String((tabInfo && tabInfo.url) || "");
  if (RESTRICTED_INTERNAL_URL_RE.test(tabUrl)) {
    return {
      ok: false,
      bridge: "extension",
      error_code: "RESTRICTED_INTERNAL_PAGE",
      tab_id: String(tid),
      error: `Cannot wake restricted internal browser page: ${tabUrl.split("?")[0]}`,
    };
  }
  if (tabInfo && tabInfo.discarded) {
    await ensureTabAwakeAndScriptable(tid);
  }

  const sess = TabDebuggerManager._getOrCreate(tid);
  sess.inFlight += 1;
  const target = { tabId: tid };
  const STEP_TIMEOUT = Symbol("wake_step_timeout");
  let setupOk = false;

  try {
    const att = await TabDebuggerManager.ensureAttached(tid, 2500);
    if (!att.ok) {
      return {
        ok: false,
        bridge: "extension",
        tab_id: String(tid),
        error: `Failed to attach debugger for wake_tab (${att.reason || "attach_failed"}).`,
      };
    }

    // 1. Page.enable (skip if already enabled or if tab is currently blocked by a native JS dialog)
    if (!sess.pageEnabled) {
      const dialogBlocked = await isTabBlockedByDialog(tid, 400);
      if (!dialogBlocked) {
        try {
          const pe = await raceWithTimeout(
            chrome.debugger.sendCommand(target, "Page.enable").then(() => true),
            1200,
            STEP_TIMEOUT
          );
          if (pe === true) sess.pageEnabled = true;
        } catch {}
      }
    }

    // 2. Emulation.setFocusEmulationEnabled({ enabled: true }) so trusted mouse clicks & focus-dependent SPA widgets work
    try {
      const fe = await raceWithTimeout(
        chrome.debugger.sendCommand(target, "Emulation.setFocusEmulationEnabled", { enabled: true }).then(() => true),
        1000,
        STEP_TIMEOUT
      );
      if (fe === true) sess.focusEmulated = true;
    } catch {}

    // 3. Page.startScreencast at minimal 32x32 / everyNthFrame=60 to increment WebContents capturer count
    //    (bypasses Windows CalculateNativeWinOcclusion -> forces document.hidden === false & restores rAF/timers!)
    if (!sess.screencastActive) {
      try {
        const sc = await raceWithTimeout(
          chrome.debugger
            .sendCommand(target, "Page.startScreencast", {
              format: "jpeg",
              quality: 10,
              maxWidth: 32,
              maxHeight: 32,
              everyNthFrame: 60,
            })
            .then(() => true),
          1200,
          STEP_TIMEOUT
        );
        if (sc !== true) {
          return {
            ok: false,
            bridge: "extension",
            tab_id: String(tid),
            error: "Page.startScreencast timed out during wake_tab.",
          };
        }
        sess.screencastActive = true;
      } catch (err) {
        return {
          ok: false,
          bridge: "extension",
          tab_id: String(tid),
          error: `Page.startScreencast failed during wake_tab: ${String(err && err.message ? err.message : err)}`,
        };
      }
    }

    sess.wakeActive = true;
    TabDebuggerManager.touchWake(tid, clampedTtl);
    setupOk = true;
  } finally {
    sess.inFlight = Math.max(0, sess.inFlight - 1);
    if (!setupOk && !sess.wakeActive) {
      if (sess.attached && sess.focusEmulated) {
        try {
          await raceWithTimeout(
            chrome.debugger.sendCommand(target, "Emulation.setFocusEmulationEnabled", { enabled: false }).catch(() => {}),
            300,
            null
          );
        } catch {}
        sess.focusEmulated = false;
      }
      await TabDebuggerManager.detachIfIdle(tid, 500);
    }
  }

  // Allow compositor ~200ms to flip document.visibilityState -> 'visible' and mount SPA content
  await sleepMs(200);
  const ph = await probeTabHidden(tid, 600);
  const liveSess = TabDebuggerManager.getSession(tid);
  if (liveSess && liveSess.wakeActive) {
    TabDebuggerManager.touchWake(tid, clampedTtl);
  }
  return {
    ok: true,
    bridge: "extension",
    tab_id: String(tid),
    woken: true,
    tab_hidden: Boolean(ph.hidden),
    visibility_state: ph.visibility_state || (ph.hidden ? "hidden" : "visible"),
    page_enabled: Boolean(liveSess && liveSess.pageEnabled),
    screencast_active: Boolean(liveSess && liveSess.screencastActive),
    focus_emulated: Boolean(liveSess && liveSess.focusEmulated),
    ttl_ms: clampedTtl,
    expires_at: liveSess ? liveSess.wakeExpiresAt : Date.now() + clampedTtl,
  };
}

async function releaseWakeTab(tabId = null) {
  if (tabId === null || tabId === undefined || tabId === "") {
    const tids = [];
    for (const [tid, sess] of TabDebuggerManager.tabSessions.entries()) {
      if (sess.wakeActive || sess.screencastActive || sess.focusEmulated) {
        tids.push(tid);
      }
    }
    const releasedTabs = [];
    for (const tid of tids) {
      const r = await releaseWakeTab(tid);
      if (r && r.released) releasedTabs.push(String(tid));
    }
    return {
      ok: true,
      bridge: "extension",
      released: releasedTabs.length > 0,
      released_count: releasedTabs.length,
      released_tabs: releasedTabs,
    };
  }

  const tid = Number(tabId);
  const sess = TabDebuggerManager.getSession(tid);
  if (!sess) {
    return {
      ok: true,
      bridge: "extension",
      tab_id: String(tid),
      released: false,
      already_released: true,
    };
  }

  TabDebuggerManager._clearTimer(sess);
  sess.wakeActive = false;
  sess.wakeExpiresAt = 0;
  const target = { tabId: tid };

  if (sess.attached && chrome.debugger && typeof chrome.debugger.sendCommand === "function") {
    if (sess.screencastActive) {
      sess.screencastActive = false;
      try {
        await raceWithTimeout(chrome.debugger.sendCommand(target, "Page.stopScreencast").catch(() => {}), 400, null);
      } catch {}
    }
    if (sess.focusEmulated) {
      sess.focusEmulated = false;
      try {
        await raceWithTimeout(
          chrome.debugger.sendCommand(target, "Emulation.setFocusEmulationEnabled", { enabled: false }).catch(() => {}),
          300,
          null
        );
      } catch {}
    }
  } else {
    sess.screencastActive = false;
    sess.focusEmulated = false;
  }

  const deferred = sess.inFlight > 0;
  if (!deferred) {
    await TabDebuggerManager.detachIfIdle(tid, 500);
  }
  return {
    ok: true,
    bridge: "extension",
    tab_id: String(tid),
    released: true,
    deferred,
  };
}

async function dispatchTrustedMouseClickViaDebugger(tabId, cx, cy, timeoutMs = 1500) {
  if (!chrome.debugger || typeof chrome.debugger.attach !== "function") {
    return { ok: false, reason: "no_debugger_api" };
  }
  const x = Number(cx);
  const y = Number(cy);
  if (!Number.isFinite(x) || !Number.isFinite(y) || x < 0 || y < 0) {
    return { ok: false, reason: "invalid_coords" };
  }
  const capMs = Math.max(250, Math.min(3000, Number(timeoutMs) || 1500));
  const TIMED_OUT = Symbol("click_dbg_timeout");
  const start = Date.now();
  return await TabDebuggerManager.withTabDebugger(
    tabId,
    async ({ target }) => {
      try {
        const rem = () => Math.max(150, capMs - (Date.now() - start));
        for (const ev of [
          { type: "mouseMoved", x, y },
          { type: "mousePressed", x, y, button: "left", clickCount: 1 },
          { type: "mouseReleased", x, y, button: "left", clickCount: 1 },
        ]) {
          const ok = await raceWithTimeout(
            chrome.debugger.sendCommand(target, "Input.dispatchMouseEvent", ev).then(() => true),
            rem(),
            TIMED_OUT
          );
          if (ok === TIMED_OUT) {
            return { ok: false, reason: "dispatch_timeout" };
          }
        }
        return { ok: true };
      } catch (err) {
        const msg = String(err && err.message ? err.message : err).slice(0, 120);
        return { ok: false, reason: `dispatch_error:${msg}` };
      }
    },
    { timeoutMs: capMs, detachTimeoutMs: 400 }
  );
}

async function dispatchTrustedEscapeViaDebugger(tabId, timeoutMs = 1000) {
  if (!chrome.debugger || typeof chrome.debugger.attach !== "function") {
    return { ok: false, reason: "no_debugger_api" };
  }
  const capMs = Math.max(250, Math.min(3000, Number(timeoutMs) || 1000));
  const TIMED_OUT = Symbol("esc_dbg_timeout");
  return await TabDebuggerManager.withTabDebugger(
    tabId,
    async ({ target }) => {
      try {
        const downRes = await raceWithTimeout(
          chrome.debugger
            .sendCommand(target, "Input.dispatchKeyEvent", {
              type: "rawKeyDown",
              key: "Escape",
              code: "Escape",
              windowsVirtualKeyCode: 27,
              nativeVirtualKeyCode: 27,
            })
            .then(() => true),
          400,
          TIMED_OUT
        );
        if (downRes === TIMED_OUT) return { ok: false, reason: "dispatch_timeout" };
        const upRes = await raceWithTimeout(
          chrome.debugger
            .sendCommand(target, "Input.dispatchKeyEvent", {
              type: "keyUp",
              key: "Escape",
              code: "Escape",
              windowsVirtualKeyCode: 27,
              nativeVirtualKeyCode: 27,
            })
            .then(() => true),
          400,
          TIMED_OUT
        );
        if (upRes === TIMED_OUT) return { ok: false, reason: "dispatch_timeout" };
        return { ok: true };
      } catch (err) {
        const msg = String(err && err.message ? err.message : err).slice(0, 120);
        return { ok: false, reason: `dispatch_error:${msg}` };
      }
    },
    { timeoutMs: capMs, detachTimeoutMs: 400 }
  );
}

function makeDialogBlockedError(tabId, action) {
  return {
    ok: false,
    bridge: "extension",
    error_code: "BLOCKED_BY_BROWSER_DIALOG",
    tab_id: String(tabId),
    action: String(action || ""),
    error:
      `Browser tab ${tabId} appears blocked by a native JS dialog (e.g. 'Leave site?' / beforeunload / alert / confirm) during '${action}'. ` +
      "Retry navigate with force=True, call gui_browser_cdp(action='dismiss_dialog', accept=True/False), or dismiss the dialog manually.",
  };
}

// Fast liveness probe: when a native modal JS dialog (beforeunload/alert/confirm/prompt) is open,
// chrome.scripting.executeScript hangs completely even for a trivial `() => 1`, whereas a legitimately
// awaiting async Promise in eval_js does NOT block the JS event loop so `() => 1` resolves in <20ms!
async function isTabBlockedByDialog(tabId, probeTimeoutMs = 950) {
  try {
    const tabInfo = await chrome.tabs.get(tabId);
    if (!tabInfo || tabInfo.discarded) return false;
    const tabUrl = String(tabInfo.url || "");
    if (/^(chrome|edge|about|devtools|chrome-extension):/i.test(tabUrl)) return false;
  } catch {
    return false;
  }
  const STALLED = Symbol("stalled");
  try {
    const res = await raceWithTimeout(
      chrome.scripting.executeScript({
        target: { tabId },
        world: "ISOLATED",
        func: () => 1,
      }),
      probeTimeoutMs,
      STALLED
    );
    return res === STALLED;
  } catch {
    return false;
  }
}

async function dismissDialogViaDebugger(tabId, accept = true, promptText = null, timeoutMs = 1800) {
  if (!chrome.debugger || typeof chrome.debugger.attach !== "function") {
    return {
      ok: false,
      bridge: "extension",
      error_code: "EXTENSION_PERMISSION_MISSING",
      error: "Extension 'debugger' permission is not active. Reload the extension in chrome://extensions.",
    };
  }
  const tid = Number(tabId);
  const target = { tabId: tid };
  const capMs = Math.max(800, Math.min(4000, Number(timeoutMs) || 1800));
  const TIMED_OUT = Symbol("dismiss_timeout");
  const sess = TabDebuggerManager._getOrCreate(tid);
  const wasPreAttached = Boolean(sess.attached);
  sess.inFlight += 1;
  try {
    const start = Date.now();
    // If not already attached (pre-existing dialog), skip Page.enable (which routes to the paused renderer and hangs)
    // and attach + send Page.handleJavaScriptDialog directly within a tight 1.8s budget.
    // If already attached by wake_tab (with Page.enable already active), reuse the session without re-attaching or detaching!
    if (!wasPreAttached) {
      const att = await TabDebuggerManager.ensureAttached(tid, capMs);
      if (!att.ok) {
        if (att.reason === "attach_timeout") {
          return {
            ok: false,
            bridge: "extension",
            error_code: "DISMISS_DIALOG_TIMEOUT",
            timed_out: true,
            tab_id: String(tid),
            error: `Extension debugger attach timed out after ${capMs}ms while tab is blocked by a modal dialog.`,
          };
        }
        throw new Error(att.error || att.reason || "attach_failed");
      }
    }
    if (sess.wakeActive) {
      TabDebuggerManager.touchWake(tid);
    }
    const params = { accept: Boolean(accept) };
    if (promptText !== null && promptText !== undefined) {
      params.promptText = String(promptText);
    }
    const remMs = Math.max(400, capMs - (Date.now() - start));
    const handled = await raceWithTimeout(
      chrome.debugger.sendCommand(target, "Page.handleJavaScriptDialog", params).then(() => true),
      remMs,
      TIMED_OUT
    );
    if (handled === TIMED_OUT) {
      return {
        ok: false,
        bridge: "extension",
        error_code: "DISMISS_DIALOG_TIMEOUT",
        timed_out: true,
        tab_id: String(tid),
        error: `Extension Page.handleJavaScriptDialog timed out after ${capMs}ms.`,
      };
    }
    return {
      ok: true,
      bridge: "extension",
      tab_id: String(tid),
      dismissed: true,
      accept: Boolean(accept),
      method: wasPreAttached ? "debugger_active_session" : "debugger_transient",
    };
  } catch (err) {
    const errMsg = String(err && err.message ? err.message : err);
    // For transient sessions (not wakeActive), detach BEFORE liveness probe so executeScript isn't affected
    if (!sess.wakeActive && sess.inFlight <= 1 && sess.attached) {
      sess.attached = false;
      sess.pageEnabled = false;
      try {
        await raceWithTimeout(chrome.debugger.detach(target).catch(() => {}), 500, null);
      } catch {}
    }
    // Chromium CDP only tracks dialogs opened AFTER debugger attach + Page.enable; pre-existing dialogs
    // fast-fail with -32602 "No dialog is showing". Run an 800ms liveness probe to distinguish
    // a genuinely unblocked tab (~10ms) from a pre-existing modal dialog (stalls 800ms).
    const blocked = await isTabBlockedByDialog(tid, 800);
    if (blocked) {
      return {
        ok: false,
        bridge: "extension",
        error_code: "PREEXISTING_BROWSER_DIALOG",
        dialog_blocking: true,
        tab_id: String(tid),
        error: `Pre-existing native JS dialog is blocking tab ${tid} (CDP returned: ${errMsg}).`,
      };
    }
    const isNoDlg = /no dialog is showing/i.test(errMsg);
    return {
      ok: false,
      bridge: "extension",
      error_code: isNoDlg ? "NO_DIALOG" : "DISMISS_DIALOG_FAILED",
      dialog_blocking: false,
      tab_id: String(tid),
      error: errMsg,
    };
  } finally {
    sess.inFlight = Math.max(0, sess.inFlight - 1);
    if (sess.wakeActive) {
      TabDebuggerManager.touchWake(tid);
    } else if (sess.inFlight === 0) {
      await TabDebuggerManager.detachIfIdle(tid, 500);
    }
  }
}

async function ensureTabAwakeAndScriptable(tabId) {
  let tabInfo = await chrome.tabs.get(tabId);
  const tabUrl = String((tabInfo && tabInfo.url) || "");
  if (/^(chrome|edge|about|devtools|chrome-extension):/i.test(tabUrl)) {
    throw new Error(`Browser restricts scripting on internal page: ${tabUrl.split("?")[0]}`);
  }
  if (tabInfo && tabInfo.discarded) {
    // Auto-wake Chrome Memory-Saver sleeping tabs silently in the background (0 focus steal)
    await chrome.tabs.reload(tabId);
    const deadline = Date.now() + 12000;
    while (Date.now() < deadline) {
      await sleepMs(150);
      tabInfo = await chrome.tabs.get(tabId);
      if (tabInfo && !tabInfo.discarded && tabInfo.status === "complete") break;
    }
  }
  return tabInfo;
}

async function runInTab(tabId, func, args = [], world = "ISOLATED", opts = {}) {
  await ensureTabAwakeAndScriptable(tabId);
  const action = String(opts.action || "script");
  const maxWaitMs = Math.max(2000, Math.min(28000, Number(opts.maxWaitMs) || 12000));
  const checkAfterMs = Math.max(800, Math.min(maxWaitMs, Number(opts.checkDialogAfterMs) || 2200));
  const periodicProbe = Boolean(opts.periodicProbe);

  const execPromise = chrome.scripting
    .executeScript({
      target: { tabId },
      world,
      func,
      args,
    })
    .then((results) => ({ _done: true, results }))
    .catch((err) => ({ _done: true, err }));

  const start = Date.now();
  const TICK = Symbol("tick");
  let nextCheck = checkAfterMs;

  while (true) {
    const elapsed = Date.now() - start;
    const rem = maxWaitMs - elapsed;
    if (rem <= 0) {
      if (await isTabBlockedByDialog(tabId, 750)) {
        return makeDialogBlockedError(tabId, action);
      }
      throw new Error(`Script execution timed out after ${maxWaitMs}ms during '${action}'.`);
    }
    const slice = Math.min(rem, nextCheck);
    const outcome = await raceWithTimeout(execPromise, slice, TICK);
    if (outcome !== TICK) {
      if (outcome.err) throw outcome.err;
      const results = outcome.results;
      if (!results || !results.length) {
        throw new Error("Script execution returned no result.");
      }
      return results[0].result;
    }
    // Check if the tab renderer is blocked by a native Chrome JS dialog (beforeunload / alert / confirm)
    if (await isTabBlockedByDialog(tabId, 900)) {
      return makeDialogBlockedError(tabId, action);
    }
    if (!periodicProbe) {
      nextCheck = Math.min(2500, Math.max(500, maxWaitMs - (Date.now() - start)));
    } else {
      nextCheck = 2200;
    }
  }
}

// ============================================================================
// Self-contained in-page functions (auto-pierce open Shadow DOM; use
// getBoundingClientRect + getComputedStyle — NEVER offsetParent — so
// position:fixed React/AntD/Lark/Phoenix portals & dropdowns work cleanly).
// ============================================================================

function pageDisarmBeforeUnload() {
  try {
    window.onbeforeunload = null;
  } catch {}
  try {
    if (typeof BeforeUnloadEvent !== "undefined" && BeforeUnloadEvent.prototype) {
      BeforeUnloadEvent.prototype.preventDefault = function () {};
      Object.defineProperty(BeforeUnloadEvent.prototype, "returnValue", {
        configurable: true,
        get() {
          return "";
        },
        set() {},
      });
    }
  } catch {}
  try {
    if (!window.__wguiOrigAddEventListener) {
      const orig = window.addEventListener;
      window.__wguiOrigAddEventListener = orig;
      window.addEventListener = function (type, ...rest) {
        if (String(type || "").toLowerCase() === "beforeunload") return;
        return orig.call(this, type, ...rest);
      };
    }
  } catch {}
  return { ok: true, disarmed: true };
}

function pageQuerySelector(selector, limit) {
  function deepQueryAll(root, sel, acc) {
    try {
      for (const el of root.querySelectorAll(sel)) acc.push(el);
    } catch {}
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) deepQueryAll(el.shadowRoot, sel, acc);
    }
    return acc;
  }
  function isVisible(el) {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = window.getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden") return false;
    if (parseFloat(cs.opacity || "1") <= 0) return false;
    return true;
  }
  const found = deepQueryAll(document, selector, []);
  const cap = Math.max(1, Math.min(100, Number(limit) || 20));
  return {
    ok: true,
    count: found.length,
    matches: found.slice(0, cap).map((el, idx) => {
      const r = el.getBoundingClientRect();
      return {
        index: idx,
        tag: (el.tagName || "").toLowerCase(),
        id: el.id || "",
        role: el.getAttribute("role") || "",
        text: String(el.innerText || el.textContent || "").trim().slice(0, 160),
        value: typeof el.value === "string" ? (el.type === "password" && el.value ? "***" : el.value.slice(0, 120)) : null,
        href: el.getAttribute("href") || null,
        visible: isVisible(el),
        bounds: { x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height) },
      };
    }),
  };
}

function pageArmClickProbe() {
  try {
    if (window.__wguiClickProbe && typeof window.__wguiClickProbe.cleanup === "function") {
      window.__wguiClickProbe.cleanup();
    }
  } catch {}
  const state = { mousedown: false, click: false, trusted: false };
  const onDown = (e) => {
    state.mousedown = true;
    if (e && e.isTrusted) state.trusted = true;
  };
  const onClick = (e) => {
    state.click = true;
    if (e && e.isTrusted) state.trusted = true;
  };
  document.addEventListener("mousedown", onDown, true);
  document.addEventListener("click", onClick, true);
  const cleanup = () => {
    try { document.removeEventListener("mousedown", onDown, true); } catch {}
    try { document.removeEventListener("click", onClick, true); } catch {}
  };
  window.__wguiClickProbe = { state, cleanup };
  return { ok: true };
}

function pageConsumeClickProbe() {
  const probe = window.__wguiClickProbe;
  if (!probe) return { mousedown: false, click: false, trusted: false };
  try {
    if (typeof probe.cleanup === "function") probe.cleanup();
  } catch {}
  try { delete window.__wguiClickProbe; } catch { window.__wguiClickProbe = null; }
  const st = probe.state || {};
  return {
    mousedown: Boolean(st.mousedown),
    click: Boolean(st.click),
    trusted: Boolean(st.trusted),
  };
}

function pageArmWindowOpenSpy() {
  try {
    if (window.__wguiOpenSpy && typeof window.__wguiOpenSpy.origOpen === "function") {
      window.open = window.__wguiOpenSpy.origOpen;
    }
  } catch {}
  const origOpen = window.open;
  if (typeof origOpen !== "function") return { ok: false };
  const state = { popup_blocked: false, blocked_open_urls: [] };
  window.open = function (...args) {
    let win = null;
    try {
      win = origOpen.apply(this, args);
    } catch {
      win = null;
    }
    if (!win) {
      state.popup_blocked = true;
      const rawUrl = args.length > 0 ? args[0] : "";
      const strUrl = rawUrl !== null && rawUrl !== undefined ? String(rawUrl).trim() : "";
      if (strUrl) {
        try {
          state.blocked_open_urls.push(new URL(strUrl, location.href).href);
        } catch {
          state.blocked_open_urls.push(strUrl);
        }
      }
    }
    return win;
  };
  window.__wguiOpenSpy = { origOpen, state };
  return { ok: true };
}

function pageConsumeWindowOpenSpy() {
  const spy = window.__wguiOpenSpy;
  if (!spy) return { popup_blocked: false, blocked_open_urls: [] };
  try {
    if (typeof spy.origOpen === "function") window.open = spy.origOpen;
  } catch {}
  try { delete window.__wguiOpenSpy; } catch { window.__wguiOpenSpy = null; }
  const st = spy.state || {};
  const urls = Array.isArray(st.blocked_open_urls) ? Array.from(new Set(st.blocked_open_urls)) : [];
  return {
    popup_blocked: Boolean(st.popup_blocked),
    blocked_open_urls: urls,
  };
}

function pageDismissSelectDom() {
  const target = document.activeElement || window.__wguiLastSelectTrigger || document.body;
  const evInit = { key: "Escape", code: "Escape", keyCode: 27, which: 27, bubbles: true, composed: true };
  if (target) {
    try { target.dispatchEvent(new KeyboardEvent("keydown", evInit)); } catch {}
    try { target.dispatchEvent(new KeyboardEvent("keyup", evInit)); } catch {}
    try { if (typeof target.blur === "function") target.blur(); } catch {}
  }
  const trig = window.__wguiLastSelectTrigger;
  if (trig && trig !== target) {
    try { trig.dispatchEvent(new KeyboardEvent("keydown", evInit)); } catch {}
    try { trig.dispatchEvent(new KeyboardEvent("keyup", evInit)); } catch {}
    try { if (typeof trig.blur === "function") trig.blur(); } catch {}
  }
  return { ok: true };
}

function pageTriggerStoredClick(slot = "click") {
  const el =
    slot === "select_trigger"
      ? window.__wguiLastSelectTrigger
      : slot === "select_option"
      ? window.__wguiLastSelectOption
      : window.__wguiLastClickTarget;
  if (!el || !el.isConnected) {
    return { ok: false, error: `Stored target for slot '${slot}' is no longer connected.` };
  }
  const r = el.getBoundingClientRect();
  const cx = r.left + r.width / 2;
  const cy = r.top + r.height / 2;
  const common = { bubbles: true, cancelable: true, composed: true, clientX: cx, clientY: cy, button: 0, buttons: 1 };
  try { el.dispatchEvent(new PointerEvent("pointerdown", common)); } catch {}
  try { el.dispatchEvent(new MouseEvent("mousedown", common)); } catch {}
  try { el.dispatchEvent(new PointerEvent("pointerup", { ...common, buttons: 0 })); } catch {}
  try { el.dispatchEvent(new MouseEvent("mouseup", { ...common, buttons: 0 })); } catch {}
  try { el.click(); } catch {}
  return { ok: true, clicked: true, slot };
}

function pageClickSelector(selector, index, performClick = true) {
  function deepQueryAll(root, sel, acc) {
    try {
      for (const el of root.querySelectorAll(sel)) acc.push(el);
    } catch {}
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) deepQueryAll(el.shadowRoot, sel, acc);
    }
    return acc;
  }
  const found = deepQueryAll(document, selector, []);
  const idx = Math.max(0, Number(index) || 0);
  if (idx >= found.length) {
    return { ok: false, error: `Selector '${selector}' matched ${found.length} element(s); index ${idx} out of range.` };
  }
  const el = found[idx];
  try {
    el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
  } catch {}
  try {
    el.focus({ preventScroll: true });
  } catch {
    try { el.focus(); } catch {}
  }
  const r = el.getBoundingClientRect();
  const cx = r.left + r.width / 2;
  const cy = r.top + r.height / 2;
  const inViewport = r.width > 0 && r.height > 0 && cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight;
  window.__wguiLastClickTarget = el;
  if (performClick) {
    const common = { bubbles: true, cancelable: true, composed: true, clientX: cx, clientY: cy, button: 0, buttons: 1 };
    try { el.dispatchEvent(new PointerEvent("pointerdown", common)); } catch {}
    try { el.dispatchEvent(new MouseEvent("mousedown", common)); } catch {}
    try { el.dispatchEvent(new PointerEvent("pointerup", { ...common, buttons: 0 })); } catch {}
    try { el.dispatchEvent(new MouseEvent("mouseup", { ...common, buttons: 0 })); } catch {}
    el.click();
  }
  return {
    ok: true,
    clicked: Boolean(performClick),
    tag: (el.tagName || "").toLowerCase(),
    text: String(el.innerText || el.textContent || "").trim().slice(0, 100),
    tab_hidden: Boolean(document.hidden),
    in_viewport: inViewport,
    cx,
    cy,
    w: r.width,
    h: r.height,
    bounds: { x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height) },
  };
}

function pageClickText(targetText, exact, index, scopeSelector, performClick = true) {
  const norm = (s) => String(s || "").replace(/\s+/g, " ").trim();
  const needle = norm(targetText);
  if (!needle) return { ok: false, error: "Provide non-empty text for action='click_text'." };
  const needleLow = needle.toLowerCase();

  const MODAL_SEL = [
    '[role="dialog"]',
    '[role="alertdialog"]',
    "dialog[open]",
    ".ant-modal-wrap",
    ".ant-modal",
    ".el-dialog__wrapper",
    ".el-dialog",
    ".el-message-box__wrapper",
    ".mtd-modal-wrap",
    ".ud__modal__wrap",
    ".ud__dialog__wrap",
    '[class*="modal-wrap"]',
    '[class*="dialog-wrap"]',
    '[class*="modal-dialog"]',
  ].join(", ");

  const HIDDEN_MODAL_CLASS_RE = /\b(ant-modal-hidden|ant-modal-wrap-hidden|el-dialog--hidden|modal-hidden|dialog-hidden|is-hidden|v-leave|v-leave-active|v-leave-to)\b/i;

  function parentAcrossShadow(node) {
    if (!node) return null;
    if (node.parentElement) return node.parentElement;
    const rn = node.getRootNode ? node.getRootNode() : null;
    if (rn && rn.host && rn.host !== node) return rn.host;
    return null;
  }

  function containsAcrossShadow(container, el) {
    let cur = el;
    while (cur) {
      if (cur === container) return true;
      cur = parentAcrossShadow(cur);
    }
    return false;
  }

  function deepQueryFirst(root, sel) {
    try {
      const hit = root.querySelector(sel);
      if (hit) return hit;
    } catch {}
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) {
        const inner = deepQueryFirst(el.shadowRoot, sel);
        if (inner) return inner;
      }
    }
    return null;
  }

  function isTrulyVisible(el, checkSelfPointerEvents = false) {
    if (!el || !el.isConnected) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    let cur = el;
    while (cur && cur.nodeType === 1) {
      if (cur.hidden === true || cur.hasAttribute("inert")) return false;
      if (cur.getAttribute("aria-hidden") === "true") return false;
      if (cur.tagName === "DIALOG" && !cur.open) return false;
      const clsStr = typeof cur.className === "string" ? cur.className : "";
      if (clsStr && HIDDEN_MODAL_CLASS_RE.test(clsStr)) return false;
      const cs = window.getComputedStyle(cur);
      if (cs.display === "none" || cs.visibility === "hidden" || cs.visibility === "collapse") return false;
      if (parseFloat(cs.opacity || "1") <= 0) return false;
      if (cur === el && checkSelfPointerEvents && cs.pointerEvents === "none") return false;
      const isModalWrap =
        (cur.matches && (cur.matches('.ant-modal-wrap, .el-dialog__wrapper, .el-message-box__wrapper, [role="dialog"], [role="alertdialog"], dialog') ||
          /modal-wrap|dialog-wrap|modal-dialog/i.test(clsStr)));
      if (isModalWrap) {
        if (cs.pointerEvents === "none") return false;
        const mr = cur.getBoundingClientRect();
        if (mr.width <= 0 || mr.height <= 0) return false;
      }
      if (cur !== el && (cs.overflow === "hidden" || cs.overflowX === "hidden" || cs.overflowY === "hidden")) {
        const cr = cur.getBoundingClientRect();
        if (cr.width <= 0 || cr.height <= 0) return false;
      }
      if (cur === document.documentElement || cur === document.body) break;
      cur = parentAcrossShadow(cur);
    }
    return true;
  }

  function effectiveZIndex(el) {
    let maxZ = 0;
    let cur = el;
    while (cur && cur.nodeType === 1 && cur !== document.documentElement) {
      const cs = window.getComputedStyle(cur);
      const z = parseInt(cs.zIndex, 10);
      if (Number.isFinite(z) && z > maxZ && (cs.position !== "static" || z > 0)) {
        maxZ = z;
      }
      cur = parentAcrossShadow(cur);
    }
    return maxZ;
  }

  function isInteractive(el) {
    const tag = (el.tagName || "").toLowerCase();
    if (["button", "a", "label", "option", "summary"].includes(tag)) return true;
    if (tag === "input" && ["button", "submit", "reset", "checkbox", "radio"].includes((el.type || "").toLowerCase())) return true;
    const role = (el.getAttribute("role") || "").toLowerCase();
    if (["button", "link", "option", "menuitem", "menuitemradio", "menuitemcheckbox", "tab", "radio", "checkbox", "switch", "treeitem"].includes(role)) return true;
    if (el.hasAttribute("onclick") || el.tabIndex >= 0) return true;
    try {
      if (window.getComputedStyle(el).cursor === "pointer") return true;
    } catch {}
    return false;
  }

  function getElLabel(el) {
    const tag = (el.tagName || "").toLowerCase();
    if (tag === "input" && ["button", "submit", "reset"].includes((el.type || "").toLowerCase())) {
      return norm(el.value || el.getAttribute("aria-label") || "");
    }
    const t = norm(el.innerText || el.textContent || "");
    if (t) return t;
    return norm(el.getAttribute("aria-label") || el.getAttribute("title") || "");
  }

  const root = scopeSelector ? deepQueryFirst(document, scopeSelector) : document;
  if (!root) return { ok: false, error: `Scope selector '${scopeSelector}' not found.` };

  const allEls = [];
  function collect(node) {
    const nodes = node.querySelectorAll ? node.querySelectorAll("*") : [];
    for (const el of nodes) {
      allEls.push(el);
      if (el.shadowRoot) collect(el.shadowRoot);
    }
  }
  collect(root);

  const rawHits = [];
  for (const el of allEls) {
    const tag = (el.tagName || "").toLowerCase();
    if (tag === "html" || tag === "body" || tag === "script" || tag === "style" || tag === "noscript" || tag === "head") continue;
    if (!isTrulyVisible(el, false)) continue;
    const lbl = getElLabel(el);
    if (!lbl || lbl.length > 300) continue;
    const low = lbl.toLowerCase();
    const isExact = low === needleLow;
    if (exact && !isExact) continue;
    if (!exact && !low.includes(needleLow)) continue;
    const r = el.getBoundingClientRect();
    const area = Math.max(1, r.width * r.height);
    rawHits.push({ el, lbl, isExact, interactive: isInteractive(el), area, rect: r });
  }

  // Drop wrapper containers when a matching descendant already exists (keep innermost interactive match)
  const filtered = rawHits.filter((h) => {
    for (const other of rawHits) {
      if (other.el !== h.el && h.el.contains(other.el)) {
        // Keep an interactive button/a wrapping a plain span child!
        if (h.interactive && !other.interactive && h.isExact === other.isExact) continue;
        return false;
      }
    }
    return true;
  });

  // If an interactive ancestor directly wraps a matched non-interactive span, promote to the interactive element
  const promoted = [];
  const seen = new Set();
  for (const h of filtered) {
    let target = h.el;
    if (!h.interactive) {
      const anc = target.closest(
        'button, a, [role="button"], [role="option"], [role="menuitem"], [role="tab"], [role="radio"], [role="checkbox"], [role="switch"], label, li'
      );
      if (anc && isTrulyVisible(anc, true)) {
        const ancLbl = getElLabel(anc);
        if (ancLbl.length <= Math.max(h.lbl.length + 24, 60)) {
          target = anc;
        }
      }
    }
    if (!isTrulyVisible(target, true)) continue;
    if (seen.has(target)) continue;
    seen.add(target);
    const r = target.getBoundingClientRect();
    const lbl = getElLabel(target);
    const low = lbl.toLowerCase();
    promoted.push({
      el: target,
      lbl,
      isExact: low === needleLow,
      interactive: isInteractive(target),
      area: Math.max(1, r.width * r.height),
      rect: r,
    });
  }

  promoted.sort((a, b) => {
    if (a.isExact !== b.isExact) return a.isExact ? -1 : 1;
    if (a.interactive !== b.interactive) return a.interactive ? -1 : 1;
    if (a.lbl.length !== b.lbl.length) return a.lbl.length - b.lbl.length;
    return a.area - b.area;
  });

  const idx = Math.max(0, Number(index) || 0);
  let candidates = promoted;
  let scopedToTopModal = false;
  const totalVisibleMatches = promoted.length;

  // Top-layer visible modal priority: when user didn't pass scopeSelector or explicit non-0 index,
  // prefer candidates inside the topmost visible modal/dialog over lower/background elements!
  if (!scopeSelector && idx === 0 && promoted.length > 0) {
    const rawModals = [];
    for (let di = 0; di < allEls.length; di++) {
      const m = allEls[di];
      try {
        if (!m.matches || !m.matches(MODAL_SEL)) continue;
      } catch {
        continue;
      }
      if (!isTrulyVisible(m, true)) continue;
      const mr = m.getBoundingClientRect();
      if (mr.width < 80 || mr.height < 40) continue;
      rawModals.push({ el: m, domOrder: di, z: effectiveZIndex(m) });
    }
    if (rawModals.length > 0) {
      // Collapse nested modal elements (e.g. .ant-modal-wrap > .ant-modal > [role=dialog]) into top-level modal groups
      const groups = [];
      for (const m of rawModals) {
        let merged = false;
        for (const g of groups) {
          if (containsAcrossShadow(g.el, m.el)) {
            if (m.z > g.z) g.z = m.z;
            if (m.domOrder > g.domOrder) g.domOrder = m.domOrder;
            merged = true;
            break;
          }
          if (containsAcrossShadow(m.el, g.el)) {
            g.el = m.el;
            if (m.z > g.z) g.z = m.z;
            if (m.domOrder > g.domOrder) g.domOrder = m.domOrder;
            merged = true;
            break;
          }
        }
        if (!merged) groups.push({ ...m });
      }
      groups.sort((a, b) => {
        if (a.z !== b.z) return b.z - a.z;
        return b.domOrder - a.domOrder;
      });
      const topModal = groups[0];
      const modalHits = promoted.filter((h) => containsAcrossShadow(topModal.el, h.el));
      if (modalHits.length > 0) {
        candidates = modalHits;
        scopedToTopModal = true;
      }
    }
  }

  if (idx >= candidates.length) {
    return {
      ok: false,
      error: `No visible element matched text '${needle}' (exact=${Boolean(exact)}); found ${candidates.length} match(es), index=${idx}.`,
      matched_count: candidates.length,
    };
  }

  const chosen = candidates[idx];
  const el = chosen.el;
  try { el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" }); } catch {}
  try { el.focus({ preventScroll: true }); } catch { try { el.focus(); } catch {} }
  const r = el.getBoundingClientRect();
  const cx = r.left + r.width / 2;
  const cy = r.top + r.height / 2;
  const inViewport = r.width > 0 && r.height > 0 && cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight;
  window.__wguiLastClickTarget = el;
  if (performClick) {
    const common = { bubbles: true, cancelable: true, composed: true, clientX: cx, clientY: cy, button: 0, buttons: 1 };
    try { el.dispatchEvent(new PointerEvent("pointerdown", common)); } catch {}
    try { el.dispatchEvent(new MouseEvent("mousedown", common)); } catch {}
    try { el.dispatchEvent(new PointerEvent("pointerup", { ...common, buttons: 0 })); } catch {}
    try { el.dispatchEvent(new MouseEvent("mouseup", { ...common, buttons: 0 })); } catch {}
    el.click();
  }

  const out = {
    ok: true,
    clicked: Boolean(performClick),
    matched_count: candidates.length,
    index: idx,
    exact_match: chosen.isExact,
    tag: (el.tagName || "").toLowerCase(),
    role: el.getAttribute("role") || "",
    text: chosen.lbl.slice(0, 120),
    tab_hidden: Boolean(document.hidden),
    in_viewport: inViewport,
    cx,
    cy,
    w: r.width,
    h: r.height,
    bounds: { x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height) },
  };
  if (scopedToTopModal) {
    out.scoped_to_top_modal = true;
    if (totalVisibleMatches !== candidates.length) {
      out.total_visible_matches = totalVisibleMatches;
    }
  }
  return out;
}

function pageFillSelector(selector, text, clear, pressEnter, index, blurMode) {
  function deepQueryAll(root, sel, acc) {
    try {
      for (const el of root.querySelectorAll(sel)) acc.push(el);
    } catch {}
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) deepQueryAll(el.shadowRoot, sel, acc);
    }
    return acc;
  }
  const found = deepQueryAll(document, selector, []);
  const idx = Math.max(0, Number(index) || 0);
  if (idx >= found.length) {
    return { ok: false, error: `Selector '${selector}' matched ${found.length} element(s); index ${idx} out of range.` };
  }
  const el = found[idx];
  try { el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" }); } catch {}
  try { el.focus({ preventScroll: true }); } catch { try { el.focus(); } catch {} }

  const strText = String(text ?? "");
  let valueAfter = null;

  if (el.isContentEditable) {
    const nextVal = clear ? strText : String(el.textContent || "") + strText;
    el.textContent = nextVal;
    try {
      el.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, data: strText, inputType: "insertText" }));
    } catch {
      el.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
    }
    el.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
    valueAfter = String(el.innerText || el.textContent || "");
  } else {
    const prevVal = String(el.value ?? "");
    const nextVal = clear ? strText : prevVal + strText;
    const tag = (el.tagName || "").toUpperCase();
    const proto =
      tag === "TEXTAREA"
        ? HTMLTextAreaElement.prototype
        : tag === "SELECT"
        ? HTMLSelectElement.prototype
        : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
    if (setter) setter.call(el, nextVal);
    else el.value = nextVal;
    // Reset React 16+ internal value tracker so controlled inputs ALWAYS fire onChange
    try {
      const tracker = el._valueTracker;
      if (tracker && typeof tracker.setValue === "function") {
        tracker.setValue(prevVal);
      }
    } catch {}
    try {
      el.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, data: strText, inputType: "insertText" }));
    } catch {
      el.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
    }
    el.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
    valueAfter = el.type === "password" && el.value ? "***" : String(el.value ?? "");
  }

  if (pressEnter) {
    el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, composed: true }));
    el.dispatchEvent(new KeyboardEvent("keypress", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, composed: true }));
    el.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, composed: true }));
    if (el.form && typeof el.form.requestSubmit === "function") {
      try { el.form.requestSubmit(); } catch {}
    }
  }

  // Smart blur: fire blur for normal React controlled inputs so validation runs,
  // but skip auto-blur for autocomplete/combobox inputs so dropdown menus stay open!
  const role = (el.getAttribute("role") || "").toLowerCase();
  const isCombobox =
    role === "combobox" ||
    el.hasAttribute("aria-autocomplete") ||
    (el.getAttribute("aria-haspopup") || "").toLowerCase() === "listbox" ||
    Boolean(el.closest('[role="combobox"], .ant-select, [class*="select-selector"]'));
  const shouldBlur = blurMode === true || (blurMode === null && !isCombobox && !pressEnter);
  if (shouldBlur) {
    try { el.dispatchEvent(new FocusEvent("blur", { bubbles: false, composed: true })); } catch {}
    try { el.dispatchEvent(new FocusEvent("focusout", { bubbles: true, composed: true })); } catch {}
  }

  return {
    ok: true,
    filled: true,
    tag: (el.tagName || "").toLowerCase(),
    value_after: valueAfter,
    blurred: shouldBlur,
  };
}

function pageSnapshotForm(scopeSelector, limit) {
  const norm = (s) => String(s || "").replace(/\s+/g, " ").trim();
  const cap = Math.max(1, Math.min(150, Number(limit) || 80));

  function deepQueryFirst(root, sel) {
    try {
      const hit = root.querySelector(sel);
      if (hit) return hit;
    } catch {}
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) {
        const inner = deepQueryFirst(el.shadowRoot, sel);
        if (inner) return inner;
      }
    }
    return null;
  }

  function isVisible(el) {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = window.getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden") return false;
    if (parseFloat(cs.opacity || "1") <= 0) return false;
    return true;
  }

  function cssEscapeIdent(s) {
    if (typeof CSS !== "undefined" && CSS.escape) return CSS.escape(s);
    return String(s).replace(/([^\w-])/g, "\\$1");
  }

  function buildSelector(el) {
    if (el.id) {
      const idSel = "#" + cssEscapeIdent(el.id);
      try {
        if (document.querySelectorAll(idSel).length === 1) return idSel;
      } catch {}
    }
    const tag = (el.tagName || "").toLowerCase();
    const name = el.getAttribute("name");
    if (name) {
      const nSel = `${tag}[name="${name.replace(/"/g, '\\"')}"]`;
      try {
        if (document.querySelectorAll(nSel).length === 1) return nSel;
      } catch {}
    }
    const tid = el.getAttribute("data-testid") || el.getAttribute("data-test-id");
    if (tid) {
      const tSel = `[data-testid="${tid.replace(/"/g, '\\"')}"]`;
      try {
        if (document.querySelectorAll(tSel).length === 1) return tSel;
      } catch {}
    }
    // Compact nth-of-type path up to 4 levels
    const parts = [];
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && cur !== document.body && depth < 4) {
      if (cur.id) {
        parts.unshift("#" + cssEscapeIdent(cur.id));
        break;
      }
      const t = cur.tagName.toLowerCase();
      let nth = 1;
      let sib = cur.previousElementSibling;
      while (sib) {
        if (sib.tagName === cur.tagName) nth++;
        sib = sib.previousElementSibling;
      }
      parts.unshift(`${t}:nth-of-type(${nth})`);
      cur = cur.parentElement;
      depth++;
    }
    return parts.join(" > ") || tag;
  }

  function findFormItemContainer(el) {
    return el.closest(
      '.ant-form-item, .ud__form-item, .atsx-form-item, [class*="form-item"], [class*="formItem"], [class*="field-wrapper"], [class*="FormItem"], fieldset, .form-group'
    );
  }

  function extractLabel(el, container) {
    if (el.id) {
      try {
        const lbl = document.querySelector(`label[for="${cssEscapeIdent(el.id)}"]`);
        if (lbl) {
          const t = norm(lbl.innerText || lbl.textContent);
          if (t) return t.slice(0, 80);
        }
      } catch {}
    }
    const wrapLabel = el.closest("label");
    if (wrapLabel) {
      const clone = wrapLabel.cloneNode(true);
      clone.querySelectorAll("input,textarea,select").forEach((n) => n.remove());
      const t = norm(clone.textContent);
      if (t) return t.slice(0, 80);
    }
    const ariaLbl = norm(el.getAttribute("aria-label") || "");
    if (ariaLbl) return ariaLbl.slice(0, 80);
    const labelledBy = el.getAttribute("aria-labelledby");
    if (labelledBy) {
      const txt = labelledBy
        .split(/\s+/)
        .map((id) => norm((document.getElementById(id) || {}).innerText || ""))
        .filter(Boolean)
        .join(" ");
      if (txt) return txt.slice(0, 80);
    }
    if (container) {
      const lblNode = container.querySelector(
        'label, .ant-form-item-label, [class*="form-item-label"], [class*="label"], [class*="title"], legend'
      );
      if (lblNode && !lblNode.contains(el)) {
        const t = norm(lblNode.innerText || lblNode.textContent);
        if (t && t.length <= 80) return t;
      }
    }
    const ph = norm(el.getAttribute("placeholder") || "");
    if (ph) return ph.slice(0, 80);
    return norm(el.getAttribute("name") || el.id || "");
  }

  function extractRequired(el, container, labelText) {
    if (el.required || el.getAttribute("aria-required") === "true") return true;
    if (labelText && (labelText.startsWith("*") || labelText.endsWith("*"))) return true;
    if (container) {
      if (container.querySelector('.ant-form-item-required, [class*="required"]')) return true;
    }
    return false;
  }

  function extractError(el, container) {
    const errId = el.getAttribute("aria-errormessage");
    if (errId) {
      const node = document.getElementById(errId);
      if (node && isVisible(node)) {
        const t = norm(node.innerText || node.textContent);
        if (t) return t.slice(0, 120);
      }
    }
    if (container) {
      const errNode = container.querySelector(
        '.ant-form-item-explain-error, [role="alert"], [class*="error-msg"], [class*="error-tip"], [class*="errorMessage"], [class*="invalid-feedback"], [class*="field-error"]'
      );
      if (errNode && isVisible(errNode)) {
        const t = norm(errNode.innerText || errNode.textContent);
        if (t) return t.slice(0, 120);
      }
    }
    if (el.getAttribute("aria-invalid") === "true") return "invalid";
    return "";
  }

  const root = scopeSelector ? deepQueryFirst(document, scopeSelector) : document;
  if (!root) return { ok: false, error: `Scope selector '${scopeSelector}' not found.` };

  const allControls = [];
  const allButtons = [];
  const CONTROL_SEL =
    'input:not([type="hidden"]):not([type="button"]):not([type="submit"]):not([type="reset"]), textarea, select, [contenteditable="true"], [role="combobox"], [role="textbox"], [role="checkbox"], [role="radio"], [role="switch"]';
  const BUTTON_SEL = 'button, input[type="submit"], input[type="button"], [role="button"]';

  function collect(node) {
    try {
      for (const el of node.querySelectorAll(CONTROL_SEL)) allControls.push(el);
    } catch {}
    try {
      for (const el of node.querySelectorAll(BUTTON_SEL)) allButtons.push(el);
    } catch {}
    for (const el of node.querySelectorAll("*")) {
      if (el.shadowRoot) collect(el.shadowRoot);
    }
  }
  collect(root);

  const fields = [];
  const seen = new Set();
  for (const el of allControls) {
    if (fields.length >= cap) break;
    if (seen.has(el)) continue;
    const tag = (el.tagName || "").toLowerCase();
    const type = tag === "input" ? (el.getAttribute("type") || "text").toLowerCase() : tag === "textarea" || tag === "select" ? tag : (el.getAttribute("role") || "contenteditable");
    const vis = isVisible(el);
    // Keep visually hidden <input type="file"> (common in AntD/Beisen/Lark upload widgets!)
    if (!vis && type !== "file") continue;
    // Skip custom role wrapper if it wraps an already-captured native input
    if (tag !== "input" && tag !== "textarea" && tag !== "select" && el.querySelector("input, textarea, select")) {
      continue;
    }
    seen.add(el);
    const container = findFormItemContainer(el);
    const label = extractLabel(el, container);
    const required = extractRequired(el, container, label);
    const err = extractError(el, container);

    let val = "";
    if (type === "password") {
      val = el.value ? "***" : "";
    } else if (type === "checkbox" || type === "radio" || type === "switch") {
      const checked = tag === "input" ? Boolean(el.checked) : el.getAttribute("aria-checked") === "true";
      val = checked ? (el.value && el.value !== "on" ? String(el.value) : "checked") : "";
    } else if (type === "file") {
      val = el.files && el.files.length ? Array.from(el.files).map((f) => f.name).join(", ") : "";
    } else if (tag === "select") {
      const opt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
      val = opt ? norm(opt.textContent) : String(el.value || "");
    } else if (tag === "input" || tag === "textarea") {
      val = String(el.value || "");
      // For AntD/Lark custom select where input is search box and selected value sits in sibling tag
      if (!val && container && (el.getAttribute("role") === "combobox" || el.closest(".ant-select, [class*='select']"))) {
        const selWrap = el.closest(".ant-select, [class*='select']");
        const selVal = selWrap && selWrap.querySelector(".ant-select-selection-item, [class*='select-value'], [class*='selection-item']");
        if (selVal) val = norm(selVal.innerText || selVal.textContent);
      }
    } else {
      val = norm(el.innerText || el.textContent || "");
    }

    const item = {
      index: fields.length,
      selector: buildSelector(el),
      label: label.replace(/^\*\s*|\s*\*$/g, ""),
      required,
      type,
      value: val.slice(0, 120),
      error: err,
    };
    const ph = norm(el.getAttribute("placeholder") || "");
    if (ph && ph !== item.label) item.placeholder = ph.slice(0, 80);
    if (el.disabled || el.getAttribute("aria-disabled") === "true") item.disabled = true;
    if (type === "file" && !vis) item.hidden_file_input = true;
    if (tag === "select" && el.options && el.options.length) {
      item.options = Array.from(el.options).slice(0, 12).map((o) => norm(o.textContent)).filter(Boolean);
    }
    fields.push(item);
  }

  const buttons = [];
  const seenBtn = new Set();
  for (const b of allButtons) {
    if (buttons.length >= 25) break;
    if (seenBtn.has(b) || !isVisible(b)) continue;
    seenBtn.add(b);
    const txt = norm(
      (b.tagName || "").toLowerCase() === "input"
        ? b.value || b.getAttribute("aria-label") || ""
        : b.innerText || b.textContent || b.getAttribute("aria-label") || ""
    );
    if (!txt) continue;
    const bObj = {
      selector: buildSelector(b),
      text: txt.slice(0, 60),
    };
    if (b.disabled || b.getAttribute("aria-disabled") === "true") bObj.disabled = true;
    buttons.push(bObj);
  }

  const tabHidden = Boolean(document.hidden);
  const res = {
    ok: true,
    url: location.href,
    title: document.title || "",
    tab_hidden: tabHidden,
    field_count: fields.length,
    fields,
    button_count: buttons.length,
    buttons,
  };
  if (tabHidden && fields.length === 0) {
    res.hint = "tab_occluded_throttled";
  }
  return res;
}

function pageWaitForProbe(selector, text, textGone, urlContains) {
  function deepQueryAll(root, sel, acc) {
    try {
      for (const el of root.querySelectorAll(sel)) acc.push(el);
    } catch {}
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) deepQueryAll(el.shadowRoot, sel, acc);
    }
    return acc;
  }
  function isVisible(el) {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = window.getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden") return false;
    if (parseFloat(cs.opacity || "1") <= 0) return false;
    return true;
  }

  const curUrl = location.href || "";
  const curTitle = document.title || "";
  let bodyText = null;
  const getBodyText = () => {
    if (bodyText === null) {
      bodyText = String((document.body && (document.body.innerText || document.body.textContent)) || "");
    }
    return bodyText;
  };

  let selectorMatched = true;
  if (selector) {
    const els = deepQueryAll(document, selector, []);
    selectorMatched = els.some((el) => isVisible(el));
  }
  let textMatched = true;
  if (text) {
    textMatched = getBodyText().includes(String(text));
  }
  let textGoneMatched = true;
  if (textGone) {
    textGoneMatched = !getBodyText().includes(String(textGone));
  }
  let urlMatched = true;
  if (urlContains) {
    urlMatched = curUrl.toLowerCase().includes(String(urlContains).toLowerCase());
  }

  return {
    ok: true,
    matched: Boolean(selectorMatched && textMatched && textGoneMatched && urlMatched),
    selector_matched: selectorMatched,
    text_matched: textMatched,
    text_gone_matched: textGoneMatched,
    url_matched: urlMatched,
    tab_hidden: Boolean(document.hidden),
    url: curUrl,
    title: curTitle,
  };
}

function pageGetText(selector, includeLinks, maxChars) {
  function deepQueryFirst(root, sel) {
    try {
      const hit = root.querySelector(sel);
      if (hit) return hit;
    } catch {}
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) {
        const inner = deepQueryFirst(el.shadowRoot, sel);
        if (inner) return inner;
      }
    }
    return null;
  }
  const root = selector ? deepQueryFirst(document, selector) : document.body;
  if (!root) return { ok: false, error: `Selector '${selector}' not found.` };
  const cap = Math.max(500, Math.min(200000, Number(maxChars) || 30000));
  const raw = String(root.innerText || root.textContent || "").trim();
  const truncated = raw.length > cap;
  const text = truncated ? raw.slice(0, cap) : raw;
  const tabHidden = Boolean(document.hidden);
  const out = {
    ok: true,
    title: document.title || "",
    url: location.href,
    tab_hidden: tabHidden,
    text,
    truncated,
    total_chars: raw.length,
  };
  if (tabHidden && raw.length < 40) {
    out.hint = "tab_occluded_throttled";
  }
  if (includeLinks) {
    const links = [];
    for (const a of root.querySelectorAll("a[href]")) {
      if (links.length >= 100) break;
      const lbl = String(a.innerText || a.textContent || "").trim().slice(0, 100);
      if (lbl || a.href) links.push({ text: lbl, href: a.href });
    }
    out.links = links;
  }
  return out;
}

function pageNetworkEntries(limit) {
  const cap = Math.max(1, Math.min(200, Number(limit) || 30));
  const entries = (performance.getEntriesByType("resource") || []).slice(-cap).map((e) => ({
    name: String(e.name || "").replace(/^([a-zA-Z][a-zA-Z0-9+.-]*:\/\/)[^/?#]+@/, "$1").split(/[?#]/)[0],
    initiatorType: e.initiatorType || "",
    duration_ms: Math.round((e.duration || 0) * 10) / 10,
    transferSize: e.transferSize || 0,
  }));
  return { ok: true, count: entries.length, entries };
}

async function pageEvalJs(expression, awaitPromise, timeoutMs) {
  function safeSerialize(val) {
    if (val === undefined) return null;
    if (val === null || typeof val === "boolean" || typeof val === "number" || typeof val === "string") return val;
    try {
      return JSON.parse(
        JSON.stringify(val, (_k, v) => (typeof v === "bigint" ? v.toString() : v))
      );
    } catch {
      try {
        return String(val);
      } catch {
        return "[Unserializable]";
      }
    }
  }
  try {
    const fn = new Function(`return (\n${expression}\n);`);
    let val = fn();
    const shouldAwait = awaitPromise !== false;
    if (shouldAwait && val !== null && (typeof val === "object" || typeof val === "function") && typeof val.then === "function") {
      const capMs = Math.max(500, Math.min(28000, Number(timeoutMs) || 12000));
      let timerId = null;
      const timeoutP = new Promise((_res, rej) => {
        timerId = setTimeout(() => {
          const err = new Error(`eval_js Promise timed out after ${capMs}ms`);
          err._wguiTimedOut = true;
          rej(err);
        }, capMs);
      });
      try {
        val = await Promise.race([Promise.resolve(val), timeoutP]);
      } finally {
        if (timerId !== null) clearTimeout(timerId);
      }
    }
    const tabHidden = Boolean(typeof document !== "undefined" && document.hidden);
    return { ok: true, value: safeSerialize(val), tab_hidden: tabHidden };
  } catch (err) {
    const tabHidden = Boolean(typeof document !== "undefined" && document.hidden);
    const out = {
      ok: false,
      error: String(err && err.message ? err.message : err),
      tab_hidden: tabHidden,
    };
    if (tabHidden && err && err._wguiTimedOut) {
      out.hint = "tab_occluded_throttled";
    }
    return out;
  }
}

function pagePrepareSelectTrigger(selector, label, index, optionTexts, multiple, exact) {
  const norm = (s) => String(s || "").replace(/\s+/g, " ").trim();
  function deepQueryAll(root, sel, acc) {
    try {
      for (const el of root.querySelectorAll(sel)) acc.push(el);
    } catch {}
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) deepQueryAll(el.shadowRoot, sel, acc);
    }
    return acc;
  }
  function isVisible(el) {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = window.getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden") return false;
    if (parseFloat(cs.opacity || "1") <= 0) return false;
    return true;
  }
  function findTriggerByLabel(lblText) {
    const needle = norm(lblText).toLowerCase();
    if (!needle) return null;
    const containers = deepQueryAll(
      document,
      '.ant-form-item, .el-form-item, .mtd-form-item, .ud__form-item, .atsx-form-item, [class*="form-item"], [class*="formItem"], [class*="FormItem"], [class*="field-wrapper"], fieldset, .form-group',
      []
    );
    const TRIGGER_SEL =
      'select, .ant-select-selector, .ant-select, .el-select, .mtd-select, .ud__select, [role="combobox"], [aria-haspopup="listbox"], [class*="select-selector"], [class*="select-trigger"], [class*="select"]';
    for (const cont of containers) {
      const lblEl = cont.querySelector(
        'label, .ant-form-item-label, .el-form-item__label, [class*="form-item-label"], [class*="label"], legend'
      );
      if (!lblEl) continue;
      const t = norm(lblEl.innerText || lblEl.textContent).replace(/^\*\s*|\s*\*$/g, "").toLowerCase();
      if (!t) continue;
      if (t === needle || t.includes(needle)) {
        const trig = cont.querySelector(TRIGGER_SEL);
        if (trig && isVisible(trig)) return { el: trig, container: cont };
      }
    }
    // Fallback: label[for=...]
    for (const lblEl of deepQueryAll(document, "label", [])) {
      const t = norm(lblEl.innerText || lblEl.textContent).replace(/^\*\s*|\s*\*$/g, "").toLowerCase();
      if (t === needle || t.includes(needle)) {
        const f = lblEl.getAttribute("for");
        if (f) {
          const target = document.getElementById(f);
          if (target) return { el: target, container: target.closest("form, div") };
        }
        const nested = lblEl.querySelector(TRIGGER_SEL);
        if (nested) return { el: nested, container: lblEl };
      }
    }
    return null;
  }

  let el = null;
  let container = null;
  const idx = Math.max(0, Number(index) || 0);
  if (selector) {
    const found = deepQueryAll(document, selector, []);
    if (idx < found.length) {
      el = found[idx];
      container = el.closest(
        '.ant-select, .el-select, .mtd-select, .ud__select, .ant-form-item, .el-form-item, [class*="select"], [class*="form-item"]'
      ) || el.parentElement;
    }
  } else if (label) {
    const hit = findTriggerByLabel(label);
    if (hit) {
      el = hit.el;
      container = hit.container;
    }
  }
  if (!el) {
    return {
      ok: false,
      error: selector
        ? `No select trigger matched selector '${selector}' (index=${idx}).`
        : `No select trigger found for label '${label}'.`,
    };
  }

  // Native <select> fast path (handles single & multiple cleanly without portal UI)
  if ((el.tagName || "").toLowerCase() === "select") {
    const targets = Array.isArray(optionTexts) ? optionTexts.map(norm).filter(Boolean) : [norm(optionTexts)].filter(Boolean);
    const isMulti = Boolean(multiple || el.multiple);
    const opts = Array.from(el.options || []);
    const matched = [];
    if (isMulti) {
      for (const o of opts) o.selected = false;
    }
    for (const t of targets) {
      const low = t.toLowerCase();
      let pick = opts.find((o) => norm(o.textContent).toLowerCase() === low || String(o.value || "").toLowerCase() === low);
      if (!pick && !exact) {
        pick = opts.find((o) => norm(o.textContent).toLowerCase().includes(low));
      }
      if (!pick) {
        return {
          ok: false,
          error: `Option '${t}' not found in native <select>. Available: ${opts.slice(0, 12).map((o) => norm(o.textContent)).join(", ")}`,
        };
      }
      pick.selected = true;
      matched.push(norm(pick.textContent));
      if (!isMulti) {
        const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")?.set;
        if (setter) setter.call(el, pick.value);
        else el.value = pick.value;
      }
    }
    el.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
    el.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
    try { el.dispatchEvent(new FocusEvent("blur", { bubbles: false, composed: true })); } catch {}
    const selectedNow = Array.from(el.selectedOptions || []).map((o) => norm(o.textContent));
    return {
      ok: true,
      native_done: true,
      selected: matched,
      value_after: selectedNow.join(", "),
      tab_hidden: Boolean(document.hidden),
      tag: "select",
    };
  }

  // Custom dropdown trigger (AntD / ElementUI / Formily / MTD / Lark / Beisen / ARIA combobox)
  const clickTarget =
    el.querySelector(".ant-select-selector, [class*='select-selector'], [role='combobox']") || el;
  try { clickTarget.scrollIntoView({ block: "center", inline: "center", behavior: "instant" }); } catch {}
  try { clickTarget.focus({ preventScroll: true }); } catch {}
  const r = clickTarget.getBoundingClientRect();
  const cx = r.left + r.width / 2;
  const cy = r.top + r.height / 2;
  const inViewport = r.width > 0 && r.height > 0 && cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight;
  window.__wguiLastSelectTrigger = clickTarget;
  window.__wguiLastSelectContainer =
    clickTarget.closest('.ant-select, .el-select, .mtd-select, .ud__select, [class*="select"]') || container || clickTarget;
  const searchInput =
    (clickTarget.tagName && clickTarget.tagName.toLowerCase() === "input" ? clickTarget : null) ||
    window.__wguiLastSelectContainer.querySelector('input:not([readonly]):not([type="hidden"])');
  return {
    ok: true,
    native_done: false,
    tab_hidden: Boolean(document.hidden),
    in_viewport: inViewport,
    cx,
    cy,
    w: r.width,
    h: r.height,
    has_search_input: Boolean(searchInput && !searchInput.disabled),
    tag: (clickTarget.tagName || "").toLowerCase(),
  };
}

function pageFilterSelectInput(queryText) {
  const cont = window.__wguiLastSelectContainer || window.__wguiLastSelectTrigger;
  if (!cont) return { ok: false };
  const inp =
    (cont.tagName && cont.tagName.toLowerCase() === "input" ? cont : null) ||
    cont.querySelector('input:not([readonly]):not([type="hidden"])');
  if (!inp || inp.disabled) return { ok: false };
  try { inp.focus({ preventScroll: true }); } catch {}
  const prev = String(inp.value || "");
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
  if (setter) setter.call(inp, String(queryText || ""));
  else inp.value = String(queryText || "");
  try {
    if (inp._valueTracker && typeof inp._valueTracker.setValue === "function") inp._valueTracker.setValue(prev);
  } catch {}
  try {
    inp.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, data: String(queryText || ""), inputType: "insertText" }));
  } catch {
    inp.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
  }
  return { ok: true };
}

function pageFindPortalOption(optionText, exact) {
  const norm = (s) => String(s || "").replace(/\s+/g, " ").trim();
  const needle = norm(optionText);
  const needleLow = needle.toLowerCase();
  function isVisible(el) {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = window.getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden") return false;
    if (parseFloat(cs.opacity || "1") <= 0) return false;
    return true;
  }
  const OPT_SEL = [
    ".ant-select-item-option",
    ".ant-select-dropdown-menu-item",
    ".ant-cascader-menu-item",
    ".el-select-dropdown__item",
    ".mtd-option",
    ".ud__select__option",
    '[role="option"]',
    '[role="menuitem"]',
    '[role="menuitemradio"]',
    '[role="menuitemcheckbox"]',
    '[class*="select-item"]',
    '[class*="select-option"]',
    '[class*="dropdown-item"]',
    '[class*="option-item"]',
    'li[class*="option"]',
  ].join(", ");

  const all = [];
  function collect(root) {
    try {
      for (const el of root.querySelectorAll(OPT_SEL)) all.push(el);
    } catch {}
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) collect(el.shadowRoot);
    }
  }
  collect(document);

  const visibleSamples = [];
  const matches = [];
  const seen = new Set();
  for (const el of all) {
    if (seen.has(el) || !isVisible(el)) continue;
    seen.add(el);
    if (
      el.getAttribute("aria-disabled") === "true" ||
      String(el.className || "").includes("disabled")
    ) {
      continue;
    }
    const lbl = norm(el.innerText || el.textContent || el.getAttribute("title") || "");
    if (!lbl || lbl.length > 200) continue;
    if (visibleSamples.length < 12) visibleSamples.push(lbl);
    const low = lbl.toLowerCase();
    const isExact = low === needleLow;
    if (exact && !isExact) continue;
    if (!exact && !low.includes(needleLow)) continue;
    const r = el.getBoundingClientRect();
    matches.push({ el, lbl, isExact, len: lbl.length, area: Math.max(1, r.width * r.height) });
  }
  if (!matches.length) {
    return { ok: true, found: false, tab_hidden: Boolean(document.hidden), visible_options: visibleSamples };
  }
  matches.sort((a, b) => {
    if (a.isExact !== b.isExact) return a.isExact ? -1 : 1;
    if (a.len !== b.len) return a.len - b.len;
    return a.area - b.area;
  });
  const chosen = matches[0];
  try { chosen.el.scrollIntoView({ block: "nearest", inline: "center", behavior: "instant" }); } catch {}
  const r = chosen.el.getBoundingClientRect();
  const cx = r.left + r.width / 2;
  const cy = r.top + r.height / 2;
  const inViewport = r.width > 0 && r.height > 0 && cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight;
  window.__wguiLastSelectOption = chosen.el;
  return {
    ok: true,
    found: true,
    text: chosen.lbl,
    exact_match: chosen.isExact,
    tab_hidden: Boolean(document.hidden),
    in_viewport: inViewport,
    cx,
    cy,
    w: r.width,
    h: r.height,
  };
}

function pageReadSelectValue() {
  const norm = (s) => String(s || "").replace(/\s+/g, " ").trim();
  const cont = window.__wguiLastSelectContainer || window.__wguiLastSelectTrigger;
  if (!cont || !cont.isConnected) return { value_after: "" };
  const tags = Array.from(
    cont.querySelectorAll(
      '.ant-select-selection-item, .el-select__tags-text, .mtd-select-tag, .ud__select__tag, [class*="selection-item"], [class*="select-value"], [class*="tag-content"]'
    )
  )
    .map((el) => norm(el.innerText || el.textContent || el.getAttribute("title") || ""))
    .filter(Boolean);
  if (tags.length) return { value_after: Array.from(new Set(tags)).join(", ") };
  const inp = cont.querySelector("input");
  if (inp && inp.value) return { value_after: norm(inp.value) };
  return { value_after: norm(cont.innerText || cont.textContent || "").slice(0, 120) };
}

async function pageSetDate(selector, label, values, index, pressEnter) {
  const norm = (s) => String(s || "").replace(/\s+/g, " ").trim();
  const waitTick = () =>
    new Promise((resolve) => {
      try {
        const mc = new MessageChannel();
        mc.port1.onmessage = () => resolve();
        mc.port2.postMessage(0);
      } catch {
        setTimeout(resolve, 0);
      }
    });
  const waitRender = async (ms = 45) => {
    // In background tabs (document.hidden === true), Chrome clamps setTimeout to >=1000ms.
    // Use unthrottled MessageChannel macrotasks for fast React/DOM ticks, keeping setTimeout for foreground async waits.
    if (document.hidden) {
      await waitTick();
      await waitTick();
      return;
    }
    await new Promise((resolve) => {
      setTimeout(resolve, ms);
    });
  };

  function flushCalendarAnimations(rootEl) {
    if (!rootEl || !rootEl.isConnected) return;
    const targets = [rootEl];
    try {
      for (const child of rootEl.querySelectorAll('[class*="-enter"], [class*="-leave"], [class*="-appear"]')) {
        targets.push(child);
      }
    } catch {}
    for (const el of targets) {
      for (const evName of ["animationend", "webkitAnimationEnd", "transitionend"]) {
        try {
          el.dispatchEvent(new Event(evName, { bubbles: true }));
        } catch {}
      }
    }
  }

  function deepQueryAll(root, sel, acc) {
    try {
      for (const el of root.querySelectorAll(sel)) acc.push(el);
    } catch {}
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) deepQueryAll(el.shadowRoot, sel, acc);
    }
    return acc;
  }

  const ENTER_ANIM_CLASS_RE = /(?:^|\s)[\w-]+-(?:enter|appear)(?:-active)?(?:\s|$)/;
  const LEAVE_ANIM_CLASS_RE = /(?:^|\s)[\w-]+-leave(?:-active|-to)?(?:\s|$)/;
  const HIDDEN_CAL_CLASS_RE = /\b(ant-calendar-picker-container-hidden|ant-picker-dropdown-hidden)\b/;

  function isVisible(el, allowEnterOpacityZero = false) {
    if (!el || !el.isConnected) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    let cur = el;
    while (cur && cur.nodeType === 1) {
      if (cur.hidden === true) return false;
      const clsStr = typeof cur.className === "string" ? cur.className : "";
      if (HIDDEN_CAL_CLASS_RE.test(clsStr)) return false;
      const cs = window.getComputedStyle(cur);
      if (cs.display === "none" || cs.visibility === "hidden") return false;
      if (parseFloat(cs.opacity || "1") <= 0) {
        const isEntering = allowEnterOpacityZero || ENTER_ANIM_CLASS_RE.test(clsStr);
        if (!isEntering) return false;
      }
      if (cur === document.body || cur === document.documentElement) break;
      cur = cur.parentElement || (cur.getRootNode && cur.getRootNode().host) || null;
    }
    return true;
  }

  function parseDateParts(raw) {
    let s = norm(raw);
    if (!s) return { kind: "empty", canonical: "" };
    // Normalize Chinese dates ("2027年6月30日", "2019年9月") & separators ("/", ".")
    s = s.replace(/年/g, "-").replace(/月/g, "-").replace(/日/g, "").replace(/[/.]/g, "-").replace(/-+$/g, "");
    const mFull = s.match(/^(\d{4})-(\d{1,2})-(\d{1,2})(?:\b|T|\s)/) || s.match(/^(\d{4})-(\d{1,2})-(\d{1,2})$/);
    if (mFull) {
      const y = Number(mFull[1]);
      const mo = Number(mFull[2]);
      const d = Number(mFull[3]);
      const pad2 = (n) => (n < 10 ? "0" + n : String(n));
      return { kind: "date", year: y, month: mo, day: d, canonical: `${y}-${pad2(mo)}-${pad2(d)}` };
    }
    const mYm = s.match(/^(\d{4})-(\d{1,2})$/);
    if (mYm) {
      const y = Number(mYm[1]);
      const mo = Number(mYm[2]);
      const pad2 = (n) => (n < 10 ? "0" + n : String(n));
      return { kind: "month", year: y, month: mo, canonical: `${y}-${pad2(mo)}` };
    }
    const mY = s.match(/^(\d{4})$/);
    if (mY) {
      return { kind: "year", year: Number(mY[1]), canonical: mY[1] };
    }
    return { kind: "raw", canonical: s.toLowerCase() };
  }

  function datesMatch(actual, expected) {
    const a = parseDateParts(actual);
    const e = parseDateParts(expected);
    if (!a.canonical || !e.canonical) return false;
    return a.canonical === e.canonical;
  }

  function readInputValues(inpList, expectedCount) {
    const count = Math.max(1, Math.min(expectedCount, inpList.length));
    const vals = [];
    for (let i = 0; i < count; i++) {
      vals.push(String(inpList[i].value || "").trim());
    }
    return vals;
  }

  function allValuesMatch(actualVals, expectedVals) {
    if (!actualVals.length || !expectedVals.length) return false;
    if (expectedVals.length > 1 && actualVals.length === 1) {
      const parts = actualVals[0].split(/\s*(?:~|至|\bto\b)\s*/i).map((p) => p.trim()).filter(Boolean);
      if (parts.length >= expectedVals.length) {
        return expectedVals.every((ev, idx) => datesMatch(parts[idx], ev));
      }
      return false;
    }
    if (actualVals.length < expectedVals.length) return false;
    return expectedVals.every((ev, idx) => datesMatch(actualVals[idx], ev));
  }

  function getVisibleCalendarContainers(includeLeaving = false) {
    const cands = deepQueryAll(
      document,
      ".ant-calendar-picker-container, .ant-picker-dropdown, .el-picker-panel",
      []
    );
    return cands.filter((c) => {
      const clsStr = typeof c.className === "string" ? c.className : "";
      if (!includeLeaving && LEAVE_ANIM_CLASS_RE.test(clsStr)) return false;
      return isVisible(c, true);
    });
  }

  function dispatchClick(el) {
    if (!el) return;
    try { el.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "instant" }); } catch {}
    const r = el.getBoundingClientRect();
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    const common = { bubbles: true, cancelable: true, composed: true, clientX: cx, clientY: cy, button: 0, buttons: 1 };
    try { el.dispatchEvent(new PointerEvent("pointerdown", common)); } catch {}
    try { el.dispatchEvent(new MouseEvent("mousedown", common)); } catch {}
    try { el.dispatchEvent(new PointerEvent("pointerup", { ...common, buttons: 0 })); } catch {}
    try { el.dispatchEvent(new MouseEvent("mouseup", { ...common, buttons: 0 })); } catch {}
    try { el.click(); } catch {}
  }

  const nativeSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;

  function setReactInputValue(inp, valStr, withEnter = false) {
    const prev = String(inp.value || "");
    try { inp.focus({ preventScroll: true }); } catch { try { inp.focus(); } catch {} }
    if (nativeSetter) nativeSetter.call(inp, valStr);
    else inp.value = valStr;
    try {
      if (inp._valueTracker && typeof inp._valueTracker.setValue === "function") inp._valueTracker.setValue(prev);
    } catch {}
    try {
      inp.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, data: valStr, inputType: "insertText" }));
    } catch {
      inp.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
    }
    inp.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
    // React 15/16 fallback: invoke __reactEventHandlers$ / __reactProps$ onChange directly if synthetic listener did not react
    if (withEnter) {
      inp.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, composed: true }));
      inp.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, composed: true }));
    }
  }

  function invokeReactOnChangeFallback(inp) {
    try {
      const keys = Object.keys(inp);
      for (const k of keys) {
        if (k.startsWith("__reactEventHandlers") || k.startsWith("__reactProps")) {
          const handlers = inp[k];
          if (handlers && typeof handlers.onChange === "function") {
            handlers.onChange({
              target: inp,
              currentTarget: inp,
              type: "change",
              persist: () => {},
              preventDefault: () => {},
              stopPropagation: () => {},
            });
            return true;
          }
        }
      }
    } catch {}
    return false;
  }

  function parseMonthNumber(str) {
    const s = norm(str).toLowerCase();
    const numM = s.match(/(\d{1,2})/);
    if (numM) {
      const n = Number(numM[1]);
      if (n >= 1 && n <= 12) return n;
    }
    const cnMap = {
      "十二": 12, "十一": 11, "十": 10, "九": 9, "八": 8, "七": 7,
      "六": 6, "五": 5, "四": 4, "三": 3, "二": 2, "一": 1,
    };
    for (const [k, v] of Object.entries(cnMap)) {
      if (s.includes(k)) return v;
    }
    const enMap = {
      jan: 1, feb: 2, mar: 3, apr: 4, may: 5, jun: 6,
      jul: 7, aug: 8, sep: 9, oct: 10, nov: 11, dec: 12,
    };
    for (const [k, v] of Object.entries(enMap)) {
      if (s.includes(k)) return v;
    }
    return null;
  }

  function parseYearNumber(str) {
    const m = norm(str).match(/(\d{4})/);
    return m ? Number(m[1]) : null;
  }

  let inputs = [];
  const idx = Math.max(0, Number(index) || 0);
  if (selector) {
    const found = deepQueryAll(document, selector, []);
    if (idx < found.length) {
      const target = found[idx];
      if ((target.tagName || "").toLowerCase() === "input") {
        inputs = [target];
        if (values.length > 1) {
          const wrap = target.closest(
            '.ant-picker-range, .ant-calendar-picker, .el-date-editor--daterange, .el-date-editor--monthrange, [class*="range"]'
          );
          if (wrap) {
            const multi = Array.from(wrap.querySelectorAll('input:not([type="hidden"])'));
            if (multi.length >= 2) inputs = multi;
          }
        }
      } else {
        inputs = Array.from(target.querySelectorAll('input:not([type="hidden"])'));
      }
    }
  } else if (label) {
    const needle = norm(label).toLowerCase();
    const containers = deepQueryAll(
      document,
      '.ant-form-item, .el-form-item, .mtd-form-item, .ud__form-item, [class*="form-item"], [class*="formItem"], fieldset, .form-group',
      []
    );
    for (const cont of containers) {
      const lblEl = cont.querySelector('label, .ant-form-item-label, .el-form-item__label, [class*="label"], legend');
      if (!lblEl) continue;
      const t = norm(lblEl.innerText || lblEl.textContent).replace(/^\*\s*|\s*\*$/g, "").toLowerCase();
      if (t === needle || t.includes(needle)) {
        const foundInputs = Array.from(cont.querySelectorAll('input:not([type="hidden"])')).filter(isVisible);
        if (foundInputs.length) {
          inputs = foundInputs;
          break;
        }
      }
    }
  }
  if (!inputs.length) {
    return {
      ok: false,
      set_date: false,
      error: selector
        ? `No date input matched selector '${selector}' (index=${idx}).`
        : `No date input found for label '${label}'.`,
    };
  }

  // Snapshot already-visible calendar containers BEFORE touching anything so we only drive newly opened popups!
  const preExistingContainers = new Set(getVisibleCalendarContainers(false));
  const findNewlyOpenedContainer = () => {
    const cur = getVisibleCalendarContainers(false);
    const fresh = cur.filter((c) => !preExistingContainers.has(c));
    return fresh.length ? fresh[fresh.length - 1] : null;
  };

  async function closeOpenedPopups() {
    const getAnyNew = () => getVisibleCalendarContainers(true).filter((c) => !preExistingContainers.has(c));
    let opened = getAnyNew();
    if (!opened.length) return;

    // 1. Flush any already-leaving CSS animation (AntD v3 rc-animate pauses slide-up-leave in background tabs!)
    for (const c of opened) {
      const clsStr = typeof c.className === "string" ? c.className : "";
      if (LEAVE_ANIM_CLASS_RE.test(clsStr)) {
        flushCalendarAnimations(c);
      }
    }
    await waitTick();
    opened = getAnyNew();
    if (!opened.length) return;

    // 2. Dispatch external mousedown + mouseup + click on document.body (AntD v3 rc-trigger listens on document mousedown!)
    const blankEv = { bubbles: true, cancelable: true, composed: true, clientX: 1, clientY: 1, button: 0, buttons: 1 };
    const outsideTargets = [];
    if (document.body) outsideTargets.push(document.body);
    try {
      const topEl = document.elementFromPoint(1, 1);
      if (topEl && topEl !== document.body && !opened.some((c) => c.contains(topEl)) && !topEl.closest("button, a, input, select, textarea")) {
        outsideTargets.push(topEl);
      }
    } catch {}
    for (const target of outsideTargets) {
      try { target.dispatchEvent(new PointerEvent("pointerdown", blankEv)); } catch {}
      try { target.dispatchEvent(new MouseEvent("mousedown", blankEv)); } catch {}
      try { target.dispatchEvent(new PointerEvent("pointerup", { ...blankEv, buttons: 0 })); } catch {}
      try { target.dispatchEvent(new MouseEvent("mouseup", { ...blankEv, buttons: 0 })); } catch {}
      try { target.dispatchEvent(new MouseEvent("click", { ...blankEv, buttons: 0 })); } catch {}
    }

    // 3. Also send Escape + blur for pickers that dismiss via Escape key
    const escInit = { key: "Escape", code: "Escape", keyCode: 27, which: 27, bubbles: true, composed: true };
    const escTargets = [document.activeElement, inputs[0], document, document.body];
    for (const c of opened) {
      const ci = c.querySelector(".ant-calendar-input, input");
      if (ci) escTargets.unshift(ci);
    }
    for (const t of escTargets) {
      if (!t) continue;
      try { t.dispatchEvent(new KeyboardEvent("keydown", escInit)); } catch {}
      try { t.dispatchEvent(new KeyboardEvent("keyup", escInit)); } catch {}
    }
    try { if (document.activeElement && typeof document.activeElement.blur === "function") document.activeElement.blur(); } catch {}

    await waitTick();
    // 4. Immediately flush rc-animate slide-up-leave so hidden tabs don't leave popup frozen in DOM!
    for (const c of getAnyNew()) {
      flushCalendarAnimations(c);
    }
    await waitRender(45);
    for (const c of getAnyNew()) {
      flushCalendarAnimations(c);
    }
    await waitTick();
  }

  async function navigateAntdV3MonthPanel(getPanelRoot, targetYear, targetMonth) {
    const getMonthPanel = () => {
      const panelRoot = getPanelRoot();
      if (!panelRoot) return null;
      return panelRoot.querySelector(".ant-calendar-month-panel") || panelRoot;
    };
    const getCurYear = () => {
      const mp = getMonthPanel();
      if (!mp) return null;
      const yEl =
        mp.querySelector(".ant-calendar-month-panel-year-select-content") ||
        mp.querySelector(".ant-calendar-month-panel-year-select") ||
        mp.querySelector(".ant-calendar-year-select");
      return yEl ? parseYearNumber(yEl.innerText || yEl.textContent) : null;
    };
    let curYear = getCurYear();
    const tryYearPanelJump = async () => {
      const mp0 = getMonthPanel();
      if (!mp0) return false;
      const yearSelectBtn =
        mp0.querySelector(".ant-calendar-month-panel-year-select") ||
        mp0.querySelector(".ant-calendar-year-select");
      if (!yearSelectBtn || !isVisible(yearSelectBtn)) return false;
      dispatchClick(yearSelectBtn);
      await waitRender(45);
      for (let hop = 0; hop < 12; hop++) {
        const panelRoot = getPanelRoot();
        if (!panelRoot) return false;
        const yp = panelRoot.querySelector(".ant-calendar-year-panel") || panelRoot;
        let yearCells = Array.from(
          yp.querySelectorAll(
            ".ant-calendar-year-panel-cell:not(.ant-calendar-year-panel-last-decade-cell):not(.ant-calendar-year-panel-next-decade-cell) .ant-calendar-year-panel-year"
          )
        );
        if (!yearCells.length) {
          yearCells = Array.from(yp.querySelectorAll(".ant-calendar-year-panel-year"));
        }
        const hit = yearCells.find((el) => parseYearNumber(el.innerText || el.textContent) === targetYear);
        if (hit && isVisible(hit)) {
          dispatchClick(hit);
          await waitRender(55);
          return true;
        }
        const decEl =
          yp.querySelector(".ant-calendar-year-panel-decade-select-content") ||
          yp.querySelector(".ant-calendar-year-panel-decade-select");
        const decText = decEl ? norm(decEl.innerText || decEl.textContent) : "";
        const decNums = decText.match(/\d{4}/g);
        const startDec = decNums && decNums.length ? Number(decNums[0]) : curYear;
        const btn =
          targetYear < startDec
            ? yp.querySelector(".ant-calendar-year-panel-prev-decade-btn")
            : yp.querySelector(".ant-calendar-year-panel-next-decade-btn");
        if (!btn || !isVisible(btn)) break;
        dispatchClick(btn);
        await waitRender(35);
      }
      return false;
    };
    if (curYear !== null && curYear !== targetYear) {
      // Fast jump via year panel if gap > 3 years
      if (Math.abs(targetYear - curYear) > 3) {
        await tryYearPanelJump();
      }
      // Step year-by-year for remaining gap (scoped strictly inside .ant-calendar-month-panel!)
      curYear = getCurYear();
      for (let hop = 0; hop < 30 && curYear !== null && curYear !== targetYear; hop++) {
        const mp = getMonthPanel();
        if (!mp) break;
        const btn =
          targetYear < curYear
            ? mp.querySelector(".ant-calendar-month-panel-prev-year-btn") || mp.querySelector(".ant-calendar-prev-year-btn")
            : mp.querySelector(".ant-calendar-month-panel-next-year-btn") || mp.querySelector(".ant-calendar-next-year-btn");
        if (!btn || !isVisible(btn)) break;
        dispatchClick(btn);
        await waitRender(30);
        const nextY = getCurYear();
        if (nextY === curYear) break;
        curYear = nextY;
      }
      // Fallback: if prev/next buttons weren't available for a small gap (<= 3), use year panel
      curYear = getCurYear();
      if (curYear !== null && curYear !== targetYear) {
        await tryYearPanelJump();
      }
    }
    // Click target month cell (1..12)
    const finalMp = getMonthPanel();
    if (!finalMp) return false;
    const monthCells = Array.from(finalMp.querySelectorAll(".ant-calendar-month-panel-month")).filter(isVisible);
    let targetCell = null;
    for (const c of monthCells) {
      const mNum = parseMonthNumber(c.innerText || c.textContent || c.getAttribute("title") || "");
      if (mNum === targetMonth) {
        targetCell = c;
        break;
      }
    }
    if (!targetCell && monthCells.length === 12 && targetMonth >= 1 && targetMonth <= 12) {
      targetCell = monthCells[targetMonth - 1];
    }
    if (targetCell) {
      const td = targetCell.closest(".ant-calendar-month-panel-cell");
      if (td && td.classList.contains("ant-calendar-month-panel-cell-disabled")) return false;
      dispatchClick(targetCell);
      await waitRender(65);
      return true;
    }
    return false;
  }

  async function navigateAntdV3DatePanelAndClickDay(getPanelRoot, targetYear, targetMonth, targetDay) {
    const readYM = () => {
      const panelRoot = getPanelRoot();
      if (!panelRoot) return { year: null, month: null };
      const yEl = panelRoot.querySelector(".ant-calendar-year-select");
      const mEl = panelRoot.querySelector(".ant-calendar-month-select");
      return {
        year: yEl ? parseYearNumber(yEl.innerText || yEl.textContent) : null,
        month: mEl ? parseMonthNumber(mEl.innerText || mEl.textContent) : null,
      };
    };
    let ym = readYM();
    for (let hop = 0; hop < 30 && ym.year !== null && ym.year !== targetYear; hop++) {
      const panelRoot = getPanelRoot();
      if (!panelRoot) break;
      const btn =
        targetYear < ym.year
          ? panelRoot.querySelector(".ant-calendar-prev-year-btn")
          : panelRoot.querySelector(".ant-calendar-next-year-btn");
      if (!btn || !isVisible(btn)) break;
      dispatchClick(btn);
      await waitRender(28);
      const nextYm = readYM();
      if (nextYm.year === ym.year) break;
      ym = nextYm;
    }
    ym = readYM();
    for (let hop = 0; hop < 14 && ym.month !== null && ym.month !== targetMonth; hop++) {
      const panelRoot = getPanelRoot();
      if (!panelRoot) break;
      const btn =
        targetMonth < ym.month
          ? panelRoot.querySelector(".ant-calendar-prev-month-btn")
          : panelRoot.querySelector(".ant-calendar-next-month-btn");
      if (!btn || !isVisible(btn)) break;
      dispatchClick(btn);
      await waitRender(28);
      const nextYm = readYM();
      if (nextYm.month === ym.month && nextYm.year === ym.year) break;
      ym = nextYm;
    }
    // Click matching day cell inside current month (exclude last/next month and disabled cells)
    const finalRoot = getPanelRoot();
    if (!finalRoot) return false;
    const cells = Array.from(
      finalRoot.querySelectorAll(
        ".ant-calendar-cell:not(.ant-calendar-last-month-cell):not(.ant-calendar-next-month-cell):not(.ant-calendar-disabled-cell) .ant-calendar-date"
      )
    ).filter(isVisible);
    const dayStr = String(targetDay);
    const hit = cells.find((el) => norm(el.innerText || el.textContent) === dayStr);
    if (hit) {
      dispatchClick(hit);
      await waitRender(65);
      return true;
    }
    return false;
  }

  async function driveAntdV3Popup(popup, targetValues, targetInputs) {
    const getLivePopup = () => findNewlyOpenedContainer() || (popup.isConnected ? popup : null);
    const getLeftPanel = () => {
      const p = getLivePopup();
      return p ? (p.querySelector(".ant-calendar-range-left") || p) : null;
    };
    const getRightPanel = () => {
      const p = getLivePopup();
      return p ? (p.querySelector(".ant-calendar-range-right") || p) : null;
    };

    // 1. AntD v3 RangePicker
    const isRange =
      Boolean(popup.querySelector(".ant-calendar-range, .ant-calendar-range-left")) ||
      popup.classList.contains("ant-calendar-range");
    if (isRange && targetValues.length >= 2) {
      const pStart = parseDateParts(targetValues[0]);
      const pEnd = parseDateParts(targetValues[1]);
      if (pStart.kind === "date" && pEnd.kind === "date") {
        await navigateAntdV3DatePanelAndClickDay(getLeftPanel, pStart.year, pStart.month, pStart.day);
        // Wait for React to re-render range start selection & update right panel before clicking end date!
        await waitRender(90);
        const leftPanel2 = getLeftPanel();
        // If end year/month matches left panel's currently shown year/month, click in left panel; otherwise navigate right panel
        const lyEl = leftPanel2 && leftPanel2.querySelector(".ant-calendar-year-select");
        const lmEl = leftPanel2 && leftPanel2.querySelector(".ant-calendar-month-select");
        const lYear = lyEl ? parseYearNumber(lyEl.innerText || lyEl.textContent) : null;
        const lMonth = lmEl ? parseMonthNumber(lmEl.innerText || lmEl.textContent) : null;
        if (lYear === pEnd.year && lMonth === pEnd.month) {
          await navigateAntdV3DatePanelAndClickDay(getLeftPanel, pEnd.year, pEnd.month, pEnd.day);
        } else {
          await navigateAntdV3DatePanelAndClickDay(getRightPanel, pEnd.year, pEnd.month, pEnd.day);
        }
        await waitRender(75);
        const lpAfter = getLivePopup();
        const okBtn = lpAfter && lpAfter.querySelector(".ant-calendar-ok-btn:not(.ant-calendar-ok-btn-disabled)");
        if (okBtn && isVisible(okBtn)) {
          dispatchClick(okBtn);
          await waitRender(60);
        }
        return "antd_v3_range_picker";
      }
      if (pStart.kind === "month" && pEnd.kind === "month") {
        const leftPanel = getLeftPanel();
        if (leftPanel && leftPanel.querySelector(".ant-calendar-month-panel")) {
          await navigateAntdV3MonthPanel(getLeftPanel, pStart.year, pStart.month);
          await waitRender(90);
          await navigateAntdV3MonthPanel(getRightPanel, pEnd.year, pEnd.month);
          await waitRender(75);
          return "antd_v3_month_range_picker";
        }
      }
    }

    // 2. AntD v3 MonthPicker
    const firstParts = parseDateParts(targetValues[0]);
    const isMonthPanel =
      Boolean(popup.querySelector(".ant-calendar-month, .ant-calendar-month-calendar, .ant-calendar-month-panel")) ||
      popup.classList.contains("ant-calendar-month") ||
      popup.classList.contains("ant-calendar-month-calendar");
    if (isMonthPanel && (firstParts.kind === "month" || firstParts.kind === "date")) {
      await navigateAntdV3MonthPanel(getLivePopup, firstParts.year, firstParts.month);
      return "antd_v3_month_picker";
    }

    // 3. AntD v3 DatePicker: try .ant-calendar-input first, then calendar grid fallback
    if (firstParts.kind === "date") {
      const calInput = popup.querySelector(".ant-calendar-input");
      if (calInput && isVisible(calInput)) {
        // Respect existing separator if placeholder/value uses '/' or '.'
        const sample = String(targetInputs[0].value || targetInputs[0].getAttribute("placeholder") || calInput.getAttribute("placeholder") || "");
        const sep = sample.includes("/") ? "/" : sample.includes(".") ? "." : "-";
        const formatted = firstParts.canonical.replace(/-/g, sep);
        setReactInputValue(calInput, formatted, false);
        await waitRender(45);
        // Verify both day AND header year/month match target so same day-of-month in old year isn't mis-clicked
        const getMatchingSelectedDay = () => {
          const lp = getLivePopup();
          if (!lp) return null;
          const sd = lp.querySelector(".ant-calendar-selected-day .ant-calendar-date");
          if (!sd || !isVisible(sd) || norm(sd.innerText || sd.textContent) !== String(firstParts.day)) return null;
          const yEl = lp.querySelector(".ant-calendar-year-select");
          const mEl = lp.querySelector(".ant-calendar-month-select");
          const curY = yEl ? parseYearNumber(yEl.innerText || yEl.textContent) : null;
          const curM = mEl ? parseMonthNumber(mEl.innerText || mEl.textContent) : null;
          if (curY !== null && curY !== firstParts.year) return null;
          if (curM !== null && curM !== firstParts.month) return null;
          return sd;
        };
        let selDayEl = getMatchingSelectedDay();
        if (!allValuesMatch(readInputValues(targetInputs, targetValues.length), targetValues) && !selDayEl) {
          invokeReactOnChangeFallback(calInput);
          await waitRender(45);
          selDayEl = getMatchingSelectedDay();
        }
        if (!allValuesMatch(readInputValues(targetInputs, targetValues.length), targetValues)) {
          if (selDayEl) {
            dispatchClick(selDayEl);
            await waitRender(60);
          } else {
            calInput.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, composed: true }));
            calInput.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, composed: true }));
            await waitRender(60);
          }
        }
        const lpOk = getLivePopup();
        const okBtn = lpOk && lpOk.querySelector(".ant-calendar-ok-btn:not(.ant-calendar-ok-btn-disabled)");
        if (okBtn && isVisible(okBtn)) {
          dispatchClick(okBtn);
          await waitRender(55);
        }
        if (allValuesMatch(readInputValues(targetInputs, targetValues.length), targetValues)) {
          return "antd_v3_date_input";
        }
      }
      // Fallback: navigate AntD v3 date panel grid & click target day cell
      const livePopup = getLivePopup();
      if (livePopup && isVisible(livePopup)) {
        await navigateAntdV3DatePanelAndClickDay(getLivePopup, firstParts.year, firstParts.month, firstParts.day);
        const lpOk2 = getLivePopup();
        const okBtn = lpOk2 && lpOk2.querySelector(".ant-calendar-ok-btn:not(.ant-calendar-ok-btn-disabled)");
        if (okBtn && isVisible(okBtn)) {
          dispatchClick(okBtn);
          await waitRender(55);
        }
        return "antd_v3_date_grid";
      }
    }
    return "antd_v3_unmatched";
  }

  // Fast path: if the input(s) ALREADY hold the exact normalized target date, avoid opening any calendar popup!
  const initialValues = readInputValues(inputs, values.length);
  if (allValuesMatch(initialValues, values)) {
    return {
      ok: true,
      set_date: true,
      method: "already_matched",
      values_after: initialValues,
      value_after: initialValues.join(" ~ "),
      tab_hidden: Boolean(document.hidden),
    };
  }

  let methodUsed = "direct_input";
  try {
    const isAntdV3 = inputs.some(
      (el) =>
        el.classList.contains("ant-calendar-picker-input") ||
        el.classList.contains("ant-calendar-range-picker-input") ||
        Boolean(el.closest(".ant-calendar-picker"))
    );

    let directMatched = false;
    if (!isAntdV3) {
      for (let i = 0; i < Math.min(values.length, inputs.length); i++) {
        const inp = inputs[i];
        const valStr = String(values[i] ?? "").trim();
        const wasReadOnly = Boolean(inp.readOnly);
        try { inp.scrollIntoView({ block: "center", inline: "center", behavior: "instant" }); } catch {}
        if (wasReadOnly) inp.readOnly = false;
        try { inp.focus({ preventScroll: true }); } catch { try { inp.focus(); } catch {} }
        try { inp.click(); } catch {}
        setReactInputValue(inp, valStr, pressEnter !== false);
        try { inp.dispatchEvent(new FocusEvent("blur", { bubbles: false, composed: true })); } catch {}
        try { inp.dispatchEvent(new FocusEvent("focusout", { bubbles: true, composed: true })); } catch {}
        if (wasReadOnly) inp.readOnly = true;
      }
      await waitRender(55);
      directMatched = allValuesMatch(readInputValues(inputs, values.length), values);
    }

    if (!directMatched) {
      const waitForPopup = async () => {
        // First try fast unthrottled macrotasks (catches React 16/17/18 sync/microtask portals in <5ms even in hidden tabs)
        for (let t = 0; t < 4; t++) {
          let p = findNewlyOpenedContainer();
          if (p) {
            flushCalendarAnimations(p);
            await waitTick();
            return findNewlyOpenedContainer() || p;
          }
          await waitTick();
        }
        // Fallback: timed setTimeout polling (50ms up to 450ms in foreground; capped attempts in background)
        const deadline = Date.now() + 450;
        const maxPolls = document.hidden ? 2 : 10;
        for (let i = 0; i < maxPolls && Date.now() < deadline; i++) {
          await new Promise((resolve) => setTimeout(resolve, 50));
          let p = findNewlyOpenedContainer();
          if (p) {
            flushCalendarAnimations(p);
            await waitTick();
            return findNewlyOpenedContainer() || p;
          }
        }
        return null;
      };

      // Try AntD v3 calendar popup flow (either directly for AntD v3 pickers, or fallback if direct write rolled back)
      let popup = findNewlyOpenedContainer();
      if (popup) {
        flushCalendarAnimations(popup);
        await waitTick();
        popup = findNewlyOpenedContainer() || popup;
      }
      if (!popup) {
        const trigger =
          inputs[0].closest(".ant-calendar-picker-input") ||
          inputs[0].closest(".ant-calendar-picker") ||
          inputs[0];
        try { trigger.scrollIntoView({ block: "center", inline: "center", behavior: "instant" }); } catch {}
        dispatchClick(trigger);
        popup = await waitForPopup();
        if (!popup && trigger !== inputs[0]) {
          dispatchClick(inputs[0]);
          popup = await waitForPopup();
        }
      }
      if (popup) {
        methodUsed = await driveAntdV3Popup(popup, values, inputs);
      } else if (isAntdV3) {
        // Rare case: AntD v3 class without portal mounted -> try direct controlled input as fallback
        for (let i = 0; i < Math.min(values.length, inputs.length); i++) {
          const inp = inputs[i];
          const wasRO = Boolean(inp.readOnly);
          if (wasRO) inp.readOnly = false;
          setReactInputValue(inp, String(values[i] ?? "").trim(), pressEnter !== false);
          if (wasRO) inp.readOnly = true;
        }
        await waitRender(55);
      }
    }
  } finally {
    // Always close any calendar popup opened during this call (both on success and on failure)
    await closeOpenedPopups();
  }

  await waitRender(45);
  const finalValues = readInputValues(inputs, values.length);
  const matched = allValuesMatch(finalValues, values);
  const expectedStr = values.length === 1 ? values[0] : values.join(" ~ ");
  const valueAfterStr = finalValues.join(" ~ ");

  if (!matched) {
    return {
      ok: false,
      set_date: false,
      error: "value_unchanged",
      expected: expectedStr,
      expected_values: values,
      value_after: valueAfterStr,
      values_after: finalValues,
      method: methodUsed,
      tab_hidden: Boolean(document.hidden),
    };
  }

  return {
    ok: true,
    set_date: true,
    method: methodUsed,
    values_after: finalValues,
    value_after: valueAfterStr,
    tab_hidden: Boolean(document.hidden),
  };
}

async function runDebuggerClickWithDeliveryProbe(tabId, cx, cy, timeoutMs, probeWorld, tabHidden, actionName) {
  let probeArmed = false;
  try {
    await runInTab(tabId, pageArmClickProbe, [], probeWorld, { action: actionName, maxWaitMs: 2000 });
    probeArmed = true;
  } catch {}
  const dbg = await dispatchTrustedMouseClickViaDebugger(tabId, cx, cy, timeoutMs);
  let probe = { mousedown: false, click: false, trusted: false, navigated: false };
  if (probeArmed) {
    try {
      const pRes = await runInTab(tabId, pageConsumeClickProbe, [], probeWorld, { action: actionName, maxWaitMs: 2000 });
      if (pRes && typeof pRes === "object") {
        probe = {
          mousedown: Boolean(pRes.mousedown),
          click: Boolean(pRes.click),
          trusted: Boolean(pRes.trusted),
          navigated: false,
        };
      }
    } catch (err) {
      // Immediate full-page navigation during click destroys the probe context -> definitely delivered!
      if (isNavDestroyedMessage(err && err.message ? err.message : err)) {
        probe = { mousedown: true, click: true, trusted: true, navigated: true };
      }
    }
  }
  const delivered = probe.navigated || probe.mousedown || probe.click;
  if (!dbg.ok) {
    if (probe.navigated) {
      return { ok: true, delivered: true, navigated: true, reason: null };
    }
    return { ok: false, delivered, navigated: false, reason: dbg.reason || "debugger_failed" };
  }
  if (probeArmed && !delivered) {
    return {
      ok: false,
      delivered: false,
      navigated: false,
      reason: tabHidden ? "dropped_while_occluded" : "event_not_delivered",
    };
  }
  return { ok: true, delivered: true, navigated: probe.navigated, reason: null };
}

async function executeClickWithUserGesture(tabId, locateFn, locateArgs, actionName) {
  const beforeIds = await snapshotTabIds();
  const loc = await runInTab(tabId, locateFn, [...locateArgs, false], "ISOLATED", { action: actionName });
  if (!loc || !loc.ok || loc.error_code) {
    return loc;
  }
  const tabHidden = Boolean(loc.tab_hidden);
  const inViewport = loc.in_viewport !== undefined ? Boolean(loc.in_viewport) : (loc.w > 0 && loc.h > 0 && loc.cx >= 0 && loc.cy >= 0);
  let method = "dom_click_fallback";
  let usedDebugger = false;
  let debuggerFallbackReason = null;
  let popupBlocked = false;
  let blockedOpenUrls = [];

  if (loc.w > 0 && loc.h > 0 && inViewport) {
    const dbgTimeout = tabHidden ? 450 : 1500;
    const probeRes = await runDebuggerClickWithDeliveryProbe(
      tabId,
      loc.cx,
      loc.cy,
      dbgTimeout,
      "ISOLATED",
      tabHidden,
      actionName
    );
    if (probeRes.ok) {
      usedDebugger = true;
      method = "debugger_input_mouse";
    } else {
      debuggerFallbackReason = probeRes.reason || "debugger_failed";
    }
  } else {
    debuggerFallbackReason = !inViewport ? "out_of_viewport" : "invalid_coords";
  }

  const createdTabs = [];
  if (!usedDebugger) {
    // Arm MAIN-world window.open spy BEFORE ISOLATED-world DOM click so React/Vue/inline onclick popups are captured!
    let spyArmed = false;
    try {
      const armed = await runInTab(tabId, pageArmWindowOpenSpy, [], "MAIN", { action: actionName, maxWaitMs: 2000 });
      spyArmed = Boolean(armed && armed.ok);
    } catch {}
    try {
      await runInTab(tabId, pageTriggerStoredClick, ["click"], "ISOLATED", { action: actionName });
    } catch (err) {
      if (!isNavDestroyedMessage(err && err.message ? err.message : err)) throw err;
    }
    if (spyArmed) {
      try {
        const spyRes = await runInTab(tabId, pageConsumeWindowOpenSpy, [], "MAIN", { action: actionName, maxWaitMs: 2000 });
        if (spyRes && typeof spyRes === "object") {
          popupBlocked = Boolean(spyRes.popup_blocked);
          blockedOpenUrls = Array.isArray(spyRes.blocked_open_urls) ? spyRes.blocked_open_urls : [];
        }
      } catch {}
    }
    if (popupBlocked && blockedOpenUrls.length > 0) {
      const safeHttpUrls = blockedOpenUrls.filter((u) => /^https?:\/\//i.test(String(u || "")));
      for (const safeUrl of safeHttpUrls) {
        try {
          const created = await chrome.tabs.create({ url: safeUrl, active: false });
          if (created && created.id) {
            createdTabs.push({
              tab_id: String(created.id),
              url: String(created.url || created.pendingUrl || safeUrl),
              title: String(created.title || ""),
            });
          }
        } catch {}
      }
      if (createdTabs.length > 0) {
        method = "dom_click_fallback_tab_create";
      }
    }
  }

  await sleepMs(180);
  const diffTabs = await diffOpenedTabs(beforeIds);
  const tabMap = new Map();
  for (const t of diffTabs) tabMap.set(t.tab_id, t);
  for (const t of createdTabs) {
    if (!tabMap.has(t.tab_id)) tabMap.set(t.tab_id, t);
  }
  const opened_tabs = Array.from(tabMap.values());

  const out = { ...loc };
  delete out.cx;
  delete out.cy;
  delete out.w;
  delete out.h;
  delete out.in_viewport;
  const result = {
    ...out,
    ok: true,
    bridge: "extension",
    tab_id: String(tabId),
    clicked: true,
    method,
    tab_hidden: tabHidden,
    opened_tabs,
  };
  if (debuggerFallbackReason) {
    result.debugger_fallback_reason = debuggerFallbackReason;
  }
  if (popupBlocked) {
    result.popup_blocked = true;
    if (blockedOpenUrls.length > 0) {
      result.blocked_open_urls = blockedOpenUrls;
    }
  }
  if (popupBlocked && method !== "dom_click_fallback_tab_create") {
    result.hint = "tab_occluded_popup_blocked";
  } else if (tabHidden && method === "dom_click_fallback") {
    result.hint = "tab_occluded_throttled";
  }
  return result;
}

async function executeSelectOption(tabId, p) {
  const rawOpts = p.option_text ?? p.text ?? "";
  const optionList = Array.isArray(rawOpts)
    ? rawOpts.map((s) => String(s || "").trim()).filter(Boolean)
    : [String(rawOpts || "").trim()].filter(Boolean);
  if (!optionList.length) {
    return { ok: false, bridge: "extension", error: "Provide option_text (string or list of strings) for action='select_option'." };
  }
  const multiple = Boolean(p.multiple) || optionList.length > 1;
  const exact = Boolean(p.exact);
  const prep = await runInTab(
    tabId,
    pagePrepareSelectTrigger,
    [p.selector || "", p.label || "", Number(p.index) || 0, optionList, multiple, exact],
    "MAIN",
    { action: "select_option" }
  );
  if (!prep || !prep.ok || prep.error_code) return prep;
  const tabHidden = Boolean(prep.tab_hidden);
  if (prep.native_done) {
    return { ...prep, bridge: "extension", tab_id: String(tabId), method: "native_select", tab_hidden: tabHidden };
  }

  // Open custom dropdown: skip debugger when occluded or off-viewport (opening a portal needs no userGesture)
  const triggerInViewport = prep.in_viewport !== undefined ? Boolean(prep.in_viewport) : (prep.w > 0 && prep.h > 0);
  let openMethod = "dom_trigger_click";
  let debuggerFallbackReason = null;
  if (tabHidden || !triggerInViewport || !(prep.w > 0 && prep.h > 0)) {
    await runInTab(tabId, pageTriggerStoredClick, ["select_trigger"], "MAIN", { action: "select_option" });
    debuggerFallbackReason = tabHidden ? "skipped_while_occluded" : (!triggerInViewport ? "out_of_viewport" : "invalid_coords");
  } else {
    const openProbe = await runDebuggerClickWithDeliveryProbe(
      tabId,
      prep.cx,
      prep.cy,
      1500,
      "MAIN",
      tabHidden,
      "select_option"
    );
    if (openProbe.ok) {
      openMethod = "debugger_input_mouse";
    } else {
      debuggerFallbackReason = openProbe.reason || "debugger_failed";
      await runInTab(tabId, pageTriggerStoredClick, ["select_trigger"], "MAIN", { action: "select_option" });
      openMethod = "dom_trigger_fallback";
    }
  }

  const picked = [];
  let lastOptionClickMethod = null;
  let domOpenRetried = false;
  for (let i = 0; i < optionList.length; i++) {
    const targetOpt = optionList[i];
    let hit = null;
    let filteredTried = false;
    const pollStart = Date.now();
    const deadline = pollStart + 2200;
    while (Date.now() < deadline) {
      await sleepMs(110);
      const probe = await runInTab(tabId, pageFindPortalOption, [targetOpt, exact], "MAIN", { action: "select_option" });
      if (probe && probe.error_code) return probe;
      if (probe && probe.found) {
        hit = probe;
        break;
      }
      // If first-option portal is still completely empty ~350ms after debugger click (e.g. sticky header occluded cx,cy),
      // retry opening once via direct DOM trigger click!
      const visOpts = (probe && Array.isArray(probe.visible_options)) ? probe.visible_options : [];
      if (
        i === 0 &&
        openMethod === "debugger_input_mouse" &&
        !domOpenRetried &&
        Date.now() - pollStart >= 350 &&
        visOpts.length === 0
      ) {
        domOpenRetried = true;
        await runInTab(tabId, pageTriggerStoredClick, ["select_trigger"], "MAIN", { action: "select_option" }).catch(() => {});
        openMethod = "dom_trigger_retry";
        await sleepMs(120);
      }
      if (!filteredTried && prep.has_search_input && Date.now() > deadline - 1700) {
        filteredTried = true;
        await runInTab(tabId, pageFilterSelectInput, [targetOpt], "MAIN", { action: "select_option" }).catch(() => {});
        await sleepMs(220);
      }
      hit = probe;
    }
    if (!hit || !hit.found) {
      const failOut = {
        ok: false,
        bridge: "extension",
        tab_id: String(tabId),
        tab_hidden: tabHidden,
        open_method: openMethod,
        option_click_method: lastOptionClickMethod,
        error: `Dropdown option '${targetOpt}' not found in visible portal options.`,
        visible_options: (hit && hit.visible_options) || [],
        selected_so_far: picked,
      };
      if (debuggerFallbackReason) failOut.debugger_fallback_reason = debuggerFallbackReason;
      if (tabHidden) failOut.hint = "tab_occluded_throttled";
      return failOut;
    }
    const optHidden = Boolean(hit.tab_hidden || tabHidden);
    const optInViewport = hit.in_viewport !== undefined ? Boolean(hit.in_viewport) : (hit.w > 0 && hit.h > 0);
    if (optHidden || !optInViewport || !(hit.w > 0 && hit.h > 0)) {
      await runInTab(tabId, pageTriggerStoredClick, ["select_option"], "MAIN", { action: "select_option" });
      lastOptionClickMethod = "dom_option_click";
    } else {
      const optProbe = await runDebuggerClickWithDeliveryProbe(
        tabId,
        hit.cx,
        hit.cy,
        1500,
        "MAIN",
        optHidden,
        "select_option"
      );
      if (optProbe.ok) {
        lastOptionClickMethod = "debugger_input_mouse";
      } else {
        if (!debuggerFallbackReason && optProbe.reason) debuggerFallbackReason = optProbe.reason;
        await runInTab(tabId, pageTriggerStoredClick, ["select_option"], "MAIN", { action: "select_option" });
        lastOptionClickMethod = "dom_option_fallback";
      }
    }
    picked.push(hit.text || targetOpt);
    await sleepMs(110);
  }

  if (multiple) {
    if (tabHidden) {
      await runInTab(tabId, pageDismissSelectDom, [], "MAIN", { action: "select_option" }).catch(() => {});
    } else {
      const escRes = await dispatchTrustedEscapeViaDebugger(tabId, 800);
      if (!escRes || !escRes.ok) {
        await runInTab(tabId, pageDismissSelectDom, [], "MAIN", { action: "select_option" }).catch(() => {});
      }
    }
    await sleepMs(80);
  }
  const readBack = await runInTab(tabId, pageReadSelectValue, [], "MAIN", { action: "select_option" }).catch(() => ({
    value_after: "",
  }));
  const okOut = {
    ok: true,
    bridge: "extension",
    tab_id: String(tabId),
    method: "custom_portal_select",
    tab_hidden: tabHidden,
    open_method: openMethod,
    option_click_method: lastOptionClickMethod,
    selected: picked,
    value_after: (readBack && readBack.value_after) || "",
  };
  if (debuggerFallbackReason) okOut.debugger_fallback_reason = debuggerFallbackReason;
  return okOut;
}

function isNavDestroyedMessage(msg) {
  const s = String(msg || "").toLowerCase();
  return (
    s.includes("frame with id") ||
    s.includes("execution context was destroyed") ||
    s.includes("tab was closed") ||
    s.includes("no tab with id") ||
    s.includes("cannot access contents") ||
    s.includes("promise was collected") ||
    s.includes("target closed")
  );
}

function isCspEvalError(msg) {
  const s = String(msg || "").toLowerCase();
  return (
    s.includes("unsafe-eval") ||
    s.includes("content security policy") ||
    s.includes("violates the following content security policy") ||
    s.includes("refused to evaluate a string as javascript")
  );
}

async function evalJsViaDebuggerWithNavGuard(tabId, expression, awaitPromise, timeoutMs, prevUrl) {
  if (!chrome.debugger || typeof chrome.debugger.attach !== "function") {
    return {
      ok: false,
      bridge: "extension",
      error_code: "EXTENSION_PERMISSION_MISSING",
      tab_id: String(tabId),
      error: "Page CSP blocked 'unsafe-eval' and extension 'debugger' permission is not active. Reload the extension in chrome://extensions.",
    };
  }
  const tMs = Math.max(1000, Math.min(28000, Number(timeoutMs) || 12000));
  const maxWaitMs = tMs + 1500;
  const target = { tabId };

  let navResolve = null;
  const navPromise = new Promise((resolve) => {
    navResolve = resolve;
  });
  let navTriggered = false;
  let navUrl = prevUrl;
  let tabClosed = false;

  const onUpdated = (tid, changeInfo, tab) => {
    if (tid !== tabId || navTriggered) return;
    if (changeInfo.url) navUrl = String(changeInfo.url);
    else if (tab && tab.url) navUrl = String(tab.url);
    if (changeInfo.status === "loading" || (changeInfo.url && changeInfo.url !== prevUrl)) {
      navTriggered = true;
      navResolve({ _navigated: true, current_url: navUrl, tab_closed: false });
    }
  };
  const onRemoved = (tid) => {
    if (tid !== tabId || navTriggered) return;
    navTriggered = true;
    tabClosed = true;
    navResolve({ _navigated: true, current_url: navUrl, tab_closed: true });
  };

  const makeNavPayload = async (closedFlag, curUrlHint) => {
    let curUrl = curUrlHint || prevUrl;
    if (!closedFlag) {
      try {
        const cur = await chrome.tabs.get(tabId);
        if (cur && (cur.url || cur.pendingUrl)) curUrl = String(cur.url || cur.pendingUrl);
      } catch {}
    }
    return {
      ok: false,
      bridge: "extension",
      method: "debugger_runtime_evaluate_csp_fallback",
      error_code: "PAGE_NAVIGATED",
      tab_id: String(tabId),
      previous_url: prevUrl,
      current_url: curUrl,
      tab_closed: Boolean(closedFlag),
      error: closedFlag
        ? `Tab ${tabId} was closed during eval_js.`
        : `Page navigated or reloaded during eval_js (context destroyed; current_url=${curUrl}).`,
    };
  };

  chrome.tabs.onUpdated.addListener(onUpdated);
  chrome.tabs.onRemoved.addListener(onRemoved);

  try {
    const TICK = Symbol("dbg_eval_tick");
    const dbgOut = await TabDebuggerManager.withTabDebugger(
      tabId,
      async ({ target }) => {
        const trimmedExpr = String(expression || "").trim().replace(/;+\s*$/, "");
        const evalExpr =
          trimmedExpr.startsWith("{") && trimmedExpr.endsWith("}")
            ? `(\n${trimmedExpr}\n)`
            : String(expression || "");
        const evalPromise = chrome.debugger
          .sendCommand(target, "Runtime.evaluate", {
            expression: evalExpr,
            returnByValue: true,
            awaitPromise: awaitPromise !== false,
            userGesture: true,
          })
          .then((res) => ({ _done: true, res }))
          .catch((err) => ({ _done: true, err }));

        const start = Date.now();
        let nextCheck = 2500;
        while (true) {
          const elapsed = Date.now() - start;
          const rem = maxWaitMs - elapsed;
          if (rem <= 0) {
            if (await isTabBlockedByDialog(tabId, 750)) return makeDialogBlockedError(tabId, "eval_js");
            const ph = await probeTabHidden(tabId, 500);
            const out = {
              ok: false,
              bridge: "extension",
              method: "debugger_runtime_evaluate_csp_fallback",
              tab_id: String(tabId),
              tab_hidden: Boolean(ph.hidden),
              error: `Script execution timed out after ${maxWaitMs}ms during 'eval_js'.`,
            };
            if (ph.hidden) out.hint = "tab_occluded_throttled";
            return out;
          }

          const slice = Math.min(rem, nextCheck);
          const outcome = await raceWithTimeout(Promise.race([evalPromise, navPromise]), slice, TICK);
          if (outcome === TICK) {
            if (await isTabBlockedByDialog(tabId, 900)) return makeDialogBlockedError(tabId, "eval_js");
            nextCheck = 2200;
            continue;
          }
          if (outcome && outcome._navigated) {
            if (!outcome.tab_closed) {
              const settled = await raceWithTimeout(evalPromise, 140, TICK);
              if (settled !== TICK && !settled.err && settled.res && !settled.res.exceptionDetails) {
                const obj = settled.res.result || {};
                const val = "value" in obj ? obj.value : (obj.type === "undefined" ? null : obj.unserializableValue ?? null);
                return {
                  ok: true,
                  bridge: "extension",
                  tab_id: String(tabId),
                  method: "debugger_runtime_evaluate_csp_fallback",
                  value: val,
                  tab_hidden: false,
                };
              }
            }
            return await makeNavPayload(outcome.tab_closed, outcome.current_url);
          }
          if (outcome && outcome.err) {
            const msg = String(outcome.err && outcome.err.message ? outcome.err.message : outcome.err);
            if (navTriggered || tabClosed || isNavDestroyedMessage(msg)) {
              return await makeNavPayload(tabClosed, navUrl);
            }
            return {
              ok: false,
              bridge: "extension",
              tab_id: String(tabId),
              method: "debugger_runtime_evaluate_csp_fallback",
              error: msg,
            };
          }
          const res = outcome && outcome.res ? outcome.res : {};
          if (res.exceptionDetails) {
            const det = res.exceptionDetails;
            const desc = (det.exception && det.exception.description) || det.text || "JS evaluation exception";
            if (navTriggered || tabClosed || isNavDestroyedMessage(desc)) {
              return await makeNavPayload(tabClosed, navUrl);
            }
            return {
              ok: false,
              bridge: "extension",
              tab_id: String(tabId),
              method: "debugger_runtime_evaluate_csp_fallback",
              error: String(desc),
            };
          }
          const obj = res.result || {};
          const val =
            "value" in obj
              ? obj.value
              : obj.type === "undefined"
              ? null
              : obj.unserializableValue !== undefined
              ? obj.unserializableValue
              : null;
          const ph = await probeTabHidden(tabId, 350);
          return {
            ok: true,
            bridge: "extension",
            tab_id: String(tabId),
            method: "debugger_runtime_evaluate_csp_fallback",
            value: val,
            tab_hidden: Boolean(ph.hidden),
          };
        }
      },
      { timeoutMs: Math.min(2500, tMs), detachTimeoutMs: 500 }
    );
    if (dbgOut && !dbgOut.ok && dbgOut.reason === "attach_timeout") {
      if (await isTabBlockedByDialog(tabId, 750)) return makeDialogBlockedError(tabId, "eval_js");
      return {
        ok: false,
        bridge: "extension",
        method: "debugger_runtime_evaluate_csp_fallback",
        tab_id: String(tabId),
        error: "chrome.debugger.attach timed out during CSP eval_js fallback.",
      };
    }
    if (dbgOut && !dbgOut.ok && !dbgOut.error && dbgOut.reason) {
      return {
        ok: false,
        bridge: "extension",
        method: "debugger_runtime_evaluate_csp_fallback",
        tab_id: String(tabId),
        error: String(dbgOut.reason),
      };
    }
    return dbgOut;
  } finally {
    chrome.tabs.onUpdated.removeListener(onUpdated);
    chrome.tabs.onRemoved.removeListener(onRemoved);
  }
}

async function runEvalJsWithNavGuard(tabId, expression, awaitPromise, timeoutMs) {
  const beforeTab = await ensureTabAwakeAndScriptable(tabId);
  const prevUrl = String((beforeTab && beforeTab.url) || "");
  const tMs = Math.max(1000, Math.min(28000, Number(timeoutMs) || 12000));
  const maxWaitMs = tMs + 1500;

  let navResolve = null;
  const navPromise = new Promise((resolve) => {
    navResolve = resolve;
  });
  let navTriggered = false;
  let navUrl = prevUrl;
  let tabClosed = false;

  const onUpdated = (tid, changeInfo, tab) => {
    if (tid !== tabId || navTriggered) return;
    if (changeInfo.url) navUrl = String(changeInfo.url);
    else if (tab && tab.url) navUrl = String(tab.url);
    if (changeInfo.status === "loading" || (changeInfo.url && changeInfo.url !== prevUrl)) {
      navTriggered = true;
      navResolve({ _navigated: true, current_url: navUrl, tab_closed: false });
    }
  };
  const onRemoved = (tid) => {
    if (tid !== tabId || navTriggered) return;
    navTriggered = true;
    tabClosed = true;
    navResolve({ _navigated: true, current_url: navUrl, tab_closed: true });
  };

  chrome.tabs.onUpdated.addListener(onUpdated);
  chrome.tabs.onRemoved.addListener(onRemoved);

  const execPromise = chrome.scripting
    .executeScript({
      target: { tabId },
      world: "MAIN",
      func: pageEvalJs,
      args: [String(expression), awaitPromise !== false, tMs],
    })
    .then((results) => ({ _done: true, results }))
    .catch((err) => ({ _done: true, err }));

  const makeNavPayload = async (closedFlag, curUrlHint) => {
    let curUrl = curUrlHint || prevUrl;
    if (!closedFlag) {
      try {
        const cur = await chrome.tabs.get(tabId);
        if (cur && (cur.url || cur.pendingUrl)) curUrl = String(cur.url || cur.pendingUrl);
      } catch {}
    }
    return {
      ok: false,
      bridge: "extension",
      error_code: "PAGE_NAVIGATED",
      tab_id: String(tabId),
      previous_url: prevUrl,
      current_url: curUrl,
      tab_closed: Boolean(closedFlag),
      error: closedFlag
        ? `Tab ${tabId} was closed during eval_js.`
        : `Page navigated or reloaded during eval_js (context destroyed; current_url=${curUrl}).`,
    };
  };

  let cspFallbackNeeded = false;
  try {
    const start = Date.now();
    const TICK = Symbol("tick");
    let nextCheck = 2500;

    while (true) {
      const elapsed = Date.now() - start;
      const rem = maxWaitMs - elapsed;
      if (rem <= 0) {
        if (await isTabBlockedByDialog(tabId, 750)) {
          return makeDialogBlockedError(tabId, "eval_js");
        }
        const ph = await probeTabHidden(tabId, 500);
        const out = {
          ok: false,
          bridge: "extension",
          tab_id: String(tabId),
          tab_hidden: Boolean(ph.hidden),
          error: `Script execution timed out after ${maxWaitMs}ms during 'eval_js'.`,
        };
        if (ph.hidden) out.hint = "tab_occluded_throttled";
        return out;
      }

      const slice = Math.min(rem, nextCheck);
      const outcome = await raceWithTimeout(Promise.race([execPromise, navPromise]), slice, TICK);
      if (outcome === TICK) {
        if (await isTabBlockedByDialog(tabId, 900)) {
          return makeDialogBlockedError(tabId, "eval_js");
        }
        nextCheck = 2200;
        continue;
      }
      if (outcome && outcome._navigated) {
        // Give synchronous returns 140ms to finish cleanly before declaring PAGE_NAVIGATED
        if (!outcome.tab_closed) {
          const settled = await raceWithTimeout(execPromise, 140, TICK);
          if (settled !== TICK && !settled.err && settled.results && settled.results.length) {
            return settled.results[0].result;
          }
        }
        return await makeNavPayload(outcome.tab_closed, outcome.current_url);
      }
      if (outcome && outcome.err) {
        const errStr = String(outcome.err && outcome.err.message ? outcome.err.message : outcome.err);
        if (navTriggered || tabClosed || isNavDestroyedMessage(errStr)) {
          return await makeNavPayload(tabClosed, navUrl);
        }
        if (isCspEvalError(errStr)) {
          cspFallbackNeeded = true;
          break;
        }
        throw outcome.err;
      }
      if (!outcome || !outcome.results || !outcome.results.length) {
        if (navTriggered) return await makeNavPayload(tabClosed, navUrl);
        throw new Error("Script execution returned no result.");
      }
      const res = outcome.results[0].result;
      if (res && !res.ok && isCspEvalError(res.error)) {
        cspFallbackNeeded = true;
        break;
      }
      return res;
    }
  } finally {
    chrome.tabs.onUpdated.removeListener(onUpdated);
    chrome.tabs.onRemoved.removeListener(onRemoved);
  }

  if (cspFallbackNeeded) {
    return await evalJsViaDebuggerWithNavGuard(tabId, expression, awaitPromise, tMs, prevUrl);
  }
}

// Silent background file upload via unified TabDebuggerManager -> DOM.setFileInputFiles
async function setFilesViaDebugger(tabId, selector, files, index = 0) {
  if (!chrome.debugger || typeof chrome.debugger.attach !== "function") {
    return {
      ok: false,
      bridge: "extension",
      error_code: "EXTENSION_PERMISSION_MISSING",
      error:
        "Extension 'debugger' permission is not active. Click Reload on 'Windows GUI MCP Browser Bridge' in chrome://extensions, or fall back to gui_batch action='handle_file_dialog'.",
    };
  }
  await ensureTabAwakeAndScriptable(tabId);
  const sel = String(selector || 'input[type="file"]');
  const idx = Math.max(0, Number(index) || 0);
  const fileList = Array.isArray(files) ? files.map(String) : [String(files)];
  const dbgOut = await TabDebuggerManager.withTabDebugger(
    tabId,
    async ({ target }) => {
      try {
        await chrome.debugger.sendCommand(target, "DOM.enable");
        await chrome.debugger.sendCommand(target, "DOM.getDocument", { depth: 0 });
        const locateExpr = `(() => {
          function deepAll(root, s, acc) {
            try { for (const el of root.querySelectorAll(s)) acc.push(el); } catch {}
            for (const el of root.querySelectorAll("*")) {
              if (el.shadowRoot) deepAll(el.shadowRoot, s, acc);
            }
            return acc;
          }
          const list = deepAll(document, ${JSON.stringify(sel)}, []);
          return list[${idx}] || null;
        })()`;
        const evalRes = await chrome.debugger.sendCommand(target, "Runtime.evaluate", {
          expression: locateExpr,
          returnByValue: false,
        });
        const objId = evalRes && evalRes.result && evalRes.result.objectId;
        if (!objId) {
          return {
            ok: false,
            bridge: "extension",
            tab_id: String(tabId),
            selector: sel,
            error: `No file input matched selector '${sel}' at index ${idx}.`,
          };
        }
        const desc = await chrome.debugger.sendCommand(target, "DOM.describeNode", { objectId: objId });
        const backendNodeId = desc && desc.node && desc.node.backendNodeId;
        if (!backendNodeId) {
          return { ok: false, bridge: "extension", tab_id: String(tabId), error: "Could not resolve backendNodeId for file input." };
        }
        await chrome.debugger.sendCommand(target, "DOM.setFileInputFiles", {
          backendNodeId,
          files: fileList,
        });
        // Read back attached files from DOM to verify upload binding
        let verified = [];
        try {
          const checkRes = await chrome.debugger.sendCommand(target, "Runtime.callFunctionOn", {
            objectId: objId,
            functionDeclaration: "function() { return Array.from(this.files || []).map(f => ({ name: f.name, size: f.size, type: f.type })); }",
            returnByValue: true,
          });
          if (checkRes && checkRes.result && Array.isArray(checkRes.result.value)) {
            verified = checkRes.result.value;
          }
        } catch {}
        return {
          ok: true,
          bridge: "extension",
          method: "debugger_set_file_input_files",
          tab_id: String(tabId),
          selector: sel,
          index: idx,
          file_count: verified.length || fileList.length,
          files: verified,
        };
      } catch (err) {
        return {
          ok: false,
          bridge: "extension",
          tab_id: String(tabId),
          error: String(err && err.message ? err.message : err),
        };
      }
    },
    { timeoutMs: 2500, detachTimeoutMs: 500 }
  );
  if (dbgOut && !dbgOut.ok && !dbgOut.error && dbgOut.reason) {
    return {
      ok: false,
      bridge: "extension",
      tab_id: String(tabId),
      error: String(dbgOut.reason),
    };
  }
  return dbgOut;
}

async function executeCommand(cmd) {
  const action = String(cmd.action || "");
  const p = cmd.params || {};
  try {
    if (action === "release_wake") {
      const rawTid = p.tab_id !== undefined && p.tab_id !== null && String(p.tab_id).trim() !== "" ? Number(p.tab_id) : null;
      return await releaseWakeTab(Number.isFinite(rawTid) ? rawTid : null);
    }
    if (action === "discover" || action === "list_tabs") {
      const tabs = await listTabSummaries(p.tab_url, p.tab_title);
      return { ok: true, bridge: "extension", tab_count: tabs.length, tabs };
    }
    if (action === "new_tab") {
      const tab = await chrome.tabs.create({ url: p.url || "about:blank", active: false });
      return { ok: true, bridge: "extension", tab_id: String(tab.id), url: tab.url || p.url || "about:blank" };
    }
    if (action === "activate_tab") {
      const tid = Number(p.tab_id);
      const focusWin = Boolean(p.focus_window);
      const tab = await chrome.tabs.update(tid, { active: true });
      let win = null;
      let winAfter = null;
      if (tab && tab.windowId) {
        try {
          win = await chrome.windows.get(tab.windowId);
        } catch {}
        if (focusWin) {
          const upd = { focused: true };
          if (win && win.state === "minimized") {
            upd.state = "normal";
          }
          try {
            await chrome.windows.update(tab.windowId, upd);
            winAfter = await chrome.windows.get(tab.windowId);
          } catch {}
        }
      }
      const refWin = winAfter || win;
      const winBounds =
        refWin && typeof refWin.left === "number"
          ? {
              left: refWin.left,
              top: refWin.top,
              width: refWin.width,
              height: refWin.height,
            }
          : null;
      return {
        ok: true,
        bridge: "extension",
        tab_id: String(tid),
        activated: true,
        tab_title: String((tab && tab.title) || ""),
        tab_url: String((tab && tab.url) || ""),
        chrome_window_id: tab && tab.windowId !== undefined ? tab.windowId : null,
        window_state: (refWin && refWin.state) || null,
        window_bounds: winBounds,
        window_focused: focusWin ? Boolean(winAfter && winAfter.focused) : false,
      };
    }
    if (action === "close_tab") {
      const tid = Number(p.tab_id);
      await chrome.tabs.remove(tid);
      return { ok: true, bridge: "extension", tab_id: String(tid), closed: true };
    }
    if (action === "navigate") {
      const tid = await resolveTabId(p);
      const targetUrl = String(p.url || "");
      const force = Boolean(p.force);
      const rawWaitUntil = p.wait_until ? String(p.wait_until).toLowerCase() : null;
      const waitUntil =
        rawWaitUntil === "none" || rawWaitUntil === "domcontentloaded" || rawWaitUntil === "load"
          ? rawWaitUntil
          : p.wait_load === false
          ? "none"
          : "load";
      const beforeTab = await chrome.tabs.get(tid);
      const prevUrl = String((beforeTab && beforeTab.url) || "");

      if (force) {
        // Proactively disarm window.onbeforeunload & BeforeUnloadEvent listeners before navigation
        const DISARM_STALL = Symbol("disarm_stall");
        try {
          const disarmOut = await raceWithTimeout(
            chrome.scripting.executeScript({
              target: { tabId: tid },
              world: "MAIN",
              func: pageDisarmBeforeUnload,
            }),
            1200,
            DISARM_STALL
          );
          if (disarmOut === DISARM_STALL) {
            // A dialog may ALREADY be open from a previous attempt -> dismiss it first
            await dismissDialogViaDebugger(tid, true);
          }
        } catch {}
      }

      const UPD_STALL = Symbol("upd_stall");
      const updRes = await raceWithTimeout(chrome.tabs.update(tid, { url: targetUrl }), 2500, UPD_STALL);
      if (updRes === UPD_STALL) {
        if (force) {
          const dRes = await dismissDialogViaDebugger(tid, true);
          if (!dRes.ok) return makeDialogBlockedError(tid, "navigate");
        } else {
          return makeDialogBlockedError(tid, "navigate");
        }
      }

      let readyState = null;
      if (waitUntil !== "none") {
        const timeoutMs = Math.min(15000, Math.max(1500, Number(p.timeout_ms) || 10000));
        const started = Date.now();
        const deadline = started + timeoutMs;
        let dialogChecked = false;
        while (Date.now() < deadline) {
          await sleepMs(waitUntil === "domcontentloaded" ? 100 : 150);
          const cur = await chrome.tabs.get(tid);
          const curUrl = String(cur.url || "");
          const elapsed = Date.now() - started;
          // If navigating to a different URL and status stays 'complete' on old URL for >1.8s, check for beforeunload dialog!
          if (!dialogChecked && elapsed >= 1800 && curUrl === prevUrl && targetUrl !== prevUrl) {
            dialogChecked = true;
            if (await isTabBlockedByDialog(tid, 900)) {
              if (force) {
                const dRes = await dismissDialogViaDebugger(tid, true);
                if (!dRes.ok) return makeDialogBlockedError(tid, "navigate");
                continue;
              }
              return makeDialogBlockedError(tid, "navigate");
            }
          }
          const urlChangedOrSame = curUrl !== prevUrl || targetUrl === prevUrl || elapsed >= 600;
          if (waitUntil === "domcontentloaded" && urlChangedOrSame) {
            if (cur.status === "complete") {
              readyState = "complete";
              break;
            }
            // Probe document.readyState for interactive/complete so we don't wait on slow images/trackers!
            try {
              const rs = await raceWithTimeout(
                chrome.scripting.executeScript({
                  target: { tabId: tid },
                  world: "ISOLATED",
                  func: () => document.readyState,
                }),
                450,
                null
              );
              const val = Array.isArray(rs) && rs[0] ? rs[0].result : null;
              if (val === "interactive" || val === "complete") {
                readyState = val;
                break;
              }
            } catch {}
          } else if (cur.status === "complete" && urlChangedOrSame) {
            if (curUrl === prevUrl && targetUrl !== prevUrl && (await isTabBlockedByDialog(tid, 700))) {
              if (force) {
                await dismissDialogViaDebugger(tid, true);
                continue;
              }
              return makeDialogBlockedError(tid, "navigate");
            }
            readyState = "complete";
            break;
          }
        }
      }
      const finalTab = await chrome.tabs.get(tid);
      const ph = await probeTabHidden(tid, 500);
      const navOut = {
        ok: true,
        bridge: "extension",
        tab_id: String(tid),
        url: finalTab.url,
        title: finalTab.title,
        wait_until: waitUntil,
        ready_state: readyState,
        tab_hidden: Boolean(ph.hidden),
        forced: force,
      };
      if (ph.hidden && ph.text_len >= 0 && ph.text_len < 40) {
        if (p.wake === true) {
          const wRes = await wakeTabViaDebugger(tid, p.wake_ttl_ms || p.timeout_ms || 15000);
          if (wRes && wRes.ok) {
            await sleepMs(600);
            const ph2 = await probeTabHidden(tid, 500);
            navOut.auto_woken = true;
            navOut.tab_hidden = Boolean(ph2.hidden);
            if (ph2.hidden && ph2.text_len >= 0 && ph2.text_len < 40) {
              navOut.hint = "tab_occluded_throttled";
            }
          } else {
            navOut.hint = "tab_occluded_throttled";
          }
        } else {
          navOut.hint = "tab_occluded_throttled";
        }
      }
      if (TabDebuggerManager.isWakeActive(tid)) {
        TabDebuggerManager.touchWake(tid);
      }
      return navOut;
    }

    const tid = await resolveTabId(p);

    if (action === "wake_tab") {
      return await wakeTabViaDebugger(tid, p.timeout_ms || 15000);
    }
    if (TabDebuggerManager.isWakeActive(tid)) {
      TabDebuggerManager.touchWake(tid);
    }

    if (action === "dismiss_dialog") {
      return await dismissDialogViaDebugger(tid, p.accept !== false, p.prompt_text ?? null);
    }
    if (action === "probe_blocked") {
      const blocked = await isTabBlockedByDialog(tid, Math.max(300, Math.min(2000, Number(p.timeout_ms) || 800)));
      return { ok: true, bridge: "extension", tab_id: String(tid), blocked };
    }
    if (action === "probe_hidden") {
      const ph = await probeTabHidden(tid, Math.max(150, Math.min(1500, Number(p.timeout_ms) || 350)));
      return { ok: true, bridge: "extension", tab_id: String(tid), tab_hidden: Boolean(ph.hidden) };
    }
    if (action === "set_files") {
      return await setFilesViaDebugger(tid, p.selector || 'input[type="file"]', p.file_paths || [], Number(p.index) || 0);
    }
    if (action === "query_selector") {
      return await runInTab(tid, pageQuerySelector, [String(p.selector), Number(p.limit) || 20], "ISOLATED", { action });
    }
    if (action === "click") {
      return await executeClickWithUserGesture(tid, pageClickSelector, [String(p.selector), Number(p.index) || 0], action);
    }
    if (action === "click_text") {
      return await executeClickWithUserGesture(
        tid,
        pageClickText,
        [String(p.text || ""), Boolean(p.exact), Number(p.index) || 0, p.selector || ""],
        action
      );
    }
    if (action === "select_option") {
      return await executeSelectOption(tid, p);
    }
    if (action === "set_date") {
      const rawVal = p.text ?? p.date ?? "";
      const values = Array.isArray(rawVal)
        ? rawVal.map((v) => String(v || "").trim()).filter(Boolean)
        : String(rawVal || "")
            .split(/\s*(?:~|至|to)\s*/i)
            .map((v) => v.trim())
            .filter(Boolean);
      if (!values.length) {
        return { ok: false, bridge: "extension", error: "Provide non-empty text (date string or [start, end] range) for action='set_date'." };
      }
      return await runInTab(
        tid,
        pageSetDate,
        [p.selector || "", p.label || "", values, Number(p.index) || 0, p.press_enter !== false],
        "MAIN",
        { action }
      );
    }
    if (action === "fill") {
      const blurMode = p.blur === undefined ? null : p.blur;
      return await runInTab(
        tid,
        pageFillSelector,
        [
          String(p.selector),
          String(p.text ?? ""),
          p.clear !== false,
          Boolean(p.press_enter),
          Number(p.index) || 0,
          blurMode,
        ],
        "MAIN",
        { action }
      );
    }
    if (action === "snapshot_form") {
      return await runInTab(tid, pageSnapshotForm, [p.selector || "", Number(p.limit) || 80], "ISOLATED", { action });
    }
    if (action === "wait_for_probe") {
      return await runInTab(
        tid,
        pageWaitForProbe,
        [p.selector || "", p.text || "", p.text_gone || "", p.url_contains || ""],
        "ISOLATED",
        { action: "wait_for", maxWaitMs: 3500, checkDialogAfterMs: 1800 }
      );
    }
    if (action === "get_text") {
      return await runInTab(
        tid,
        pageGetText,
        [p.selector || "", p.include_links !== false, Number(p.max_chars) || 30000],
        "ISOLATED",
        { action }
      );
    }
    if (action === "network_entries") {
      return await runInTab(tid, pageNetworkEntries, [Number(p.limit) || 30], "ISOLATED", { action });
    }
    if (action === "eval_js") {
      return await runEvalJsWithNavGuard(tid, String(p.expression), p.await_promise !== false, Number(p.timeout_ms) || 12000);
    }
    if (action === "console_logs") {
      return { ok: true, bridge: "extension", logs: [], note: "Use CDP (--remote-debugging-port) for live DevTools console streaming." };
    }
    return { ok: false, error: `Unsupported extension action: ${action}` };
  } catch (err) {
    return { ok: false, bridge: "extension", error: String(err && err.message ? err.message : err) };
  }
}

async function pollLoop() {
  if (polling) return;
  const myGen = pollGeneration;
  polling = true;
  try {
    while (myGen === pollGeneration) {
      const cfg = await getConfig();
      if (myGen !== pollGeneration) break;
      if (!cfg.enabled) {
        lastConnected = false;
        lastError = "";
        updateBadge(false, false);
        break;
      }
      if (!cfg.token) {
        lastConnected = false;
        lastError = "Missing Bearer token (copy from http_token.txt).";
        updateBadge(false, true);
        break;
      }
      if (!isAllowedLoopback(cfg.baseUrl)) {
        lastConnected = false;
        lastError = "Only loopback http://127.0.0.1:<port> is permitted.";
        updateBadge(false, true);
        break;
      }
      const isHandshake = !lastConnected;
      const waitMs = isHandshake ? 0 : 20000;
      if (isHandshake && !lastError) {
        updateBadge(false, true, true);
      }
      const ctrl = typeof AbortController === "function" ? new AbortController() : null;
      pollAbortController = ctrl;
      let timedOut = false;
      let fetchTimeoutId = ctrl
        ? setTimeout(() => {
            timedOut = true;
            try {
              ctrl.abort();
            } catch {}
          }, isHandshake ? 6000 : 28000)
        : null;
      try {
        const tabs = await listTabSummaries();
        if (myGen !== pollGeneration) break;
        const clientId = await ensureClientId();
        if (myGen !== pollGeneration) break;
        const fetchOpts = {
          method: "POST",
          headers: {
            "Authorization": `Bearer ${cfg.token}`,
            "Content-Type": "application/json",
          },
          body: JSON.stringify({
            wait_ms: waitMs,
            client_info: {
              client_id: clientId,
              browser: navigator.userAgent.includes("Edg/") ? "Edge" : "Chrome",
              extension_version: EXT_VERSION,
              tabs,
            },
          }),
        };
        if (ctrl) fetchOpts.signal = ctrl.signal;
        const resp = await fetch(`${cfg.baseUrl}/ext/poll`, fetchOpts);
        if (myGen !== pollGeneration) break;
        if (!resp.ok) {
          throw new Error(`HTTP ${resp.status}`);
        }
        const data = await resp.json();
        if (fetchTimeoutId !== null) {
          clearTimeout(fetchTimeoutId);
          fetchTimeoutId = null;
        }
        if (pollAbortController === ctrl) {
          pollAbortController = null;
        }
        if (myGen !== pollGeneration) break;
        lastConnected = true;
        lastError = "";
        updateBadge(true, true);

        if (data && data.command && data.command.id) {
          const result = await executeCommand(data.command);
          if (myGen !== pollGeneration) break;
          const freshTabs = await listTabSummaries().catch(() => []);
          if (myGen !== pollGeneration) break;
          const replyCtrl = typeof AbortController === "function" ? new AbortController() : null;
          pollAbortController = replyCtrl;
          const replyTimer = replyCtrl
            ? setTimeout(() => {
                try {
                  replyCtrl.abort();
                } catch {}
              }, 10000)
            : null;
          try {
            const replyOpts = {
              method: "POST",
              headers: {
                "Authorization": `Bearer ${cfg.token}`,
                "Content-Type": "application/json",
              },
              body: JSON.stringify({ id: data.command.id, result, tabs: freshTabs }),
            };
            if (replyCtrl) replyOpts.signal = replyCtrl.signal;
            await fetch(`${cfg.baseUrl}/ext/reply`, replyOpts);
          } finally {
            if (replyTimer !== null) clearTimeout(replyTimer);
            if (pollAbortController === replyCtrl) {
              pollAbortController = null;
            }
          }
        }
      } catch (err) {
        if (fetchTimeoutId !== null) {
          clearTimeout(fetchTimeoutId);
          fetchTimeoutId = null;
        }
        if (pollAbortController === ctrl) {
          pollAbortController = null;
        }
        if (myGen !== pollGeneration) break;
        lastConnected = false;
        lastError = timedOut
          ? "Connection timed out waiting for local daemon."
          : String(err && err.message ? err.message : err);
        updateBadge(false, true);
        const sleepCtrl = typeof AbortController === "function" ? new AbortController() : null;
        pollAbortController = sleepCtrl;
        await sleepMs(3000, sleepCtrl ? sleepCtrl.signal : null);
        if (pollAbortController === sleepCtrl) {
          pollAbortController = null;
        }
      } finally {
        if (fetchTimeoutId !== null) {
          clearTimeout(fetchTimeoutId);
          fetchTimeoutId = null;
        }
        if (pollAbortController === ctrl) {
          pollAbortController = null;
        }
      }
    }
  } finally {
    if (myGen === pollGeneration) {
      polling = false;
    }
  }
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 1 });
  pollLoop();
});

chrome.runtime.onStartup.addListener(() => {
  chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 1 });
  pollLoop();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === KEEPALIVE_ALARM) {
    TabDebuggerManager.sweepExpiredWakeSessions().catch(() => {});
    pollLoop();
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    if (msg && msg.type === "get_state") {
      const cfg = await getConfig();
      if (cfg.enabled) {
        if (!cfg.token) {
          lastConnected = false;
          lastError = "Missing Bearer token (copy from http_token.txt).";
          updateBadge(false, true);
        } else if (!isAllowedLoopback(cfg.baseUrl)) {
          lastConnected = false;
          lastError = "Only loopback http://127.0.0.1:<port> is permitted.";
          updateBadge(false, true);
        } else if (!polling) {
          chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 1 });
          pollLoop();
        }
      }
      const connecting = Boolean(cfg.enabled && !lastConnected && !lastError && polling);
      sendResponse({ ...cfg, connected: lastConnected, connecting, lastError });
      return;
    }
    if (msg && msg.type === "save_config") {
      const prevCfg = await getConfig();
      const next = {
        enabled: Boolean(msg.enabled),
        baseUrl: String(msg.baseUrl || DEFAULT_BASE_URL).replace(/\/+$/, ""),
        token: String(msg.token || "").trim(),
      };
      if (!isAllowedLoopback(next.baseUrl)) {
        sendResponse({ ok: false, error: "Only loopback http://127.0.0.1:<port> is permitted." });
        return;
      }
      await chrome.storage.local.set(next);
      if (!next.enabled) {
        stopPollLoop();
        const disableGen = pollGeneration;
        lastConnected = false;
        lastError = "";
        updateBadge(false, false);
        await releaseWakeTab(null).catch(() => {});
        const discToken = next.token || prevCfg.token;
        const discBaseUrl = isAllowedLoopback(next.baseUrl) ? next.baseUrl : prevCfg.baseUrl;
        if (disableGen === pollGeneration && discToken && isAllowedLoopback(discBaseUrl)) {
          const discCtrl = typeof AbortController === "function" ? new AbortController() : null;
          const discTimer = discCtrl
            ? setTimeout(() => {
                try {
                  discCtrl.abort();
                } catch {}
              }, 1500)
            : null;
          try {
            const discOpts = {
              method: "POST",
              headers: { "Authorization": `Bearer ${discToken}` },
            };
            if (discCtrl) discOpts.signal = discCtrl.signal;
            await fetch(`${discBaseUrl}/ext/disconnect`, discOpts);
          } catch {}
          finally {
            if (discTimer !== null) clearTimeout(discTimer);
          }
        }
      } else if (!next.token) {
        stopPollLoop();
        lastConnected = false;
        lastError = "Missing Bearer token (copy from http_token.txt).";
        updateBadge(false, true);
      } else {
        lastConnected = false;
        lastError = "";
        chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 1 });
        restartPollLoop();
      }
      const connecting = Boolean(next.enabled && !lastConnected && !lastError && polling);
      sendResponse({ ok: true, connected: lastConnected, connecting, lastError });
      return;
    }
    if (msg && msg.type === "test_connection") {
      const cfg = await getConfig();
      if (!cfg.token || !isAllowedLoopback(cfg.baseUrl)) {
        sendResponse({ ok: false, error: "Enter valid 127.0.0.1 URL and Bearer token first." });
        return;
      }
      try {
        const resp = await fetch(`${cfg.baseUrl}/ext/status`, {
          headers: { "Authorization": `Bearer ${cfg.token}` },
        });
        if (!resp.ok) {
          sendResponse({ ok: false, error: `Server returned HTTP ${resp.status}` });
          return;
        }
        const st = await resp.json();
        sendResponse({ ok: true, status: st });
      } catch (err) {
        sendResponse({ ok: false, error: String(err && err.message ? err.message : err) });
      }
    }
  })();
  return true;
});
