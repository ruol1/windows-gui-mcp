# Optional Chrome / Edge Browser Bridge Extension (Manifest V3)

This tiny, zero-build Manifest V3 extension is **100% optional**. When loaded into your everyday Chrome or Edge browser, `windows-gui` can inspect and operate background tabs (read text/tables/links, query Shadow DOM, click, fill forms, navigate, manage tabs) **without restarting the browser with `--remote-debugging-port`**.

When not installed or toggled off, `windows-gui` automatically falls back to CDP / UIA / WinRT OCR in <1 ms with zero errors.

## 30-Second Setup

1. Open `chrome://extensions` (or `edge://extensions`) and enable **Developer mode**.
2. Click **Load unpacked** and select this `extensions/browser-bridge` folder.
3. Click the extension toolbar icon:
   - **Local MCP Daemon URL**: `http://127.0.0.1:18765` (loopback-only; non-loopback URLs are rejected)
   - **Bearer Token**: paste the 48-character token from your plugin's `http_token.txt`
   - Check **Enable** and click **Save & Connect** (badge turns green `ON`).

## Security Model

- Communicates **exclusively** over `http://127.0.0.1:<port>/ext/*`.
- Requires the exact local `http_token.txt` Bearer token (`hmac.compare_digest`).
- The local server rejects all regular `http://` / `https://` web page `Origin` headers with `HTTP 403`.
