// Windows GUI MCP Optional Chrome/Edge Manifest V3 Browser Bridge (v2.6.4)
// Loopback WebSocket with an authenticated long-poll fallback.

// Chrome requires a packaged file for document_start. This strict block runs only
// the page observer in MAIN. The worker below stays in a separate, lazy function.
"use strict";
(() => {
// Used both before buffering and again in the trusted worker. MAIN-world
// objects and anything returned by a page must be treated as untrusted data.
function sensitiveDiagnostic(value) {
  return /pass|pw|token|secret|auth|api[-_ ]?key|cookie|credential|payload|body|bearer|basic\s|密码|口令|密钥|验证码/i.test(value);
}

function diagnosticsURL(raw) {
  try {
    if (typeof raw !== "string" || !raw || raw.length > 8192) return "";
    const base = typeof document !== "undefined" ? document.baseURI : undefined;
    const url = new URL(raw, base);
    if (!/^https?:$/.test(url.protocol)) return "";
    let path = url.pathname;
    for (const segment of path.split("/")) {
      let s = segment;
      for (let i=0; i<2 && s.includes("%"); ++i) s = decodeURIComponent(s);
      if (sensitiveDiagnostic(s) || /[%;=:@/\\?#]|[A-Za-z0-9._-]{32,}/i.test(s)) {
        path = "/[redacted]";
        break;
      }
    }
    return (url.origin + path).slice(0, 240);
  } catch { return ""; }
}

function diagnosticSummary(value) {
  if (value instanceof Error) value = value.message;
  if (typeof value !== "string") return "[non-text error]";
  if (value.length > 1000 || sensitiveDiagnostic(value) || /[{}\r\n]|^\s*\[.*\]\s*$/i.test(value)) {
    return "[redacted]";
  }
  const clean = value.replace(/(?:https?:)?\/\/[^\s]+/gi, s => diagnosticsURL(s))
    .replace(/[?#]\S*/g, "").replace(/\b[A-Za-z0-9_-]{32,}\b/g, "[redacted]");
  if (/[=&@]|%[a-f0-9]{2}/i.test(clean)) return "[redacted]";
  return clean.slice(0, 180);
}

function scrubDiagnostics(data, network, limit) {
  if (!Array.isArray(data)) return [];
  const rows = [];
  for (const r of data.slice(-Math.max(1, Math.min(100, Number(limit) || 30)))) {
    if (!r || typeof r !== "object") continue;
    if (network && ["fetch","xhr"].includes(r.source)) {
      const status = Number.isInteger(r.status) && r.status >= 0 && r.status <= 599 ? r.status : 0;
      rows.push({source:r.source, level:"error", url:diagnosticsURL(r.url), status,
        method:typeof r.method === "string" && /^(GET|HEAD|POST|PUT|DELETE|OPTIONS|PATCH|CONNECT|TRACE)$/.test(r.method) ? String(r.method) : "OTHER",
        duration_ms:Number.isFinite(r.duration_ms) ? Math.max(0, Math.round(r.duration_ms)) : 0,
        text:status ? "HTTP " + status : "Network error"});
    } else if (!network && ["console","window","promise"].includes(r.source)) {
      rows.push({source:r.source,level:r.level === "warn" ? "warn" : "error",text:diagnosticSummary(r.text)});
    }
  }
  return rows;
}

if (typeof document !== "undefined") {
  (function installPageDiagnostics() {
    const key = Symbol.for("wgui.page.diagnostics.v1");
    if (globalThis[key]) return;
    const records = [];
    const undo = [];
    let active = true;
    function add(entry) {
      if (!active) return;
      if (records.length >= 100) records.shift();
      records.push(entry);
    }
    function log(source, level, first) {
      try { add({source, level, text:diagnosticSummary(first)}); } catch {}
    }
    function patch(target, prop, factory) {
      try {
        const original = target[prop];
        if (typeof original !== "function") return;
        const wrapper = factory(original);
        target[prop] = wrapper;
        undo.push(() => { if (target[prop] === wrapper) target[prop] = original; });
      } catch {}
    }
    function listen(type, handler) {
      addEventListener(type, handler);
      undo.push(() => removeEventListener(type, handler));
    }
    function metadata(kind, raw, method) {
      const verb = typeof method === "string" && /^[a-z]{1,12}$/i.test(method) ? method.toUpperCase() : "GET";
      return {source:kind, method:verb, url:diagnosticsURL(raw)};
    }
    function failed(info, start, status) {
      try {
        add({...info, status, duration_ms:Math.max(0, Math.round(performance.now()-start)),
             level:"error", text:status ? "HTTP " + status : "Network error"});
      } catch {}
    }
    Object.defineProperty(globalThis, key, {configurable:true, value:Object.freeze({
      read() { return records.map(r => ({...r})); },
      stop() {
        active = false;
        records.length = 0;
        for (const restore of undo.splice(0)) { try { restore(); } catch {} }
        delete globalThis[key];
      },
    })});
    for (const level of ["warn", "error"]) {
      patch(console, level, original => function (...args) {
        log("console", level, args[0]);
        return Reflect.apply(original, this, args);
      });
    }
    listen("error", e => log("window", "error", e.message || "Script error"));
    listen("unhandledrejection", e => log("promise", "error", e.reason));
    patch(globalThis, "fetch", original => function (...args) {
      const start = performance.now();
      const promise = Reflect.apply(original, this, args);
      let info;
      try {
        const input = args[0];
        const raw = typeof input === "string" || input instanceof URL ? input : input?.url;
        info = metadata("fetch", raw instanceof URL ? raw.href : raw, args[1]?.method || input?.method);
      } catch { return promise; }
      return promise.then(response => {
        if (response.status >= 400) failed(info, start, response.status);
        return response;
      }, err => {
        failed(info, start, 0);
        throw err;
      });
    });
    if (typeof XMLHttpRequest !== "undefined") {
      const requests = new WeakMap();
      patch(XMLHttpRequest.prototype, "open", original => function (...args) {
        const result = Reflect.apply(original, this, args);
        try { requests.set(this, metadata("xhr", args[1], args[0])); } catch {}
        return result;
      });
      patch(XMLHttpRequest.prototype, "send", original => function (...args) {
        const info = requests.get(this);
        if (!info) return Reflect.apply(original, this, args);
        const start = performance.now();
        const done = () => {
          if (this.status >= 400 || !this.status) failed(info, start, this.status || 0);
        };
        this.addEventListener("loadend", done, {once:true});
        try { return Reflect.apply(original, this, args); }
        catch (err) {
          this.removeEventListener("loadend", done);
          failed(info, start, 0);
          throw err;
        }
      });
    }
  })();
} else {
  (function startWorker() {
if (typeof importScripts === "function") importScripts("dom_core.js");

const EXT_VERSION = "2.6.4";
const DEFAULT_BASE_URL = "http://127.0.0.1:18765";
const KEEPALIVE_ALARM = "wgui-bridge-keepalive";

let polling = false;
let pollGeneration = 0;
let pollAbortController = null;
const replyControllers = new Set();
let cachedClientId = "";
let lastConnected = false;
let lastError = "";

function isAllowedLoopback(urlStr) {
  try {
    const u = new URL(urlStr);
    return u.protocol === "http:" && (u.hostname === "127.0.0.1" || u.hostname === "localhost") &&
      !u.username && !u.password && u.pathname === "/" && !u.search && !u.hash;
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
  for (const ctrl of replyControllers) ctrl.abort();
  replyControllers.clear();
  activeConnection?.finish();
  cancelDisconnectedCommands();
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
  const tabs = await raceWithTimeout(chrome.tabs.query({}), 2000, null);
  if (!tabs) throw new Error("Browser tab listing timed out.");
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

function optionalTabSnapshot() {
  return raceWithTimeout(listTabSummaries().catch(() => undefined), 350, undefined);
}

async function resolveTabId(params) {
  if (params.tab_id) {
    const n = Number(params.tab_id);
    if (Number.isSafeInteger(n) && n > 0) return n;
    throw new Error("Invalid browser tab id. Use the complete id returned by list_tabs.");
  }
  const tabs = await raceWithTimeout(chrome.tabs.query({}), 1200, null);
  if (!tabs) throw new Error("Tab lookup timed out. Retry with an explicit tab_id.");
  const uSub = String(params.tab_url || "").toLowerCase();
  const tSub = String(params.tab_title || "").toLowerCase();
  if (uSub || tSub) {
    const match = tabs.find(
      (t) =>
        (!uSub || String(t.url || "").toLowerCase().includes(uSub)) &&
        (!tSub || String(t.title || "").toLowerCase().includes(tSub))
    );
    if (match && match.id) return match.id;
    throw new Error("No tab matched the requested title or URL. Refresh list_tabs.");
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
  const tabs = await raceWithTimeout(chrome.tabs.query({}), 1000, null);
  if (!tabs) throw new Error("Cannot identify existing tabs before clicking. Retry.");
  return new Set(tabs.map((t) => t.id));
}

async function diffOpenedTabs(beforeIds, opener) {
  const tabs = await raceWithTimeout(chrome.tabs.query({}).catch(() => []), 1000, []);
  const opened = [];
  for (const t of tabs) {
    if (!beforeIds.has(t.id) && t.openerTabId === opener) {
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
    const tabInfo = await raceWithTimeout(chrome.tabs.get(tabId), 500, null);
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

const pendingWakes = new Set();

async function wakeTabViaDebugger(tabId, ttlMs = 15000, guard = () => {}) {
  const pending = {tid:Number(tabId)};
  pendingWakes.add(pending);
  function check() {
    guard(pending.tid);
    if (!pendingWakes.has(pending)) throw new Error("Wake request was released.");
  }
  try {
    check();
    return await setupWakeTab(tabId, ttlMs, check);
  } finally {
    pendingWakes.delete(pending);
  }
}

async function setupWakeTab(tabId, ttlMs, check) {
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
    tabInfo = await raceWithTimeout(chrome.tabs.get(tid), 1500, null);
    if (!tabInfo) throw new Error("Tab lookup timed out.");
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
    await ensureTabAwakeAndScriptable(tid, check);
  }

  const sess = TabDebuggerManager._getOrCreate(tid);
  sess.inFlight += 1;
  const target = { tabId: tid };
  const STEP_TIMEOUT = Symbol("wake_step_timeout");
  let setupOk = false;

  try {
    check();
    const att = await TabDebuggerManager.ensureAttached(tid, 2500);
    if (!att.ok) {
      return {
        ok: false,
        bridge: "extension",
        tab_id: String(tid),
        error: `Failed to attach debugger for wake_tab (${att.reason || "attach_failed"}).`,
      };
    }

    check();
    // 1. Page.enable (skip if already enabled or if tab is currently blocked by a native JS dialog)
    if (!sess.pageEnabled) {
      const dialogBlocked = await isTabBlockedByDialog(tid, 400);
      check();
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

    check();
    // 2. Emulation.setFocusEmulationEnabled({ enabled: true }) so trusted mouse clicks & focus-dependent SPA widgets work
    try {
      const fe = await raceWithTimeout(
        chrome.debugger.sendCommand(target, "Emulation.setFocusEmulationEnabled", { enabled: true }).then(() => true),
        1000,
        STEP_TIMEOUT
      );
      if (fe === true) sess.focusEmulated = true;
    } catch {}

    check();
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

    check();
    if (!sess.attached || TabDebuggerManager.getSession(tid) !== sess) {
      throw new Error("Tab detached during wake.");
    }
    sess.wakeActive = true;
    TabDebuggerManager.touchWake(tid, clampedTtl);
    setupOk = true;
  } finally {
    sess.inFlight = Math.max(0, sess.inFlight - 1);
    if (!setupOk && !sess.wakeActive && TabDebuggerManager.getSession(tid) === sess) {
      // A late focus/screencast acknowledgement may arrive after disable.
      await releaseWakeTab(tid);
    }
  }

  // Allow compositor ~200ms to flip document.visibilityState -> 'visible' and mount SPA content
  let ph;
  try {
    await sleepMs(200);
    check();
    ph = await probeTabHidden(tid, 600);
    check();
  } catch (err) {
    if (TabDebuggerManager.getSession(tid) === sess) await releaseWakeTab(tid);
    throw err;
  }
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
  const all = tabId == null || tabId === "";
  for (const pending of pendingWakes) {
    if (all || pending.tid === Number(tabId)) pendingWakes.delete(pending);
  }
  if (all) {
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

async function dispatchTrustedMouseClickViaDebugger(tabId, cx, cy, timeoutMs = 1500, beforePress = null, check = () => {}) {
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
  check();
  return await TabDebuggerManager.withTabDebugger(
    tabId,
    async ({ target }) => {
      let pressed = false, released = false;
      try {
        const rem = () => Math.max(150, capMs - (Date.now() - start));
        for (const ev of [
          { type: "mouseMoved", x, y },
          { type: "mousePressed", x, y, button: "left", clickCount: 1 },
          { type: "mouseReleased", x, y, button: "left", clickCount: 1 },
        ]) {
          if (ev.type === "mousePressed" && beforePress && !(await beforePress())) {
            return { ok:false, reason:"STALE_REF" };
          }
          if (ev.type !== "mouseReleased") check();
          if (ev.type === "mousePressed") pressed = true;
          if (ev.type === "mouseReleased") released = true;
          const ok = await raceWithTimeout(
            chrome.debugger.sendCommand(target, "Input.dispatchMouseEvent", ev).then(() => true),
            rem(),
            TIMED_OUT
          );
          if (ok === TIMED_OUT) {
            return { ok: false, pressed, reason: "dispatch_timeout" };
          }
        }
        return { ok: true };
      } catch (err) {
        const msg = String(err && err.message ? err.message : err).slice(0, 120);
        return { ok: false, pressed, reason: `dispatch_error:${msg}` };
      } finally {
        if (pressed && !released) {
          try {
            await raceWithTimeout(chrome.debugger.sendCommand(target, "Input.dispatchMouseEvent",
              {type:"mouseReleased", x, y, button:"left", clickCount:1}), 400, null);
          } catch {}
        }
      }
    },
    { timeoutMs: capMs, detachTimeoutMs: 400 }
  );
}

async function dispatchTrustedEscapeViaDebugger(tabId, timeoutMs = 1000, check = () => {}) {
  if (!chrome.debugger || typeof chrome.debugger.attach !== "function") {
    return { ok: false, reason: "no_debugger_api" };
  }
  const capMs = Math.max(250, Math.min(3000, Number(timeoutMs) || 1000));
  const TIMED_OUT = Symbol("esc_dbg_timeout");
  check();
  return await TabDebuggerManager.withTabDebugger(
    tabId,
    async ({ target }) => {
      try {
        check();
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
    const tabInfo = await raceWithTimeout(chrome.tabs.get(tabId), 500, null);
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
        world: "ISOLATED", injectImmediately: true,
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

const dismissingTabs = new Set();

async function dismissOnce(tabId, accept = true, promptText = null, timeoutMs = 1800, check = () => {}) {
  // Dialogs must bypass a stalled navigation but never each other.
  if (dismissingTabs.has(tabId)) {
    return {ok:false, error_code:"DIALOG_BUSY", error:"Another dialog operation is still pending for this tab."};
  }
  check();
  dismissingTabs.add(tabId);
  try {
    return await dismissDialogViaDebugger(tabId, accept, promptText, timeoutMs, check);
  } finally {
    dismissingTabs.delete(tabId);
  }
}

async function dismissDialogViaDebugger(tabId, accept, promptText, timeoutMs, check) {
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
    check();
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
    check();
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

const tabLoads = new Map();

async function ensureTabAwakeAndScriptable(tabId, check = () => {}) {
  check();
  let load = tabLoads.get(tabId);
  if (!load) {
    load = {checks:new Set([check])};
    tabLoads.set(tabId, load);
    const stillWanted = () => {
      for (const guard of load.checks) {
        try { guard(); return; } catch {}
      }
      throw new Error("No live request is waiting for this tab.");
    };
    load.promise = loadScriptableTab(tabId, stillWanted).finally(() => tabLoads.delete(tabId));
  }
  load.checks.add(check);
  const info = await load.promise;
  check();
  return info;
}

async function loadScriptableTab(tabId, check) {
  let tabInfo = await raceWithTimeout(chrome.tabs.get(tabId), 2500, null);
  if (!tabInfo) throw new Error("Tab lookup timed out.");
  const tabUrl = String((tabInfo && tabInfo.url) || "");
  if (/^(chrome|edge|about|devtools|chrome-extension):/i.test(tabUrl)) {
    throw new Error(`Browser restricts scripting on internal page: ${tabUrl.split("?")[0]}`);
  }
  if (tabInfo && tabInfo.discarded) {
    // Auto-wake Chrome Memory-Saver sleeping tabs silently in the background (0 focus steal)
    check();
    const expired = Symbol("reload_timeout");
    if (await raceWithTimeout(chrome.tabs.reload(tabId), 2500, expired) === expired) {
      throw new Error("Sleeping tab did not acknowledge reload.");
    }
    const deadline = Date.now() + 12000;
    while (Date.now() < deadline) {
      await sleepMs(150);
      check();
      tabInfo = await raceWithTimeout(chrome.tabs.get(tabId), 1200, null);
      if (tabInfo && !tabInfo.discarded && tabInfo.status === "complete") return tabInfo;
    }
    throw new Error("Sleeping tab did not finish loading.");
  }
  return tabInfo;
}

async function runInTab(tabId, func, args = [], world = "ISOLATED", opts = {}) {
  // Reads can wake discarded tabs. The guard must belong to this particular
  // command, even when a different command is writing the same tab.
  const {check = () => {}} = opts;
  check();
  if (!opts.alreadyAwake) await ensureTabAwakeAndScriptable(tabId, check);
  check();
  const action = String(opts.action || "script");
  const maxWaitMs = Math.max(2000, Math.min(32000, Number(opts.maxWaitMs) || 12000));
  const checkAfterMs = Math.max(action === "wait_for" ? 100 : 800, Math.min(maxWaitMs, Number(opts.checkDialogAfterMs) || 2200));
  const periodicProbe = Boolean(opts.periodicProbe);

  // executeScript serializes the function without its surrounding scope.
  if (typeof func === "string") {
    args = [func, ...args];
    func = windowsGuiDOM;
  }
  const execPromise = chrome.scripting
    .executeScript({
      target: opts.allFrames ? { tabId, allFrames: true } :
        opts.frameId != null ? { tabId, frameIds: [Number(opts.frameId)] } : { tabId },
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
      return opts.allFrames || opts.frameResults ? results : results[0].result;
    }
    // Check if the tab renderer is blocked by a native Chrome JS dialog (beforeunload / alert / confirm)
    if (await isTabBlockedByDialog(tabId, 900)) {
      return makeDialogBlockedError(tabId, action);
    }
    if (action === "wait_for") {
      nextCheck = maxWaitMs;
    } else if (!periodicProbe) {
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

function pageDisarmBeforeUnload(expires) {
  // A stalled injection may run after navigate has already returned. Even if
  // timers are throttled, expired wrappers must behave like the originals.
  const left = expires - Date.now();
  if (!(left > 0)) return {ok:false, disarmed:false};
  const restore = [];
  function duringNavigation(original) {
    return function (...args) {
      if (Date.now() >= expires) return original.apply(this, args);
    };
  }
  setTimeout(() => { for (const undo of restore) { try { undo(); } catch {} } }, left);
  try {
    const original = window.onbeforeunload;
    if (typeof original === "function") {
      const guard = duringNavigation(original);
      window.onbeforeunload = guard;
      restore.push(() => { if (window.onbeforeunload === guard) window.onbeforeunload = original; });
    }
  } catch {}
  // Handlers already registered on window can run before a capture listener.
  // Affect only BeforeUnloadEvent and leave new registrations untouched.
  for (const key of ["preventDefault", "returnValue"]) {
    try {
      const proto = BeforeUnloadEvent.prototype;
      const original = Object.getOwnPropertyDescriptor(proto, key);
      const fn = key === "preventDefault" ? proto[key] : original?.set;
      if (typeof fn !== "function") continue;
      const field = key === "preventDefault" ? "value" : "set";
      const guard = duringNavigation(fn);
      Object.defineProperty(proto, key, {configurable:true, ...original, [field]:guard});
      restore.push(() => {
        if (Object.getOwnPropertyDescriptor(proto, key)?.[field] !== guard) return;
        if (original) Object.defineProperty(proto, key, original);
        else delete proto[key];
      });
    } catch {}
  }
  return { ok: true, disarmed: true };
}

function pageArmClickProbe(id) {
  try { window.__wguiClickProbe?.cleanup?.(); } catch {}
  const state = {mousedown:false, click:false, trusted:false};
  const record = e => {
    state[e.type] = true;
    if (e.isTrusted) state.trusted = true;
  };
  document.addEventListener("mousedown", record, true);
  document.addEventListener("click", record, true);
  const cleanup = () => {
    clearTimeout(timer);
    document.removeEventListener("mousedown", record, true);
    document.removeEventListener("click", record, true);
    if (window.__wguiClickProbe?.id === id) delete window.__wguiClickProbe;
  };
  const timer = setTimeout(cleanup, 5000);
  window.__wguiClickProbe = {id, state, cleanup};
  return {ok:true, origin:performance.timeOrigin};
}

function pageConsumeClickProbe(id) {
  const probe = window.__wguiClickProbe;
  if (!probe || probe.id !== id) return {mousedown:false, click:false, trusted:false, origin:performance.timeOrigin};
  probe.cleanup();
  return probe.state;
}

function pageArmWindowOpenSpy(id) {
  try { window.__wguiOpenSpy?.cleanup?.(); } catch {}
  const origOpen = window.open;
  if (typeof origOpen !== "function") return {ok:false};
  const urls = new Set();
  let blocked = false;
  let active = true;
  const wrapped = function (...args) {
    let win = null;
    try { win = origOpen.apply(this, args); } catch {}
    if (!win && active) {
      blocked = true;
      try {
        // Keep the actual navigation URL only for the duration of this click.
        if (typeof args[0] === "string" && args[0].trim() && args[0].length <= 8192 && urls.size < 8) {
          const url = new URL(args[0], location.href);
          if (/^https?:$/.test(url.protocol) && !url.username && !url.password) urls.add(url.href);
        }
      } catch {}
    }
    return win;
  };
  const cleanup = () => {
    active = false;
    clearTimeout(timer);
    urls.clear();
    if (window.open === wrapped) window.open = origOpen;
    if (window.__wguiOpenSpy?.id === id) delete window.__wguiOpenSpy;
  };
  const timer = setTimeout(cleanup, 3000);
  window.__wguiOpenSpy = {id, cleanup, consume() {
    const result = {popup_blocked:blocked, blocked_open_urls:[...urls]};
    cleanup();
    return result;
  }};
  window.open = wrapped;
  return {ok:true};
}

function pageConsumeWindowOpenSpy(id) {
  const spy = window.__wguiOpenSpy;
  return spy && spy.id === id ? spy.consume() : {popup_blocked:false, blocked_open_urls:[]};
}

async function consumeProbe(tabId, frameId, world, func, id) {
  // Cleanup must run even after command expiry. Never wake a discarded tab.
  const target = frameId != null ? {tabId,frameIds:[Number(frameId)]} : {tabId};
  const result = await raceWithTimeout(chrome.scripting.executeScript({target,world,func,args:[id]}), 800, null);
  return result?.[0]?.result;
}

function newProbeId() {
  return globalThis.crypto?.randomUUID?.() || String(Date.now()) + Math.random();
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

const DIAGNOSTICS_ID = "wgui-page-diagnostics-v1";
let diagnosticsTask = Promise.resolve();
let diagnosticsWanted = false;
const pendingInstalls = new Set();

function eligibleDocument(t) {
  return t.id && !t.discarded && /^https?:/.test(t.url || "") &&
    !/^https?:\/\/(?:chromewebstore\.google\.com\/|chrome\.google\.com\/webstore|microsoftedge\.microsoft\.com\/addons)/i.test(t.url);
}

async function removeDiagnostics(tabId) {
  try {
    const cleanup = chrome.scripting.executeScript({
      target:{tabId}, world:"MAIN",
      func:() => globalThis[Symbol.for("wgui.page.diagnostics.v1")]?.stop(),
    });
    return await raceWithTimeout(cleanup.then(() => true), 1200, false);
  } catch {
    // A tab closed while enumerating no longer contains our script.
    try {
      const tab = await raceWithTimeout(chrome.tabs.get(tabId), 500, null);
      return tab != null && !eligibleDocument(tab);
    } catch (error) {
      return /no tab with id|tab was closed/i.test(String(error?.message));
    }
  }
}

async function installDiagnostics(tabId) {
  const operation = chrome.scripting.executeScript({
    target:{tabId}, world:"MAIN", files:["background.js"],
  });
  pendingInstalls.add(operation);
  const settled = operation.then(async () => {
    // Injection may complete after its timeout or after a disable.
    if (!diagnosticsWanted) await removeDiagnostics(tabId);
  }).finally(() => pendingInstalls.delete(operation));
  return raceWithTimeout(settled, 1200, null);
}

function syncDiagnostics(enabled) {
  diagnosticsWanted = enabled;
  diagnosticsTask = diagnosticsTask.catch(() => {}).then(async () => {
    if (!chrome.scripting?.registerContentScripts || enabled !== diagnosticsWanted) return true;
    const ids = [DIAGNOSTICS_ID];
    if (enabled) {
      const installed = await chrome.scripting.getRegisteredContentScripts({ids});
      if (installed.length || !diagnosticsWanted) return true;
      await chrome.storage.local.set({diagnosticsCleanupPending:true});
      await chrome.scripting.registerContentScripts([{
        id: DIAGNOSTICS_ID, matches:["http://*/*", "https://*/*"], js:["background.js"],
        world:"MAIN", runAt:"document_start", persistAcrossSessions:true,
      }]);
      if (!diagnosticsWanted) return true;
      const tabs = await raceWithTimeout(chrome.tabs.query({}), 1200, []);
      if (diagnosticsWanted) await Promise.allSettled(tabs.filter(eligibleDocument).map(t => installDiagnostics(t.id)));
      return true;
    }
    // Unregistering only affects future documents. Remember unfinished cleanup
    // across worker restarts and retry even after successful unregistration.
    let dirty = (await chrome.storage.local.get({diagnosticsCleanupPending:false})).diagnosticsCleanupPending;
    for (let attempt = 0; attempt < 2 && !diagnosticsWanted; ++attempt) {
      let unregistered = false;
      try {
        const installed = await chrome.scripting.getRegisteredContentScripts({ids});
        if (installed.length) {
          dirty = true;
          await chrome.storage.local.set({diagnosticsCleanupPending:true});
          await chrome.scripting.unregisterContentScripts({ids});
        }
        unregistered = true;
      } catch { dirty = true; }
      if (!dirty && !pendingInstalls.size) return true;
      if (diagnosticsWanted) return true;
      const tabs = await raceWithTimeout(chrome.tabs.query({}).catch(() => null), 1200, null);
      if (tabs) {
        const cleaned = await Promise.all(tabs.filter(eligibleDocument).map(t => removeDiagnostics(t.id)));
        if (unregistered && cleaned.every(Boolean) && !pendingInstalls.size) {
          await chrome.storage.local.set({diagnosticsCleanupPending:false});
          return true;
        }
      }
      if (!attempt) await sleepMs(100);
    }
    // The keep-alive alarm will re-enter this branch while disabled.
    await chrome.storage.local.set({diagnosticsCleanupPending:true});
    return false;
  });
  return diagnosticsTask;
}

function readPageDiagnostics(action, limit) {
  const observer = globalThis[Symbol.for("wgui.page.diagnostics.v1")];
  const cap = Math.max(1, Math.min(100, Number(limit) || 30));
  const rows = observer?.read?.();
  const entries = Array.isArray(rows) ? rows.filter(r =>
    action === "network_entries" ? (r.source === "xhr" || r.source === "fetch") :
    r.source === "console" || r.source === "window" || r.source === "promise"
  ).slice(-cap) : [];
  return {ok:true, recording:Array.isArray(rows), entries};
}

async function diagnosticsForTab(tid, action, limit, check = () => {}) {
  const network = action === "network_entries";
  await ensureTabAwakeAndScriptable(tid, check);
  // Neither world depends on the other. MAIN can be blocked or spoofed by the
  // site, while performance entries from the isolated world remain usable.
  const [main, isolated] = await Promise.allSettled([
    runInTab(tid, readPageDiagnostics, [action, limit], "MAIN", {action, check, alreadyAwake:true, maxWaitMs:2500}),
    network ? runInTab(tid, pageNetworkEntries, [limit], "ISOLATED", {action, check, alreadyAwake:true, maxWaitMs:2500}) : null,
  ]);
  const history = main.value?.ok === true && Array.isArray(main.value.entries) ? main.value : null;
  const timing = isolated.value?.ok === true && Array.isArray(isolated.value.entries) ? isolated.value : null;
  if (!history && !timing) {
    return {ok:false, tab_id:String(tid), bridge:"extension", error_code:"DIAGNOSTICS_UNAVAILABLE",
            error:"Page diagnostics unavailable. Check the target tab and any open dialogs."};
  }
  const state = {ok:true, tab_id:String(tid), bridge:"extension", recording:history?.recording === true};
  const records = scrubDiagnostics(history?.entries, network, limit);
  if (state.recording) state.source = "page_history";
  else state.note = "No history for this page. Enable the extension and reload the tab to record errors.";
  if (!network) return {...state, logs:records, count:records.length};
  if (!timing) state.note = "Resource timing unavailable. Only recorded fetch and XHR errors are available.";
  const entries = (timing?.entries || []).map(e => ({...e, name:diagnosticsURL(e.name)}));
  return {...state, entries, count:entries.length, errors:records, error_count:records.length};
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
  let compiled = false;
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
    compiled = true;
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
    if (!compiled) out.compile_failed = true;
    if (tabHidden && err && err._wguiTimedOut) {
      out.hint = "tab_occluded_throttled";
    }
    return out;
  }
}

async function runDebuggerClickWithDeliveryProbe(tabId, cx, cy, timeoutMs, probeWorld, tabHidden, actionName, frameId = null, ref = null, check = () => {}) {
  const id = newProbeId();
  let probeArmed = false, origin;
  try {
    const armed = await runInTab(tabId, pageArmClickProbe, [id], probeWorld,
      { frameId, check, action: actionName, maxWaitMs: 2000 });
    origin = armed?.origin;
    probeArmed = armed?.ok === true;
  } catch {}
  const beforePress = ref ? async () => {
    const valid = await runInTab(tabId, "pageClickSelector", [ref, 0, false, false, {x:cx, y:cy, probeId:id}],
      "ISOLATED", { frameId, check, action:actionName, maxWaitMs:2000 });
    return valid?.ok === true;
  } : null;
  let dbg;
  let probe = { mousedown: false, click: false, trusted: false, navigated: false };
  try {
    dbg = await dispatchTrustedMouseClickViaDebugger(tabId, cx, cy, timeoutMs, beforePress, check);
  } finally {
    try {
      const pRes = await consumeProbe(tabId, frameId, probeWorld, pageConsumeClickProbe, id);
      if (pRes && typeof pRes === "object") {
        probe = {
          mousedown: Boolean(pRes.mousedown),
          click: Boolean(pRes.click),
          trusted: Boolean(pRes.trusted),
          navigated: Number.isFinite(origin) && Number.isFinite(pRes.origin) && origin !== pRes.origin,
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
  if (ref && (dbg.ok || dbg.pressed) && !probe.navigated && !(probe.click && probe.trusted)) {
    return {ok:false, delivered, reason:"ACTION_UNCERTAIN"};
  }
  if (!dbg.ok) {
    if (dbg.reason === "STALE_REF") return dbg;
    if (probe.navigated || (probe.click && probe.trusted)) {
      return { ok: true, delivered: true, navigated: probe.navigated, reason: null };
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

async function executeClickWithUserGesture(tabId, locateFn, locateArgs, actionName, frameId = null, check = () => {}) {
  const ref = locateFn === "pageClickSelector" && /^@e\d+$/.test(locateArgs[0]) ? locateArgs[0] : null;
  const beforeIds = await snapshotTabIds();
  const loc = await runInTab(tabId, locateFn, [...locateArgs, false], "ISOLATED", { frameId, check, action: actionName });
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
      actionName,
      frameId,
      ref,
      check
    );
    if (probeRes.reason === "STALE_REF") {
      return { ok:false, error_code:"STALE_REF", error:"Target changed on mouse move. Refresh snapshot_page." };
    }
    if (probeRes.reason === "ACTION_UNCERTAIN") return {ok:false, error_code:"ACTION_UNCERTAIN", do_not_retry:true};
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
    const id = newProbeId();
    try {
      await runInTab(tabId, pageArmWindowOpenSpy, [id], "MAIN", { frameId, check, action: actionName, maxWaitMs: 2000 });
    } catch {}
    let failure;
    try {
      const delivery = await runInTab(tabId, ref ? "pageFinishRefClick" : pageTriggerStoredClick,
        [ref || "click"], "ISOLATED", { frameId, check, action: actionName });
      if (!delivery?.ok) failure = delivery || { ok:false, error_code:"STALE_REF", error:"Click target unavailable." };
    } catch (err) {
      if (!isNavDestroyedMessage(err && err.message ? err.message : err)) throw err;
    } finally {
      try {
        const spyRes = await consumeProbe(tabId, frameId, "MAIN", pageConsumeWindowOpenSpy, id);
        if (spyRes && typeof spyRes === "object") {
          popupBlocked = Boolean(spyRes.popup_blocked);
          blockedOpenUrls = Array.isArray(spyRes.blocked_open_urls) ?
            spyRes.blocked_open_urls.slice(0, 8).filter(raw => {
              try {
                if (typeof raw !== "string" || raw.length > 8192) return false;
                const url = new URL(raw);
                return /^https?:$/.test(url.protocol) && !url.username && !url.password;
              } catch { return false; }
            }) : [];
        }
      } catch {}
    }
    if (failure) return failure;
    if (popupBlocked && blockedOpenUrls.length > 0) {
      const safeHttpUrls = blockedOpenUrls.filter((u) => /^https?:\/\//i.test(String(u || "")));
      for (const safeUrl of safeHttpUrls) {
        try {
          check();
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
  const diffTabs = await diffOpenedTabs(beforeIds, tabId);
  const tabMap = new Map();
  for (const t of diffTabs) tabMap.set(t.tab_id, t);
  for (const t of createdTabs) {
    if (!tabMap.has(t.tab_id)) tabMap.set(t.tab_id, t);
  }
  const opened_tabs = Array.from(tabMap.values(), t => {
    const clean = diagnosticsURL(t.url);
    return {tab_id:t.tab_id, url:clean, title:/^(?:https?:)?\/\//i.test(t.title) ? clean : t.title};
  });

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
    frame_id: frameId ?? 0,
    trusted: usedDebugger,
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
      result.blocked_open_urls = blockedOpenUrls.map(diagnosticsURL).filter(Boolean);
    }
  }
  if (popupBlocked && method !== "dom_click_fallback_tab_create") {
    result.hint = "tab_occluded_popup_blocked";
  } else if (tabHidden && method === "dom_click_fallback") {
    result.hint = "tab_occluded_throttled";
  }
  return result;
}

async function executeSelectOption(tabId, p, check = () => {}) {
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
    "pagePrepareSelectTrigger",
    [p.selector || "", p.label || "", Number(p.index) || 0, optionList, multiple, exact],
    "ISOLATED",
    { check, action: "select_option" }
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
  const clickRef = ref => runInTab(tabId, "pageFinishRefClick", [ref, true], "ISOLATED", { check, action: "select_option" });
  if (prep.already_open) {
    openMethod = "already_open";
  } else if (tabHidden || !triggerInViewport || prep.covered || !(prep.w > 0 && prep.h > 0)) {
    const delivery = await clickRef(prep.ref);
    if (!delivery?.ok) return delivery || {ok:false, error_code:"STALE_REF"};
    debuggerFallbackReason = tabHidden ? "skipped_while_occluded" : (!triggerInViewport ? "out_of_viewport" : (prep.covered ? "covered" : "invalid_coords"));
    if (debuggerFallbackReason === "covered") openMethod = "dom_trigger_retry";
  } else {
    const openProbe = await runDebuggerClickWithDeliveryProbe(
      tabId,
      prep.cx,
      prep.cy,
      1500,
      "ISOLATED",
      tabHidden,
      "select_option", null, prep.ref, check
    );
    if (openProbe.reason === "STALE_REF") return {ok:false, error_code:"STALE_REF", error:"Select trigger changed."};
    if (openProbe.ok) {
      openMethod = "debugger_input_mouse";
    } else {
      if (openProbe.reason === "ACTION_UNCERTAIN") return {ok:false, error_code:"ACTION_UNCERTAIN", do_not_retry:true};
      debuggerFallbackReason = openProbe.reason || "debugger_failed";
      const delivery = await clickRef(prep.ref);
      if (!delivery?.ok) return delivery || {ok:false, error_code:"STALE_REF"};
      openMethod = "dom_trigger_fallback";
    }
  }

  const picked = [];
  let lastOptionClickMethod = null;
  for (const targetOpt of optionList) {
    let hit = null;
    let filteredTried = false;
    const deadline = Date.now() + 2200;
    while (Date.now() < deadline) {
      await sleepMs(110);
      const probe = await runInTab(tabId, "pageFindPortalOption", [targetOpt, exact, prep.ref], "ISOLATED", { check, action: "select_option" });
      if (probe && probe.error_code) return { ...probe, selected_so_far:picked };
      if (probe && probe.found) {
        hit = probe;
        break;
      }
      if (!filteredTried && prep.has_search_input && Date.now() > deadline - 1700) {
        filteredTried = true;
        await runInTab(tabId, "pageFilterSelectInput", [targetOpt, prep.ref], "ISOLATED", { check, action: "select_option" }).catch(() => {});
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
      const delivery = await clickRef(hit.ref);
      if (!delivery?.ok) return {ok:false, error_code:"STALE_REF", ...delivery, selected_so_far:picked};
      lastOptionClickMethod = "dom_option_click";
    } else {
      const optProbe = await runDebuggerClickWithDeliveryProbe(
        tabId,
        hit.cx,
        hit.cy,
        1500,
        "ISOLATED",
        optHidden,
        "select_option", null, hit.ref, check
      );
      if (optProbe.reason === "STALE_REF") return {ok:false, error_code:"STALE_REF", error:"Option changed.", selected_so_far:picked};
      if (optProbe.ok) {
        lastOptionClickMethod = "debugger_input_mouse";
      } else {
        if (optProbe.reason === "ACTION_UNCERTAIN") return {ok:false, error_code:"ACTION_UNCERTAIN", do_not_retry:true, selected_so_far:picked};
        if (!debuggerFallbackReason && optProbe.reason) debuggerFallbackReason = optProbe.reason;
        const delivery = await clickRef(hit.ref);
        if (!delivery?.ok) return {ok:false, error_code:"STALE_REF", ...delivery, selected_so_far:picked};
        lastOptionClickMethod = "dom_option_fallback";
      }
    }
    picked.push(hit.text || targetOpt);
    await sleepMs(110);
  }

  if (multiple && !prep.already_open) {
    if (tabHidden) {
      await runInTab(tabId, pageDismissSelectDom, [], "ISOLATED", { check, action: "select_option" }).catch(() => {});
    } else {
      const escRes = await dispatchTrustedEscapeViaDebugger(tabId, 800, check);
      if (!escRes || !escRes.ok) {
        await runInTab(tabId, pageDismissSelectDom, [], "ISOLATED", { check, action: "select_option" }).catch(() => {});
      }
    }
    await sleepMs(80);
  }
  const readBack = await runInTab(tabId, "pageReadSelectValue", [], "ISOLATED", { check, action: "select_option" }).catch(() => ({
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

async function evalJsViaDebuggerWithNavGuard(tabId, expression, awaitPromise, timeoutMs, prevUrl, check = () => {}) {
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
        const cur = await raceWithTimeout(chrome.tabs.get(tabId), 500, null);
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
    check();
    const dbgOut = await TabDebuggerManager.withTabDebugger(
      tabId,
      async ({ target }) => {
        const trimmedExpr = String(expression || "").trim().replace(/;+\s*$/, "");
        const evalExpr =
          trimmedExpr.startsWith("{") && trimmedExpr.endsWith("}")
            ? `(\n${trimmedExpr}\n)`
            : String(expression || "");
        check();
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

async function runEvalJsWithNavGuard(tabId, expression, awaitPromise, timeoutMs, check = () => {}) {
  const beforeTab = await ensureTabAwakeAndScriptable(tabId, check);
  check();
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
        const cur = await raceWithTimeout(chrome.tabs.get(tabId), 500, null);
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
          const payload = settled?.results?.[0]?.result;
          if (typeof payload?.ok === "boolean") return payload;
        }
        return await makeNavPayload(outcome.tab_closed, outcome.current_url);
      }
      if (outcome && outcome.err) {
        const errStr = String(outcome.err && outcome.err.message ? outcome.err.message : outcome.err);
        if (navTriggered || tabClosed || isNavDestroyedMessage(errStr)) {
          return await makeNavPayload(tabClosed, navUrl);
        }
        throw outcome.err;
      }
      const res = outcome?.results?.[0]?.result;
      if (typeof res?.ok !== "boolean") {
        // Chrome can resolve the injection with a null result just before the
        // old document's navigation notification. A real null is wrapped by pageEvalJs.
        if (!navTriggered) await raceWithTimeout(navPromise, 140, null);
        if (navTriggered) return await makeNavPayload(tabClosed, navUrl);
        return {ok:false, error_code:"NO_SCRIPT_RESULT", error:"Script context returned no result."};
      }
      if (!res.ok && res.compile_failed && isCspEvalError(res.error)) {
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
    return await evalJsViaDebuggerWithNavGuard(tabId, expression, awaitPromise, tMs, prevUrl, check);
  }
}

async function sendFileCommand(target, method, params) {
  const timeout = Symbol("debugger_timeout");
  const result = await raceWithTimeout(chrome.debugger.sendCommand(target, method, params), 3000, timeout);
  if (result === timeout) throw new Error("Browser debugger timed out during " + method);
  return result;
}

// A closed shadow root cannot be inspected in the page world. Give the
// debugger a temporary handle in *our* isolated world, without changing DOM
// attributes, exposing a file path to the page, or picking a different match.
async function locateIsolatedFileInput(tabId, target, selector, index, check = () => {}) {
  const key = "__wguiFile_" + crypto.randomUUID().replace(/-/g, "");
  const contexts = [];
  const listener = (source, method, params) => {
    const ctx = params?.context;
    if (source.tabId === tabId && method === "Runtime.executionContextCreated" &&
        ctx?.auxData?.isDefault === false && ctx.origin === "chrome-extension://" + chrome.runtime.id) {
      contexts.push(ctx.id);
    }
  };
  chrome.debugger.onEvent.addListener(listener);
  try {
    const located = await runInTab(tabId, "pageFileHandle", [selector, index, key], "ISOLATED", {check});
    if (!located?.ok) return null;
    check();
    await sendFileCommand(target, "Runtime.enable");
    for (const contextId of contexts) {
      const res = await sendFileCommand(target, "Runtime.evaluate", {
        contextId, expression: "globalThis." + key, returnByValue: false,
      });
      if (res?.result?.objectId) return res.result.objectId;
    }
    return null;
  } finally {
    chrome.debugger.onEvent.removeListener(listener);
    await sendFileCommand(target, "Runtime.disable").catch(() => {});
    // Clean up the handle without waking a discarded page.
    await raceWithTimeout(chrome.scripting.executeScript({target:{tabId}, world:"ISOLATED",
      func:k => { delete globalThis[k]; }, args:[key]}).catch(() => {}), 500, null);
  }
}

// Silent background file upload via unified TabDebuggerManager -> DOM.setFileInputFiles
async function setFilesViaDebugger(tabId, selector, files, index = 0, check = () => {}) {
  if (!chrome.debugger || typeof chrome.debugger.attach !== "function") {
    return {
      ok: false,
      bridge: "extension",
      error_code: "EXTENSION_PERMISSION_MISSING",
      error:
        "Extension 'debugger' permission is not active. Click Reload on 'Windows GUI MCP Browser Bridge' in chrome://extensions, or fall back to gui_batch action='handle_file_dialog'.",
    };
  }
  await ensureTabAwakeAndScriptable(tabId, check);
  const sel = String(selector || 'input[type="file"]');
  const idx = Math.max(0, Number(index) || 0);
  // Resolve the index once: MAIN cannot see closed siblings and would
  // otherwise send files to the wrong element for a mixed open/closed query.
  const dest = await runInTab(tabId, "pageResolveTarget", [sel, idx, true], "ISOLATED", { check, action: "set_files" });
  if (!dest?.ok) return dest;
  const fileList = Array.isArray(files) ? files.map(String) : [String(files)];
  check();
  const dbgOut = await TabDebuggerManager.withTabDebugger(
    tabId,
    async ({ target }) => {
      try {
        check();
        await sendFileCommand(target, "DOM.enable");
        await sendFileCommand(target, "DOM.getDocument", { depth: 0 });
        let objId;
        if (dest.closed) {
          objId = await locateIsolatedFileInput(tabId, target, dest.selector, 0, check);
        } else {
          const locateExpr = `(${windowsGuiDOM.toString()})("helpers").queryAll(${JSON.stringify(dest.selector)})[0] || null`;
          const evalRes = await sendFileCommand(target, "Runtime.evaluate", {
            expression: locateExpr,
            returnByValue: false,
          });
          objId = !evalRes?.exceptionDetails && evalRes?.result?.objectId;
        }
        if (!objId) {
          return {
            ok: false,
            bridge: "extension",
            tab_id: String(tabId),
            selector: sel,
            error: `No file input matched selector '${sel}' at index ${idx}.`,
          };
        }
        const desc = await sendFileCommand(target, "DOM.describeNode", { objectId: objId });
        const backendNodeId = desc && desc.node && desc.node.backendNodeId;
        if (!backendNodeId) {
          return { ok: false, bridge: "extension", tab_id: String(tabId), error: "Could not resolve backendNodeId for file input." };
        }
        check();
        await sendFileCommand(target, "DOM.setFileInputFiles", {
          backendNodeId,
          files: fileList,
        });
        // Read back attached files from DOM to verify upload binding
        let verified = [];
        try {
          const checkRes = await sendFileCommand(target, "Runtime.callFunctionOn", {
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

function frameResult({ frameId, result }) {
  const value = result || { ok: false, error_code: "PAGE_NAVIGATED", error: "Frame context was destroyed." };
  value.frame_id = frameId;
  if (frameId) {
    for (const key of ["nodes","fields","buttons","elements","matches"]) {
      for (const item of value[key] || []) {
        if (/^@e\d+$/.test(item.ref)) item.ref = "@f" + frameId + ":" + item.ref.slice(1);
      }
    }
  }
  return value;
}

const frameWaiters = new Map();
async function runPageCommand(tabId, action, params, check = () => {}) {
  const p = { ...params };
  const match = /^@f(\d+):(e\d+)$/.exec(p.selector);
  if (match) {
    p.frame_id = Number(match[1]);
    p.selector = "@" + match[2];
    p.all_frames = false;
  }
  const waiting = action === "wait_for";
  if (action === "click" && !p.all_frames) {
    return executeClickWithUserGesture(tabId, "pageClickSelector", [p.selector, p.index || 0], action, p.frame_id, check);
  }
  const all = !!p.all_frames;
  if (all && !["extract_tables","snapshot_page","snapshot_form","query_selector","get_text","wait_for"].includes(action)) {
    return { ok: false, error: "Cannot write to all frames at once." };
  }
  const collecting = action === "scroll_collect";
  const cap = waiting || collecting ? Math.min(30000, Math.max(1, p.timeout_ms || 15000)) + 1000 : 15000;
  const opts = { action, check, frameResults: true, frameId: p.frame_id, allFrames: all, maxWaitMs: cap,
    checkDialogAfterMs: waiting ? Math.min(2200, cap - 1000) : 2200 };
  let early;
  if (waiting && all) {
    p.notifyWait = true;
    p.observeFrames = true;
    p.positiveWait = !!(!p.text_gone || p.text || p.selector || p.url_contains);
    // executeScript(allFrames) otherwise waits for the slowest frame even
    // after another frame has already observed the requested mutation.
    p.waitId = crypto.randomUUID();
    early = new Promise(resolve => frameWaiters.set(p.waitId, {tabId, resolve}));
  }
  let watch;
  if (collecting) {
    p.collectionId = crypto.randomUUID();
    watch = setInterval(() => {
      try { check(); } catch {
        clearInterval(watch);
        const target = p.frame_id != null ? {tabId, frameIds:[Number(p.frame_id)]} : {tabId};
        chrome.scripting.executeScript({target, world:"ISOLATED",
          func:id => globalThis[Symbol.for("windows-gui.collect.cancel")]?.get(id)?.(),
          args:[p.collectionId]}).catch(() => {});
      }
    }, 80);
  }
  try {
    const run = runInTab(tabId, "pageCommand", [action, p], "ISOLATED", opts);
    const results = early ? await Promise.race([early, run]) : await run;
    if (!Array.isArray(results)) return results || {ok:false, error_code:"PAGE_NAVIGATED"};
    const frames = results.map(frameResult).sort((a,b) => a.frame_id - b.frame_id);
    if (!all) return frames[0];
    if (waiting) {
      if (p.positiveWait) return frames.find(f => f.matched) || frames.find(f => !f.ok) || frames[0];
      return frames.find(f => !f.ok) || frames.find(f => !f.matched) || frames[0];
    }
    return { ok: frames.some(f => f.ok), frame_count: frames.length, frames };
  } catch (error) {
    const message = String(error?.message || error);
    return { ok:false, error:message, error_code: isNavDestroyedMessage(message) ? "PAGE_NAVIGATED" : "FRAME_UNAVAILABLE" };
  } finally {
    if (watch != null) clearInterval(watch);
    if (p.waitId) {
      frameWaiters.delete(p.waitId);
      chrome.scripting.executeScript({ target:{tabId,allFrames:true}, world:"ISOLATED",
        func: id => globalThis[Symbol.for("windows-gui.waiters")]?.get(id)?.(), args:[p.waitId] }).catch(() => {});
    }
  }
}

async function executeCommand(cmd, check = () => {}) {
  const action = String(cmd.action || "");
  const p = cmd.params || {};
  try {
    check();
    if (action === "release_wake") {
      if (p.tab_id == null && !p.tab_url && !p.tab_title) return await releaseWakeTab(null);
      if (p.tab_id != null && !/^[1-9]\d*$/.test(String(p.tab_id))) throw new Error("Invalid browser tab id.");
      const tid = await resolveTabId(p);
      check();
      return await releaseWakeTab(tid);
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
            check();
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
      const started = Date.now();
      const budget = Math.min(30000, Math.max(1, Number(p.timeout_ms ?? 15000) || 1));
      const remaining = () => Math.max(0, started + budget - Date.now());
      const tid = await resolveTabId(p);
      const targetUrl = String(p.url || "");
      const force = Boolean(p.force);
      const raw = String(p.wait_until || "").trim().toLowerCase();
      const waitUntil = ["none","domcontentloaded","load"].includes(raw) ? raw :
        p.wait_load === false ? "none" : "load";
      let sent = false, readyState = null;
      const timeout = () => ({
        ok:false, bridge:"extension", tab_id:String(tid), error_code:"NAVIGATION_TIMEOUT",
        timed_out:true, wait_until:waitUntil, ready_state:readyState, do_not_retry:sent,
        error:`Navigation timed out after ${budget}ms (wait_until=${waitUntil}).`,
        requested_url:targetUrl, elapsed_ms:Date.now()-started,
      });
      const beforeTab = await raceWithTimeout(chrome.tabs.get(tid), remaining(), null);
      if (!beforeTab || !remaining()) return timeout();
      const prevUrl = String(beforeTab.url || "");
      const probe = async () => {
        try {
          const results = await raceWithTimeout(chrome.scripting.executeScript({
            target:{tabId:tid}, world:"ISOLATED", injectImmediately:true,
            func:() => ({ready:document.readyState, url:location.href, title:document.title,
              dom:performance.getEntriesByType("navigation")[0]?.domContentLoadedEventEnd > 0}),
          }), Math.min(350, remaining()), null);
          return results?.[0];
        } catch { return null; }
      };
      // A redirect may land back at the original URL. Distinguish it from a
      // complete old document while waiting for the first response headers.
      const fragment = targetUrl === prevUrl && targetUrl.includes("#");
      const oldId = waitUntil !== "none" && !fragment ? (await probe())?.documentId : null;
      if (!remaining()) return timeout();
      const dismiss = async () => {
        const guard = () => {
          check();
          if (!remaining()) throw new Error("Navigation budget elapsed.");
        };
        const left = remaining();
        if (!left) return null;
        try {
          return await raceWithTimeout(dismissOnce(tid, true, null, Math.min(1800, left), guard), left, null);
        } catch (err) {
          if (!remaining()) return null;
          throw err;
        }
      };
      if (force) {
        const stall = Symbol("disarm_stall");
        check();
        try {
          const res = await raceWithTimeout(chrome.scripting.executeScript({
            target:{tabId:tid}, world:"MAIN", injectImmediately:true,
            func:pageDisarmBeforeUnload, args:[Math.min(started + budget, Date.now() + 1200)],
          }), Math.min(1200, remaining()), stall);
          if (res === stall && !await dismiss()) return timeout();
        } catch {}
      }

      if (!remaining()) return timeout();
      check();
      sent = true;
      const pending = waitUntil === "none";
      let finalTab = await raceWithTimeout(chrome.tabs.update(tid, {url:targetUrl}),
        Math.min(pending ? 180 : 2500, remaining()), null);
      if (!pending) {
        let dialogChecked = false, loadingSeen = !!finalTab?.pendingUrl || finalTab?.status === "loading";
        while (remaining()) {
          check();
          const cur = await raceWithTimeout(chrome.tabs.get(tid), remaining(), null);
          if (!cur || !remaining()) return timeout();
          const changed = cur.url && cur.url !== prevUrl;
          if (cur.pendingUrl || cur.status === "loading") loadingSeen = true;
          if (!cur.pendingUrl && (changed || oldId || fragment || loadingSeen)) {
            // The document can change between tabs.get and executeScript.
            // Never combine the old title/readiness with a new document ID.
            const same = !changed && !fragment;
            const doc = (same || (waitUntil === "domcontentloaded" && cur.status !== "complete"))
              ? await probe() : null;
            if (!remaining()) return timeout();
            const info = doc?.result;
            const current = !same || (oldId ? doc?.documentId && doc.documentId !== oldId :
              loadingSeen && cur.status === "complete");
            if (current && info && info.url === cur.url) dialogChecked = true;
            const ready = info?.ready ?? cur.status;
            if (current && (!info || info.url === cur.url) &&
                (ready === "complete" || (waitUntil === "domcontentloaded" && info?.dom))) {
              readyState = ready;
              finalTab = info || cur;
              break;
            }
          }
          // A stalled tabs.update or pendingUrl alone cannot diagnose a dialog.
          if (!dialogChecked && !changed && Date.now() - started >= 1800 && remaining() > 950) {
            dialogChecked = true;
            const blocked = await raceWithTimeout(isTabBlockedByDialog(tid, 900), remaining(), false);
            if (!remaining()) return timeout();
            if (blocked) {
              if (!force) return makeDialogBlockedError(tid, "navigate");
              const result = await dismiss();
              if (!result || !remaining()) return timeout();
              if (!result.ok) return makeDialogBlockedError(tid, "navigate");
            }
          }
          await sleepMs(Math.min(80, remaining()));
        }
        if (!readyState) return timeout();
      }
      const ph = (pending && !p.wake) || !remaining() ? null :
        await raceWithTimeout(probeTabHidden(tid, 500), Math.min(pending ? 140 : 550, remaining()), null);
      const navOut = {
        ok:true, bridge:"extension", tab_id:String(tid),
        url:pending ? targetUrl : finalTab.url, title:pending ? "" : finalTab.title,
        wait_until:waitUntil, ready_state:readyState, tab_hidden:ph ? Boolean(ph.hidden) : null, forced:force,
        ...(pending ? {pending:true} : {}),
      };
      if (p.wake && !ph) {
        navOut.auto_woken = false;
        navOut.wake_skipped = "visibility_unavailable";
      }
      if (ph?.hidden && ph.text_len >= 0 && ph.text_len < 40) {
        navOut.hint = "tab_occluded_throttled";
        if (p.wake) {
          const wakeCheck = () => {
            check(tid);
            if (!remaining()) throw new Error("Wake budget elapsed.");
          };
          let wRes = null;
          try {
            if (remaining() >= 300) wRes = await raceWithTimeout(
              wakeTabViaDebugger(tid, p.wake_ttl_ms || p.timeout_ms || 15000, wakeCheck), remaining(), null);
          } catch (err) {
            check();
            if (/released/i.test(String(err))) navOut.wake_skipped = "released";
            else if (remaining()) throw err;
          }
          navOut.auto_woken = Boolean(wRes?.ok);
          if (!wRes) navOut.wake_skipped ??= "time_budget";
          if (wRes?.ok) {
            const after = remaining() ? await raceWithTimeout(probeTabHidden(tid, 500), remaining(), null) : null;
            navOut.tab_hidden = Boolean((after || wRes).hidden ?? wRes.tab_hidden);
            if (!navOut.tab_hidden) delete navOut.hint;
          }
        }
      }
      navOut.elapsed_ms = Date.now() - started;
      if (TabDebuggerManager.isWakeActive(tid)) {
        TabDebuggerManager.touchWake(tid);
      }
      return navOut;
    }

    const tid = await resolveTabId(p);
    check();

    if (p.return_diff && diffActions.has(action)) return await executeWithDiff(tid, action, p, check);
    return await executeTabCommand(tid, action, p, check);
  } catch (err) {
    return { ok: false, bridge: "extension", error: String(err && err.message ? err.message : err) };
  }
}

const diffActions = new Set(["click", "click_text", "fill", "select_option", "set_date"]);

async function executeWithDiff(tid, action, p, check) {
  const frame = /^@f(\d+):e\d+$/.exec(p.selector || "");
  const frameId = frame ? Number(frame[1]) : p.frame_id;
  const probe = async () => {
    try {
      const res = await runInTab(tid, "pageFingerprint", [], "ISOLATED",
        {action, check, frameId, maxWaitMs:2400});
      return res?.ok ? res.fingerprint : null;
    } catch { return null; }
  };
  const before = await probe();
  check();
  const result = await executeTabCommand(tid, action, p, check);
  if (!result?.ok) return result;
  if (before) {
    await sleepMs(120);
    const after = await probe();
    if (after) {
      const added = (values, old) => values.filter(value => !old.includes(value));
      const fallback = added(after.fallback || [], before.descriptions || []);
      const errors = Array.from(new Set([...after.errors, ...fallback]));
      return {...result, diff:{
        url_changed:before.url !== after.url,
        new_dialogs:added(after.dialogs, before.dialogs).length,
        closed_dialogs:added(before.dialogs, after.dialogs).length,
        validation_errors_added:added(errors, before.errors),
        toasts:added(after.toasts, before.toasts)
      }};
    }
  }
  return {...result, diff:null, diff_error:"Observation unavailable. Check the tab without repeating the action."};
}

async function executeTabCommand(tid, action, p, check) {
  try {
    if (action === "extract_tables" || action === "scroll_collect" ||
        action === "snapshot_page" || action === "wait_for" || p.all_frames ||
        p.frame_id != null || /^@(?:f\d+:)?e\d+$/.test(p.selector)) {
      const value = await runPageCommand(tid, action, p, check);
      return { ...value, tab_id: String(tid), bridge: "extension" };
    }
    if (action === "wake_tab") {
      return await wakeTabViaDebugger(tid, p.timeout_ms || 15000, check);
    }
    if (TabDebuggerManager.isWakeActive(tid)) {
      TabDebuggerManager.touchWake(tid);
    }

    if (action === "dismiss_dialog") {
      return await dismissOnce(tid, p.accept !== false, p.prompt_text ?? null, 1800, check);
    }
    if (action === "probe_blocked") {
      const blocked = await isTabBlockedByDialog(tid, Math.max(300, Math.min(2000, Number(p.timeout_ms) || 800)));
      const tab = await chrome.tabs.get(tid);
      return { ok: true, bridge: "extension", tab_id: String(tid), active: Boolean(tab.active), blocked };
    }
    if (action === "probe_hidden") {
      const ph = await probeTabHidden(tid, Math.max(150, Math.min(1500, Number(p.timeout_ms) || 350)));
      return { ok: true, bridge: "extension", tab_id: String(tid), tab_hidden: Boolean(ph.hidden) };
    }
    if (action === "set_files") {
      return await setFilesViaDebugger(tid, p.selector || 'input[type="file"]', p.file_paths || [], Number(p.index) || 0, check);
    }
    if (action === "query_selector") {
      return await runInTab(tid, "pageQuerySelector", [String(p.selector), Number(p.limit) || 30], "ISOLATED", { action, check });
    }
    if (action === "click") {
      return await executeClickWithUserGesture(tid, "pageClickSelector", [String(p.selector), Number(p.index) || 0], action, null, check);
    }
    if (action === "click_text") {
      return await executeClickWithUserGesture(
        tid,
        "pageClickText",
        [String(p.text || ""), Boolean(p.exact), Number(p.index) || 0, p.selector || ""],
        action, null, check
      );
    }
    if (action === "select_option") {
      return await executeSelectOption(tid, p, check);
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
      const index = Math.max(0, Number(p.index) || 0);
      const dest = p.selector
        ? await runInTab(tid, "pageResolveTarget", [p.selector, index, false], "ISOLATED", { action, check })
        : await runInTab(tid, "pageSetDate", ["", p.label || "", values, index, false, true], "ISOLATED", { action, check });
      if (!dest?.ok) return dest;
      // Use MAIN for React private handlers only after resolving identity.
      const dateArgs = [dest.selector, p.label || "", values, 0, p.press_enter !== false];
      return await runInTab(tid, "pageSetDate", dateArgs, dest.closed ? "ISOLATED" : "MAIN", { action, check });
    }
    if (action === "fill") {
      const blurMode = p.blur === undefined ? null : p.blur;
      return await runInTab(
        tid,
        "pageFillSelector",
        [
          String(p.selector),
          String(p.text ?? ""),
          p.clear !== false,
          Boolean(p.press_enter),
          Number(p.index) || 0,
          blurMode,
        ],
        "ISOLATED",
        { action, check }
      );
    }
    if (action === "snapshot_form") {
      return await runInTab(tid, "pageSnapshotForm", [p.selector || "", Number(p.limit) || 80], "ISOLATED", { action, check });
    }
    if (action === "wait_for_probe") {
      return await runInTab(
        tid,
        "pageWaitForProbe",
        [p.selector || "", p.text || "", p.text_gone || "", p.url_contains || ""],
        "ISOLATED",
        { check, action: "wait_for", maxWaitMs: 3500, checkDialogAfterMs: 1800 }
      );
    }
    if (action === "get_text") {
      return await runInTab(
        tid,
        "pageGetText",
        [p.selector || "", p.include_links !== false, Number(p.max_chars) || 30000],
        "ISOLATED",
        { action, check }
      );
    }
    if (action === "network_entries" || action === "console_logs") {
      return await diagnosticsForTab(tid, action, Number(p.limit) || 30, check);
    }
    if (action === "eval_js") {
      return await runEvalJsWithNavGuard(tid, String(p.expression), p.await_promise !== false, Number(p.timeout_ms) || 12000, check);
    }
    return { ok: false, error: `Unsupported extension action: ${action}` };
  } catch (err) {
    return { ok: false, bridge: "extension", error: String(err && err.message ? err.message : err) };
  }
}

const writes = new Map();
const concurrentActions = new Set(["probe_blocked", "dismiss_dialog", "probe_hidden"]);
const readActions = new Set(["extract_tables", "snapshot_page", "get_text", "snapshot_form", "query_selector",
                            "console_logs", "network_entries", "wait_for"]);
let activeConnection = null;
let tabUpdateTimer = null;

function clientIdentity(clientId) {
  return {client_id:clientId, browser:navigator.userAgent.includes("Edg/") ? "Edge" : "Chrome"};
}

let routingTail = Promise.resolve();

// Bound the whole job, not just individual Chrome APIs. A promise may never
// settle after a tab is discarded. Invalidating its guard before releasing the
// queue also prevents late callbacks from resuming a cancelled command.
const pendingCommands = new Set();

function cancelDisconnectedCommands() {
  for (const job of pendingCommands) {
    if (!job.live()) job.cancel();
  }
}

async function dispatchCommand(command, current) {
  const operation = command.params?.operation_id;
  if (command.action === "_cancel_browser_command") {
    let cancelled = false;
    if (current() && /^[0-9a-f]{32}$/.test(operation || "")) {
      for (const job of pendingCommands) {
        if (job.operation === operation) { job.cancel(); cancelled = true; }
      }
    }
    return {ok:true, cancelled};
  }
  const now = Date.now();
  const deadline = Math.min(now + 35000, Number(command.expires_at) || now + 35000);
  let closed = false, timer;
  const live = () => !closed && current() && Date.now() < deadline;
  const expired = {ok:false, error_code:"EXTENSION_TIMEOUT", error:"Command cancelled or expired. Verify the tab before retrying."};
  if (!live()) return expired;
  let cancel;
  const stopped = new Promise(resolve => {
    cancel = () => { closed = true; resolve(expired); };
    timer = setTimeout(cancel, Math.max(0, deadline - now));
  });
  const job = {live, cancel, operation, released:new Set()};
  pendingCommands.add(job);
  try {
    return await Promise.race([routeCommand(command, live, stopped, job), stopped]);
  } finally {
    closed = true;
    clearTimeout(timer);
    pendingCommands.delete(job);
  }
}

function routeCommand(command, live, stopped, ticket) {
  const action = command.action;
  const params = {...(command.params || {})};
  delete params.operation_id;
  function check(wakeTid) {
    if (!live()) throw new Error("Command cancelled or expired before delivery.");
    if (wakeTid != null && (ticket.released.has(null) || ticket.released.has(wakeTid))) {
      throw new Error("Wake request was released before execution.");
    }
  }
  if (action === "release_wake") {
    // Include implicit targets still resolving and navigations that might
    // request auto-wake much later. Do not cancel subsequently received work.
    const earlier = Array.from(pendingCommands);
    return (async () => {
      if (params.tab_id != null && !/^[1-9]\d*$/.test(String(params.tab_id))) throw new Error("Invalid browser tab id.");
      const tid = params.tab_id != null || params.tab_url || params.tab_title ? await resolveTabId(params) : null;
      check();
      for (const old of earlier) old.released.add(tid);
      return globalThis.executeCommand({...command, params:{...params, tab_id:tid}}, check);
    })();
  }
  if (!live()) return Promise.resolve({ok:false, error_code:"EXTENSION_TIMEOUT", error:"Command expired before execution."});
  if (["list_tabs", "discover", "new_tab"].includes(action) || concurrentActions.has(action)) {
    return globalThis.executeCommand(command, check);
  }
  // Serialize only resolution and insertion. Never await a page action in the
  // routing chain: a slow navigation must not block a different tab.
  const scheduled = routingTail.then(async () => {
    check();
    const tid = await Promise.race([resolveTabId(params), stopped]);
    check();
    params.tab_id = String(tid);
    const write = !readActions.has(action);
    const previous = writes.get(tid) || Promise.resolve();
    const job = previous.catch(() => {}).then(async () => {
      try {
        if (!live()) return {ok:false, error_code:"EXTENSION_TIMEOUT", error:"Command cancelled."};
        if (write && tabLoads.has(tid)) {
          await Promise.race([tabLoads.get(tid).promise, stopped]);
          check();
        }
        const result = await Promise.race([globalThis.executeCommand({...command, params}, check), stopped]);
        return {tab_id:String(tid), ...result};
      } finally {
        if (write && writes.get(tid) === job) writes.delete(tid);
      }
    });
    if (write) writes.set(tid, job);
    return {job};
  });
  routingTail = scheduled.then(() => {}, () => {});
  return scheduled.then(({job}) => job);
}

function runWebSocket(cfg, myGen, info) {
  return new Promise(resolve => {
    let ws;
    try { ws = new WebSocket(cfg.baseUrl.replace(/^http:/, "ws:") + "/ext/ws"); }
    catch { resolve(false); return; }
    let ready = false, closed = false, timer = null, lastAck = Date.now();
    const handshake = setTimeout(finish, 4000);
    const current = () => !closed && myGen === pollGeneration && ws.readyState === 1;
    function finish() {
      if (closed) return;
      closed = true;
      cancelDisconnectedCommands();
      clearTimeout(handshake);
      if (timer !== null) clearInterval(timer);
      if (activeConnection?.ws === ws) {
        activeConnection = null;
        clearTimeout(tabUpdateTimer);
      }
      try { ws.close(); } catch {}
      resolve(ready);
    }
    function send(packet) {
      if (!current()) return;
      try { ws.send(JSON.stringify(packet)); } catch { finish(); }
    }
    async function heartbeat() {
      if (!ready || !current()) return;
      if (Date.now() - lastAck > 45000) { finish(); return; }
      const tabs = await optionalTabSnapshot();
      send({type:"heartbeat", tabs});
    }
    activeConnection = {ws, finish, heartbeat};
    ws.onopen = () => send({type:"hello", authorization:"Bearer " + cfg.token, client_info:info});
    ws.onerror = finish;
    ws.onclose = finish;
    ws.onmessage = event => {
      if (!current()) return;
      let packet;
      try { packet = JSON.parse(event.data); } catch { finish(); return; }
      if (packet?.type === "ready" && !ready) {
        ready = true;
        clearTimeout(handshake);
        lastAck = Date.now();
        lastConnected = true;
        lastError = "";
        updateBadge(true, true);
        timer = setInterval(heartbeat, 20000);
        return;
      }
      if (packet?.type === "pong") { lastAck = Date.now(); return; }
      if (!ready || packet?.type !== "command" || !packet.req_id || packet.command?.id !== packet.req_id) {
        finish();
        return;
      }
      dispatchCommand(packet.command, current).then(async result => {
        if (!current()) return;
        const tabs = await optionalTabSnapshot();
        send({type:"reply", req_id:packet.req_id, result, tabs});
      }).catch(err => {
        send({type:"reply", req_id:packet.req_id, result:{ok:false,error:String(err?.message || err)}});
      });
    };
  });
}

function scheduleTabUpdate() {
  if (!activeConnection) return;
  clearTimeout(tabUpdateTimer);
  tabUpdateTimer = setTimeout(() => activeConnection?.heartbeat(), 150);
}
for (const event of [chrome.tabs.onCreated, chrome.tabs.onRemoved, chrome.tabs.onActivated, chrome.tabs.onUpdated]) {
  event?.addListener(scheduleTabUpdate);
}

async function reconnectDelay(attempt) {
  const delay = [500, 1000, 2000, 5000][Math.min(attempt, 3)];
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  pollAbortController = ctrl;
  await sleepMs(delay, ctrl?.signal);
  if (pollAbortController === ctrl) pollAbortController = null;
}

async function pollLoop() {
  if (polling) return;
  const myGen = pollGeneration;
  let wsAfter = 0, failures = 0;
  const replying = new Set();
  polling = true;
  try {
    while (myGen === pollGeneration) {
      const cfg = await getConfig();
      if (myGen !== pollGeneration) break;
      if (!cfg.enabled) {
        await syncDiagnostics(false).catch(() => {});
        if (myGen !== pollGeneration) break;
        lastConnected = false;
        lastError = "";
        updateBadge(false, false);
        break;
      }
      if (!cfg.token) {
        syncDiagnostics(false).catch(() => {});
        lastConnected = false;
        lastError = "Missing Bearer token (copy from http_token.txt).";
        updateBadge(false, true);
        break;
      }
      if (!isAllowedLoopback(cfg.baseUrl)) {
        syncDiagnostics(false).catch(() => {});
        lastConnected = false;
        lastError = "Only loopback http://127.0.0.1:<port> is permitted.";
        updateBadge(false, true);
        break;
      }
      if (!lastConnected) syncDiagnostics(true).catch(() => {});
      // A successful WS upgrade invalidates the outstanding poll waiters.
      if (!replying.size && typeof WebSocket === "function" && Date.now() >= wsAfter) {
        const [tabs, clientId] = await Promise.all([optionalTabSnapshot(), ensureClientId()]);
        if (myGen !== pollGeneration) break;
        const started = Date.now();
        const opened = await runWebSocket(cfg, myGen, {...clientIdentity(clientId), extension_version:EXT_VERSION, tabs});
        if (myGen !== pollGeneration) break;
        if (opened) {
          lastConnected = false;
          updateBadge(false, true, true);
          if (Date.now() - started >= 20000) failures = 0;
          await reconnectDelay(failures++);
          continue;
        }
        wsAfter = Date.now() + 30000;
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
        const tabs = await optionalTabSnapshot();
        if (myGen !== pollGeneration) break;
        const clientId = await ensureClientId();
        if (myGen !== pollGeneration) break;
        const fetchOpts = {
          method: "POST", redirect:"error",
          headers: {
            "Authorization": `Bearer ${cfg.token}`,
            "Content-Type": "application/json",
          },
          body: JSON.stringify({
            wait_ms: waitMs,
            client_info: {
              client_id: clientId,
              browser: navigator.userAgent.includes("Edg/") ? "Edge" : "Chrome",
              transport: "poll",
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
        if (data.superseded) throw new Error("Connection superseded.");
        failures = 0;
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
          // Keep polling through any commands queued behind a collection:
          // a snapshot waiting on that same tab must not block Esc delivery.
          const interruptible = replying.size || !!data.command.params?.operation_id;
          const reply = async () => {
            const result = await dispatchCommand(data.command, () => myGen === pollGeneration)
              .catch(err => ({ok:false,error:String(err?.message || err)}));
            if (myGen !== pollGeneration) return;
            const freshTabs = await optionalTabSnapshot();
            if (myGen !== pollGeneration) return;
            const replyCtrl = typeof AbortController === "function" ? new AbortController() : null;
            if (replyCtrl) replyControllers.add(replyCtrl);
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
                redirect:"error",
                body: JSON.stringify({ id: data.command.id, result, tabs: freshTabs, client_info:clientIdentity(clientId) }),
              };
              if (replyCtrl) replyOpts.signal = replyCtrl.signal;
              await fetch(`${cfg.baseUrl}/ext/reply`, replyOpts);
            } finally {
              if (replyTimer !== null) clearTimeout(replyTimer);
              replyControllers.delete(replyCtrl);
            }
          };
          if (interruptible) {
            const pending = reply().catch(() => {}).finally(() => replying.delete(pending));
            replying.add(pending);
            if (replying.size >= 64) await Promise.race(replying);
          } else await reply();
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
        wsAfter = 0;
        await reconnectDelay(failures++);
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
  if (msg?.type === "wgui_frame_match") {
    const w = frameWaiters.get(msg.waitId);
    if (w && w.tabId === _sender.tab?.id && (msg.result?.matched || msg.result?.error_code === "PAGE_NAVIGATED")) {
      w.resolve([{ frameId:_sender.frameId, result:msg.result }]);
    }
    sendResponse({});
    return false;
  }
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
      // Invalidate in-flight and queued work before waiting for tab cleanup.
      stopPollLoop();
      const saveGen = pollGeneration;
      const synced = await syncDiagnostics(Boolean(next.enabled && next.token)).catch(() => false);
      if (saveGen !== pollGeneration) {
        sendResponse({ok:false, error:"Configuration superseded."});
        return;
      }
      if (!next.enabled) {
        const disableGen = pollGeneration;
        lastConnected = false;
        lastError = "";
        updateBadge(false, false);
        await releaseWakeTab(null).catch(() => {});
        const discToken = prevCfg.token || next.token;
        const discBaseUrl = isAllowedLoopback(prevCfg.baseUrl) ? prevCfg.baseUrl : next.baseUrl;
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
              headers: { "Authorization": `Bearer ${discToken}`, "Content-Type":"application/json" },
              redirect:"error", body:JSON.stringify({...clientIdentity(await ensureClientId()), transport:"poll"}),
            };
            if (discCtrl) discOpts.signal = discCtrl.signal;
            await fetch(`${discBaseUrl}/ext/disconnect`, discOpts);
          } catch {}
          finally {
            if (discTimer !== null) clearTimeout(discTimer);
          }
        }
      } else if (!next.token) {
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
      if (!synced) {
        sendResponse({ok:false, error:next.enabled && next.token ?
          "Settings saved, but diagnostic registration failed. Retry after checking extension access." :
          "Settings saved. Some tabs still need diagnostic cleanup. Retry or reload those tabs."});
        return;
      }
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
          redirect:"error",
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

// Keep the service-worker command API available in its own execution context.
// No worker state, credentials or extension functions are exported into pages.
Object.assign(globalThis, {executeCommand, stopPollLoop, pollLoop, runEvalJsWithNavGuard,
  dispatchTrustedMouseClickViaDebugger, dispatchTrustedEscapeViaDebugger, TabDebuggerManager, EXT_VERSION});
  })();
}
})();
