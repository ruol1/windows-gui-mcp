// Windows GUI MCP Optional Chrome/Edge Manifest V3 Browser Bridge
// Loopback-only (127.0.0.1) long-poll client authenticated with local Bearer token.

const EXT_VERSION = "2.5.0";
const DEFAULT_BASE_URL = "http://127.0.0.1:18765";
const KEEPALIVE_ALARM = "wgui-bridge-keepalive";

let polling = false;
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

function updateBadge(connected, enabled) {
  if (!enabled) {
    chrome.action.setBadgeText({ text: "" });
    return;
  }
  chrome.action.setBadgeText({ text: connected ? "ON" : "!" });
  chrome.action.setBadgeBackgroundColor({ color: connected ? "#059669" : "#DC2626" });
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
  const active = tabs.find((t) => t.active && String(t.url || "").startsWith("http")) || tabs.find((t) => t.active) || tabs[0];
  if (!active || !active.id) {
    throw new Error("No matching browser tab found.");
  }
  return active.id;
}

async function runInTab(tabId, func, args = [], world = "ISOLATED") {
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
      await new Promise((r) => setTimeout(r, 150));
      tabInfo = await chrome.tabs.get(tabId);
      if (tabInfo && !tabInfo.discarded && tabInfo.status === "complete") break;
    }
  }
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    world,
    func,
    args,
  });
  if (!results || !results.length) {
    throw new Error("Script execution returned no result.");
  }
  return results[0].result;
}

// In-page helper functions executed inside target tab (auto-pierces open Shadow DOM)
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
        value: typeof el.value === "string" ? el.value.slice(0, 120) : null,
        href: el.getAttribute("href") || null,
        bounds: { x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height) },
      };
    }),
  };
}

function pageClickSelector(selector, index) {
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
  try { el.focus(); } catch {}
  el.click();
  return { ok: true, clicked: true, tag: (el.tagName || "").toLowerCase(), text: String(el.innerText || "").trim().slice(0, 100) };
}

function pageFillSelector(selector, text, clear, pressEnter, index) {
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
  el.focus();
  if (el.isContentEditable) {
    el.textContent = clear ? String(text) : String(el.textContent || "") + String(text);
  } else {
    const nextVal = clear ? String(text) : String(el.value || "") + String(text);
    const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
    if (setter) setter.call(el, nextVal);
    else el.value = nextVal;
  }
  el.dispatchEvent(new Event("input", { bubbles: true }));
  el.dispatchEvent(new Event("change", { bubbles: true }));
  if (pressEnter) {
    el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
    el.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
    if (el.form && typeof el.form.requestSubmit === "function") {
      try { el.form.requestSubmit(); } catch {}
    }
  }
  return { ok: true, filled: true, tag: (el.tagName || "").toLowerCase() };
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
  const out = {
    ok: true,
    title: document.title || "",
    url: location.href,
    text,
    truncated,
    total_chars: raw.length,
  };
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
    name: String(e.name || "").split("?")[0],
    initiatorType: e.initiatorType || "",
    duration_ms: Math.round((e.duration || 0) * 10) / 10,
    transferSize: e.transferSize || 0,
  }));
  return { ok: true, count: entries.length, entries };
}

function pageEvalJs(expression) {
  try {
    const fn = new Function(`return (${expression});`);
    const val = fn();
    return { ok: true, value: val === undefined ? null : JSON.parse(JSON.stringify(val)) };
  } catch (err) {
    return { ok: false, error: String(err && err.message ? err.message : err) };
  }
}

