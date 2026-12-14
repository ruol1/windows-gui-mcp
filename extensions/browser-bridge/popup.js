const enabledEl = document.getElementById("enabled");
const baseUrlEl = document.getElementById("baseUrl");
const tokenEl = document.getElementById("token");
const dotEl = document.getElementById("dot");
const msgEl = document.getElementById("msg");

let pollTimer = null;
let uiEpoch = 0;

function clearPollTimer() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
}

function beginUiTransition() {
  uiEpoch += 1;
  clearPollTimer();
  return uiEpoch;
}

function renderStatus(connected, enabled, lastError, connecting = false) {
  if (connected) {
    dotEl.className = "dot on";
    msgEl.textContent = "Connected to local windows-gui MCP daemon.";
  } else if (!enabled) {
    dotEl.className = "dot";
    msgEl.textContent = "Optional bridge disabled (CDP / UIA / OCR fallback active).";
  } else if (lastError) {
    dotEl.className = "dot err";
    msgEl.textContent = `Disconnected: ${lastError}`;
  } else {
    dotEl.className = "dot pending";
    msgEl.textContent = connecting
      ? "Connecting to local windows-gui MCP daemon..."
      : "Starting local bridge connection...";
  }
}

function scheduleRefresh(retriesLeft, delayMs, epoch) {
  clearPollTimer();
  if (epoch !== uiEpoch) return;
  pollTimer = setTimeout(() => {
    pollTimer = null;
    refreshState(retriesLeft, epoch);
  }, delayMs);
}

function refreshState(retriesLeft = 0, epoch = uiEpoch) {
  if (epoch !== uiEpoch) return;
  chrome.runtime.sendMessage({ type: "get_state" }, (st) => {
    if (epoch !== uiEpoch || chrome.runtime.lastError || !st) return;
    renderStatus(st.connected, st.enabled, st.lastError, st.connecting);
    if (st.enabled && !st.connected && !st.lastError && retriesLeft > 0) {
      scheduleRefresh(retriesLeft - 1, 300, epoch);
    }
  });
}

window.addEventListener("unload", beginUiTransition);

const initEpoch = beginUiTransition();
chrome.runtime.sendMessage({ type: "get_state" }, (st) => {
  if (initEpoch !== uiEpoch || chrome.runtime.lastError || !st) return;
  enabledEl.checked = Boolean(st.enabled);
  baseUrlEl.value = st.baseUrl || "http://127.0.0.1:18765";
  tokenEl.value = st.token || "";
  renderStatus(st.connected, st.enabled, st.lastError, st.connecting);
  if (st.enabled && !st.connected && !st.lastError) {
    // 25 * 300ms = 7.5s (> 6.0s handshake timeout in background.js)
    scheduleRefresh(25, 250, initEpoch);
  }
});

document.getElementById("saveBtn").addEventListener("click", () => {
  const myEpoch = beginUiTransition();
  const nextEnabled = Boolean(enabledEl.checked);
  chrome.runtime.sendMessage(
    {
      type: "save_config",
      enabled: nextEnabled,
      baseUrl: baseUrlEl.value.trim(),
      token: tokenEl.value.trim(),
    },
    (res) => {
      if (myEpoch !== uiEpoch) return;
      if (chrome.runtime.lastError) {
        dotEl.className = "dot err";
        msgEl.textContent = chrome.runtime.lastError.message || "Extension service worker unreachable.";
        return;
      }
      if (res && res.ok) {
        const connected = Boolean(res.connected);
        const lastErr = String(res.lastError || "");
        const connecting = Boolean(res.connecting);
        renderStatus(connected, nextEnabled, lastErr, connecting);
        if (nextEnabled && !connected && !lastErr) {
          scheduleRefresh(25, 200, myEpoch);
        }
      } else {
        dotEl.className = "dot err";
        msgEl.textContent = (res && res.error) || "Failed to save settings.";
      }
    }
  );
});

document.getElementById("testBtn").addEventListener("click", () => {
  const myEpoch = beginUiTransition();
  dotEl.className = "dot pending";
  msgEl.textContent = "Testing loopback connection...";
  chrome.runtime.sendMessage({ type: "test_connection" }, (res) => {
    if (myEpoch !== uiEpoch) return;
    if (chrome.runtime.lastError) {
      dotEl.className = "dot err";
      msgEl.textContent = `Failed: ${chrome.runtime.lastError.message || "unreachable"}`;
      return;
    }
    if (res && res.ok) {
      const conn = Boolean(res.status && res.status.connected);
      dotEl.className = "dot" + (conn ? " on" : enabledEl.checked ? " err" : "");
      msgEl.textContent = `OK! Connected=${res.status.connected}, tabs=${res.status.tab_count}`;
    } else {
      dotEl.className = "dot err";
      msgEl.textContent = `Failed: ${(res && res.error) || "unreachable"}`;
    }
  });
});
