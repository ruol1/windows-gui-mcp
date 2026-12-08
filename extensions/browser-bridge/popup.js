const enabledEl = document.getElementById("enabled");
const baseUrlEl = document.getElementById("baseUrl");
const tokenEl = document.getElementById("token");
const dotEl = document.getElementById("dot");
const msgEl = document.getElementById("msg");

function renderStatus(connected, enabled, lastError) {
  dotEl.className = "dot" + (connected ? " on" : enabled ? " err" : "");
  if (connected) {
    msgEl.textContent = "Connected to local windows-gui MCP daemon.";
  } else if (enabled && lastError) {
    msgEl.textContent = `Disconnected: ${lastError}`;
  } else {
    msgEl.textContent = "Optional bridge disabled (CDP / UIA / OCR fallback active).";
  }
}

chrome.runtime.sendMessage({ type: "get_state" }, (st) => {
  if (!st) return;
  enabledEl.checked = Boolean(st.enabled);
  baseUrlEl.value = st.baseUrl || "http://127.0.0.1:18765";
  tokenEl.value = st.token || "";
  renderStatus(st.connected, st.enabled, st.lastError);
});

document.getElementById("saveBtn").addEventListener("click", () => {
  chrome.runtime.sendMessage(
    {
      type: "save_config",
      enabled: enabledEl.checked,
      baseUrl: baseUrlEl.value.trim(),
      token: tokenEl.value.trim(),
    },
    (res) => {
      if (res && res.ok) {
        msgEl.textContent = enabledEl.checked ? "Saved! Connecting..." : "Saved and disconnected.";
        setTimeout(() => {
          chrome.runtime.sendMessage({ type: "get_state" }, (st) => {
            if (st) renderStatus(st.connected, st.enabled, st.lastError);
          });
        }, 700);
      } else {
        msgEl.textContent = (res && res.error) || "Failed to save settings.";
      }
    }
  );
});

document.getElementById("testBtn").addEventListener("click", () => {
  msgEl.textContent = "Testing loopback connection...";
  chrome.runtime.sendMessage({ type: "test_connection" }, (res) => {
    if (res && res.ok) {
      msgEl.textContent = `OK! Connected=${res.status.connected}, tabs=${res.status.tab_count}`;
    } else {
      msgEl.textContent = `Failed: ${(res && res.error) || "unreachable"}`;
    }
  });
});