async function executeCommand(cmd) {
  const action = String(cmd.action || "");
  const p = cmd.params || {};
  try {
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
      const tab = await chrome.tabs.update(tid, { active: true });
      if (tab && tab.windowId) {
        try { await chrome.windows.update(tab.windowId, { focused: true }); } catch {}
      }
      return { ok: true, bridge: "extension", tab_id: String(tid), activated: true };
    }
    if (action === "close_tab") {
      const tid = Number(p.tab_id);
      await chrome.tabs.remove(tid);
      return { ok: true, bridge: "extension", tab_id: String(tid), closed: true };
    }
    if (action === "navigate") {
      const tid = await resolveTabId(p);
      await chrome.tabs.update(tid, { url: String(p.url) });
      if (p.wait_load !== false) {
        const deadline = Date.now() + Math.min(15000, Number(p.timeout_ms) || 10000);
        while (Date.now() < deadline) {
          const cur = await chrome.tabs.get(tid);
          if (cur.status === "complete") break;
          await new Promise((r) => setTimeout(r, 150));
        }
      }
      const finalTab = await chrome.tabs.get(tid);
      return { ok: true, bridge: "extension", tab_id: String(tid), url: finalTab.url, title: finalTab.title };
    }
    const tid = await resolveTabId(p);
    if (action === "query_selector") {
      return await runInTab(tid, pageQuerySelector, [String(p.selector), Number(p.limit) || 20]);
    }
    if (action === "click") {
      return await runInTab(tid, pageClickSelector, [String(p.selector), Number(p.index) || 0]);
    }
    if (action === "fill") {
      return await runInTab(tid, pageFillSelector, [
        String(p.selector),
        String(p.text ?? ""),
        p.clear !== false,
        Boolean(p.press_enter),
        Number(p.index) || 0,
      ]);
    }
    if (action === "get_text") {
      return await runInTab(tid, pageGetText, [p.selector || "", p.include_links !== false, Number(p.max_chars) || 30000]);
    }
    if (action === "network_entries") {
      return await runInTab(tid, pageNetworkEntries, [Number(p.limit) || 30]);
    }
    if (action === "eval_js") {
      return await runInTab(tid, pageEvalJs, [String(p.expression)], "MAIN");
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
  polling = true;
  try {
    while (true) {
      const cfg = await getConfig();
      if (!cfg.enabled || !cfg.token || !isAllowedLoopback(cfg.baseUrl)) {
        lastConnected = false;
        updateBadge(false, cfg.enabled);
        break;
      }
      try {
        const tabs = await listTabSummaries();
        const resp = await fetch(`${cfg.baseUrl}/ext/poll`, {
          method: "POST",
          headers: {
            "Authorization": `Bearer ${cfg.token}`,
            "Content-Type": "application/json",
          },
          body: JSON.stringify({
            wait_ms: 20000,
            client_info: {
              browser: navigator.userAgent.includes("Edg/") ? "Edge" : "Chrome",
              extension_version: EXT_VERSION,
              tabs,
            },
          }),
        });
        if (!resp.ok) {
          throw new Error(`HTTP ${resp.status}`);
        }
        const data = await resp.json();
        lastConnected = true;
        lastError = "";
        updateBadge(true, true);

        if (data && data.command && data.command.id) {
          const result = await executeCommand(data.command);
          const freshTabs = await listTabSummaries().catch(() => []);
          await fetch(`${cfg.baseUrl}/ext/reply`, {
            method: "POST",
            headers: {
              "Authorization": `Bearer ${cfg.token}`,
              "Content-Type": "application/json",
            },
            body: JSON.stringify({ id: data.command.id, result, tabs: freshTabs }),
          });
        }
      } catch (err) {
        lastConnected = false;
        lastError = String(err && err.message ? err.message : err);
        updateBadge(false, true);
        await new Promise((r) => setTimeout(r, 3000));
      }
    }
  } finally {
    polling = false;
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
  if (alarm.name === KEEPALIVE_ALARM) pollLoop();
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    if (msg && msg.type === "get_state") {
      const cfg = await getConfig();
      sendResponse({ ...cfg, connected: lastConnected, lastError });
      return;
    }
    if (msg && msg.type === "save_config") {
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
      if (!next.enabled && next.token) {
        try {
          await fetch(`${next.baseUrl}/ext/disconnect`, {
            method: "POST",
            headers: { "Authorization": `Bearer ${next.token}` },
          });
        } catch {}
        lastConnected = false;
        updateBadge(false, false);
      } else if (next.enabled) {
        chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 1 });
        pollLoop();
      }
      sendResponse({ ok: true });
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
