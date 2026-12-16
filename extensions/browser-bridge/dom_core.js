// Serializable in one chrome.scripting.executeScript call. No eval, globals or
// extension dependencies: the direct bridge embeds this same function in CDP.
function windowsGuiDOM(method, ...args) {
  const visibility = new WeakMap();
  const roots = new WeakMap();
  const hiddenModal = /\b(ant-modal-hidden|ant-modal-wrap-hidden|el-dialog--hidden|modal-hidden|dialog-hidden|is-hidden|v-leave|v-leave-active|v-leave-to)\b/i;

  function getShadowRoot(el) {
    if (!el || el.nodeType !== 1) return null;
    if (roots.has(el)) return roots.get(el);
    let root;
    if (typeof chrome !== "undefined" && chrome.dom?.openOrClosedShadowRoot) {
      try { root = chrome.dom.openOrClosedShadowRoot(el); } catch {}
    }
    root = root || el.shadowRoot || null;
    roots.set(el, root);
    return root;
  }

  const slotMaps = new WeakMap();
  function parentAcrossShadow(el) {
    if (el.assignedSlot) return el.assignedSlot;
    const parent = el.parentElement;
    const sr = getShadowRoot(parent);
    // assignedSlot deliberately hides closed slots from light DOM callers.
    if (sr?.mode === "closed") {
      if (!slotMaps.has(sr)) {
        const slots = new WeakMap();
        for (const slot of sr.querySelectorAll("slot")) {
          for (const node of slot.assignedNodes()) slots.set(node, slot);
        }
        slotMaps.set(sr, slots);
      }
      const slot = slotMaps.get(sr).get(el);
      if (slot) return slot;
    }
    return parent || el.getRootNode?.().host || null;
  }

  // A plain CSS selector searches every tree. Explicit paths select only
  // direct matches in each indicated root, even if ids repeat in other trees.
  function queryAll(selector, root = document) {
    const css = String(selector);
    if (/^@e\d+$/.test(css)) return resolveRef(css);
    const parts = [];
    let start = 0, quote = "";
    if (css.includes(">>>")) {
      for (let i = 0; i < css.length; i++) {
        const ch = css[i];
        if (ch === "\\") { i++; continue; }
        if (quote) { if (ch === quote) quote = ""; continue; }
        if (ch === '"' || ch === "'") { quote = ch; continue; }
        if (css.startsWith(">>>", i)) {
          parts.push(css.slice(start, i).trim());
          start = i + 3;
          i += 2;
        }
      }
    }
    parts.push(css.slice(start).trim());
    if (parts.length > 1) {
      let scopes = [root];
      for (const [i, part] of parts.entries()) {
        const hits = scopes.flatMap((scope) => {
          // Chromium's :scope on DocumentFragment cannot anchor a shadow child.
          if (scope.host && /^:scope\s*>/.test(part)) {
            const path = part.split(/\s*>\s*/).slice(1);
            return path.reduce((parents, step) => parents.flatMap(parent =>
              Array.from(parent.children).filter(child => child.matches(step))), [scope]);
          }
          return Array.from(scope.querySelectorAll(part));
        });
        if (i === parts.length - 1) return hits;
        scopes = hits.map(getShadowRoot).filter(Boolean);
      }
    }
    const out = [];
    const scopes = [root];
    for (const scope of scopes) {
      for (const el of scope.querySelectorAll(selector)) out.push(el);
      const own = getShadowRoot(scope);
      if (own) scopes.push(own);
      for (const el of scope.querySelectorAll("*")) {
        const sr = getShadowRoot(el);
        if (sr) scopes.push(sr);
      }
    }
    return out;
  }

  function cssEscapeIdent(s) {
    return typeof CSS !== "undefined" && CSS.escape ? CSS.escape(s) : String(s).replace(/[^\w-]/g, "\\$&");
  }

  function buildSelector(el) {
    const root = el.getRootNode();
    const prefix = root.host ? buildSelector(root.host) + " >>> " : "";
    const tag = el.tagName.toLowerCase();
    const simple = el.id ? ["#" + cssEscapeIdent(el.id)] : [];
    for (const key of ["data-testid", "data-test-id", "name"]) {
      const val = el.getAttribute(key);
      if (val) simple.push(tag + "[" + key + '="' + cssEscapeIdent(val) + '"]');
    }
    for (const sel of simple) {
      if (root.querySelectorAll(sel).length === 1) return prefix + sel;
    }
    const parts = [];
    for (let cur = el; cur; cur = cur.parentElement) {
      let nth = 1;
      for (let sib = cur.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (sib.tagName === cur.tagName) nth++;
      }
      parts.unshift(cur.tagName.toLowerCase() + ":nth-of-type(" + nth + ")");
    }
    return prefix + (root.host ? ":scope > " : "") + parts.join(" > ");
  }

  // Cache the ancestor verdict separately from the element's own layout:
  // display:contents and un-clipped zero-sized wrappers can have visible children.
  function visibilityInfo(el, cache = visibility) {
    if (!el) return { hidden: false, transparent: false };
    if (cache.has(el)) return cache.get(el);
    const parent = parentAcrossShadow(el);
    const inherited = visibilityInfo(parent, cache);
    const cs = window.getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    const sized = rect.width > 0 && rect.height > 0;
    const modal = el.matches?.('.ant-modal-wrap,.el-dialog__wrapper,.el-message-box__wrapper,[role="dialog"],[role="alertdialog"],dialog');
    const clipped = [cs.overflow, cs.overflowX, cs.overflowY].some(x => x === "hidden" || x === "clip");
    const hidden = inherited.hidden || el.hidden === true || el.hasAttribute("inert") ||
      el.getAttribute("aria-hidden") === "true" || (el.tagName === "DIALOG" && !el.open) ||
      hiddenModal.test(String(el.className || "")) || cs.display === "none" ||
      cs.visibility === "hidden" || cs.visibility === "collapse" || cs.contentVisibility === "hidden" ||
      (modal && (!sized || cs.pointerEvents === "none")) || (!sized && clipped);
    const ownOpacity = parseFloat(cs.opacity || "1") <= 0;
    const info = { hidden: !!hidden, transparent: inherited.transparent || ownOpacity,
      ownOpacity, sized, pointer: cs.pointerEvents !== "none", parent, display: cs.display, whiteSpace: cs.whiteSpace };
    cache.set(el, info);
    return info;
  }

  function isTrulyVisible(el, cache = visibility, checkPointer = false) {
    if (!el || !el.isConnected) return false;
    const v = visibilityInfo(el, cache);
    return v.sized && !v.hidden && !v.transparent && (!checkPointer || v.pointer);
  }

  function isHoverOnlyInteractive(el, cache = visibility) {
    if (!el?.isConnected || !el.matches('button,a[href],input,select,textarea,[role="button"],[role="link"],[role="menuitem"],[tabindex],[onclick]')) return false;
    const v = visibilityInfo(el, cache);
    if (v.hidden || !v.sized || !v.transparent || !v.parent) return false;
    const p = visibilityInfo(v.parent, cache);
    return !!(v.ownOpacity && isTrulyVisible(v.parent, cache) ||
      p.ownOpacity && p.sized && isTrulyVisible(p.parent, cache));
  }

  // Walk the composed tree, following assigned slots once. innerText alone
  // misses shadow content and includes aria-hidden / transparent ancestors.
  const textCache = new WeakMap();
  const staticTextCache = new WeakMap();
  function visibleText(root, skipControls = false) {
    if (!root || root.nodeType !== 1) return "";
    const cache = skipControls ? staticTextCache : textCache;
    if (cache.has(root)) return cache.get(root);
    const out = [];
    const stack = [root];
    while (stack.length) {
      const el = stack.pop();
      if (el === null) { out.push("\n"); continue; }
      if (el.nodeType === 3) {
        const ws = visibilityInfo(el.parentElement || root).whiteSpace;
        const raw = el.nodeValue;
        if (/^(pre|pre-wrap|break-spaces)$/.test(ws)) out.push(raw);
        else {
          let line = raw.replace(ws === "pre-line" ? /[ \t]+/g : /[ \t\r\n\f]+/g, " ");
          if (/\s$/.test(out[out.length - 1] || "")) line = line.trimStart();
          if (line) out.push(line);
        }
        continue;
      }
      if (el.nodeType !== 1) continue;
      const v = visibilityInfo(el);
      if (v.hidden || v.transparent || /^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE)$/i.test(el.tagName)) continue;
      if (skipControls && (el.isContentEditable || el.matches("input,textarea,select") ||
          (el !== root && el.matches(TABLE)))) continue;
      if (/^input$/i.test(el.tagName)) { if (v.sized) out.push(" "); continue; }
      if (el.tagName === "BR") { out.push("\n"); continue; }
      if (!/^(inline|inline-block|contents)$/.test(v.display)) {
        out.push("\n");
        stack.push(null);
      }
      const assigned = el.assignedNodes?.({ flatten: true });
      const nodes = assigned?.length ? assigned : (getShadowRoot(el) || el).childNodes;
      for (let i = nodes.length - 1; i >= 0; --i) stack.push(nodes[i]);
    }
    const text = out.join("").replace(/\n{2,}/g, "\n").trim();
    cache.set(root, text);
    return text;
  }

  function disabled(el) {
    if (el?.disabled || el?.matches(":disabled")) return true;
    for (let current = el; current; current = parentAcrossShadow(current)) {
      if (current.getAttribute("aria-disabled") === "true" || current.inert) return true;
    }
    return false;
  }

  function editable(el) {
    if (!el?.isConnected || disabled(el) || el.readOnly || isPassword(el) || getShadowRoot(el)) return false;
    if (el.isContentEditable || /^textarea$/i.test(el.tagName)) return true;
    return /^input$/i.test(el.tagName) && /^(text|search|email|tel|url|number|date|month|week|time|datetime-local)$/i.test(el.type);
  }

  function isPassword(el) {
    return String(el.tagName).toUpperCase() === "INPUT" && [el.type, el.getAttribute("type")].some(v => String(v).trim().toLowerCase() === "password");
  }

  // Per-document identity. The random starting number prevents stale refs
  // accidentally matching the first control on a newly navigated document.
  function refs() {
    const key = Symbol.for("windows-gui.dom.refs.v1");
    if (!globalThis[key]) {
      const next = 1 + Math.floor(Math.random() * 10000000);
      Object.defineProperty(globalThis, key, {
        value: { ids: new WeakMap(), entries: new Map(), next }, configurable: true,
      });
    }
    return globalThis[key];
  }

  function controlLabel(el) {
    const labelled = (el.getAttribute("aria-labelledby") || "").split(/\s+/)
      .map(id => id && el.getRootNode().getElementById(id)?.textContent).filter(Boolean).join(" ");
    return el.getAttribute("aria-label") || labelled || el.labels?.[0]?.innerText ||
      el.getAttribute("title") || el.getAttribute("placeholder") || el.getAttribute("alt") || "";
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
  const POPUPS = '[role="listbox"],[role="menu"]';
  const MENU_ROOTS = POPUPS + ",.ant-select-dropdown,.el-select-dropdown";

  function identity(node) {
    const action = node.matches(OPT_SEL) || node.matches("button,a,summary,option,[onclick],[role=button],[role=link],[role=menuitem]," +
      "[role=menuitemradio],[role=menuitemcheckbox],[role=option],[role=tab],[role=treeitem]");
    const caption = node.matches("input[type=button],input[type=submit],input[type=reset]") ? node.value :
      action && !node.isContentEditable ? node.textContent.trim().slice(0, 240) : "";
    const item = [];
    for (let row = node; row; row = parentAcrossShadow(row)) {
      if (!row.matches("[data-row-key],[data-rowid],[aria-rowindex],[aria-posinset],[row-index]")) continue;
      item.push(["data-row-key", "data-rowid", "aria-rowindex", "aria-posinset", "row-index"].map(k => row.getAttribute(k)));
    }
    return JSON.stringify([item, node.tagName, node.id, node.getAttribute("role"), node.getAttribute("type"),
      node.getAttribute("name"), node.getAttribute("aria-label"), node.getAttribute("data-testid"),
      node.getAttribute("href"), node.getAttribute("title"), node.getAttribute("aria-labelledby"),
      node.getAttribute("placeholder"), controlLabel(node).trim().slice(0, 240), caption]);
  }

  function reference(el, hoverOnly = false) {
    const state = refs();
    let id = state.ids.get(el);
    const fingerprint = identity(el);
    const old = state.entries.get(id);
    if (!old || old.fingerprint !== fingerprint) {
      id = "@e" + state.next++;
      state.ids.set(el, id);
    }
    state.entries.delete(id);
    state.entries.set(id, { node: new WeakRef(el), fingerprint, hoverOnly });
    if (state.entries.size > 4096) state.entries.delete(state.entries.keys().next().value);
    return id;
  }

  function resolveRef(id) {
    const state = refs();
    const entry = state.entries.get(id);
    const node = entry?.node.deref();
    // A remount can reuse the same label and selector for a different record.
    if (!node?.isConnected || node.ownerDocument !== document || state.ids.get(node) !== id) return [];
    return identity(node) === entry.fingerprint ? [node] : [];
  }

  if (method === "helpers") {
    return { queryAll, editable, getShadowRoot, isTrulyVisible, isHoverOnlyInteractive, buildSelector };
  }
  // End shared helpers (CDP locator boundary).
  function controlValue(el) {
    return el.tagName === "SELECT" && el.multiple ?
      Array.from(el.selectedOptions, option => option.value).join(", ") : el.value;
  }
  function pageQuerySelector(selector, limit, includeRefs = false) {
    const found = queryAll(selector);
    const elements = found.slice(0, Math.max(1, Math.min(200, Number(limit) || 30))).map((el, index) => {
      const r = el.getBoundingClientRect();
      const [x, y, width, height] = [r.x, r.y, r.width, r.height].map(Math.round);
      const value = el.value == null ? null : isPassword(el) && el.value ? "***" : String(controlValue(el)).slice(0, 160);
      return { index, ...(includeRefs || found.length === 1 ? {ref:reference(el)} : {}), selector: buildSelector(el), tag: el.tagName.toLowerCase(), id: el.id || null, type: el.getAttribute("type"),
        name: el.getAttribute("name"), role: el.getAttribute("role"), aria_label: el.getAttribute("aria-label"),
        text: visibleText(el).slice(0, 160),
        value, href: el.getAttribute("href"), visible: isTrulyVisible(el),
        rect: [x, y, width, height], bounds: { x, y, width, height } };
    });
    return { ok: true, selector, total: found.length, count: found.length, elements, matches: elements,
      tab_hidden: Boolean(document.hidden) };
  }

  function pageResolveTarget(selector, index, fileOnly) {
    const node = queryAll(selector)[index];
    if (!node || (fileOnly && (node.tagName !== "INPUT" || node.type !== "file"))) {
      return { ok: false, error: "No matching target at index " + index };
    }
    return targetPath(node);
  }

  function targetPath(node) {
    let root = node.getRootNode(), closed = false;
    while (root.host) {
      if (root.mode === "closed") closed = true;
      root = root.host.getRootNode();
    }
    return { ok: true, selector: buildSelector(node), closed };
  }

  function pageFileHandle(selector, index, key) {
    const el = queryAll(selector)[index];
    if (!el || el.tagName !== "INPUT" || el.type !== "file") return { ok: false };
    globalThis[key] = el;
    return { ok: true };
  }

  function pageFinishRefClick(ref, select = false) {
    const el = window.__wguiLastClickTarget;
    function valid() {
      if (!el?.isConnected || resolveRef(ref)[0] !== el || disabled(el) || isPassword(el)) return false;
      // A custom empty trigger can have zero height until the first tag is added.
      const v = visibilityInfo(el, new WeakMap());
      const emptyTrigger = select && el === window.__wguiLastSelectTrigger && ref === window.__wguiSelectContext?.ref;
      return !v.hidden && !v.transparent && (v.sized || emptyTrigger) || isHoverOnlyInteractive(el, new WeakMap());
    }
    const stale = {ok:false, error_code:"STALE_REF", error:"Click target changed before delivery."};
    if (!valid()) return stale;
    const box = el.getBoundingClientRect();
    const common = { bubbles:true, cancelable:true, composed:true, button:0,
      clientX:box.left + box.width / 2, clientY:box.top + box.height / 2 };
    for (const type of ["pointerdown","mousedown","pointerup","mouseup"]) {
      const EventType = type.startsWith("pointer") ? PointerEvent : MouseEvent;
      el.dispatchEvent(new EventType(type, {...common, buttons:type.endsWith("down") ? 1 : 0}));
      if (!valid()) return select ? {ok:false, error_code:"ACTION_UNCERTAIN", do_not_retry:true} : stale;
    }
    el.click();
    return {ok:true, clicked:true};
  }

  function pageClickSelector(selector, index, performClick = true, localTarget = false, verify = null) {
    const found = queryAll(selector);
    const idx = Math.max(0, Number(index) || 0);
    if (/^@e\d+$/.test(selector)) {
      const node = found[idx];
      if (!node || (!isTrulyVisible(node) && !isHoverOnlyInteractive(node))) {
        return { ok:false, error_code:"STALE_REF", error:"Target unavailable. Refresh snapshot_page." };
      }
      if (isPassword(node) || disabled(node)) {
        return { ok:false, error:"Target is disabled or protected." };
      }
      if (verify && window.__wguiLastClickTarget !== node) return {ok:false, error_code:"STALE_REF"};
      if (!verify && (refs().entries.get(selector)?.hoverOnly || isHoverOnlyInteractive(node))) {
        for (const target of [parentAcrossShadow(node), node]) {
          for (const type of ["mouseenter", "mouseover"]) {
            target?.dispatchEvent(new MouseEvent(type, { bubbles: type === "mouseover", composed: true }));
          }
        }
        if (resolveRef(selector)[0] !== node || disabled(node) || isPassword(node)) return { ok:false, error_code:"STALE_REF", error:"Target changed on hover." };
      }
    }
    if (idx >= found.length) {
      return { ok: false, error: `Selector '${selector}' matched ${found.length} element(s); index ${idx} out of range.` };
    }
    const el = found[idx];
    if (!verify) {
      try {
        el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
      } catch {}
      try {
        el.focus({ preventScroll: true });
      } catch {
        try { el.focus(); } catch {}
      }
    }
    const r = el.getBoundingClientRect();
    let cx = r.left + r.width / 2;
    let cy = r.top + r.height / 2;
    let inViewport = r.width > 0 && r.height > 0 && cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight;
    if (/^@e\d+$/.test(selector) || window !== window.top) {
      if (!el.isConnected || disabled(el) || isPassword(el) ||
          (/^@e\d+$/.test(selector) && resolveRef(selector)[0] !== el)) {
        return { ok:false, error_code:"STALE_REF", error:"Target changed during focus." };
      }
      const hit = el.getRootNode().elementFromPoint(cx, cy);
      inViewport = inViewport && !!hit && el.contains(hit);
    }
    // CDP addresses OOPIFs in their own renderer. Frames in the same
    // renderer need coordinates relative to that renderer's root viewport.
    if (!performClick) {
      for (let view = window; view !== view.top && inViewport; view = view.parent) {
        const owner = view.frameElement;
        if (!owner) { inViewport = localTarget; break; }
        const box = owner.getBoundingClientRect();
        cx = box.left + (cx + owner.clientLeft) * box.width / owner.offsetWidth;
        cy = box.top + (cy + owner.clientTop) * box.height / owner.offsetHeight;
        inViewport = Number.isFinite(cx) && Number.isFinite(cy) &&
          owner.getRootNode().elementFromPoint(cx, cy) === owner;
      }
    }
    if (verify) {
      if (!inViewport || Math.abs(cx - verify.x) > 0.5 || Math.abs(cy - verify.y) > 0.5) {
        return { ok:false, error_code:"STALE_REF", error:"Click coordinates changed on mouse move." };
      }
      // Listen on the exact target so closed roots and unrelated events in
      // the same document cannot confuse the delivery check.
      window.__wguiClickProbe?.cleanup?.();
      const state = { mousedown:false, click:false, trusted:false };
      const option = window.__wguiLastSelectOption === el;
      const delivered = e => {
        if (!e.isTrusted) return;
        // An option can be recycled by a delegated pointerdown/mousedown handler.
        if (option && (resolveRef(selector)[0] !== el || disabled(el) || isPassword(el))) {
          e.preventDefault();
          e.stopImmediatePropagation();
          return;
        }
        state[e.type] = true;
        state.trusted = true;
      };
      el.addEventListener("mousedown", delivered, true);
      if (option) el.addEventListener("mouseup", delivered, true);
      el.addEventListener("click", delivered, true);
      // Preserve the worker's probe identity when replacing a document
      // listener with the more precise reference-target listener.
      const probe = {id:verify.probeId, state, cleanup() {
        clearTimeout(timer);
        el.removeEventListener("mousedown", delivered, true);
        if (option) el.removeEventListener("mouseup", delivered, true);
        el.removeEventListener("click", delivered, true);
        if (window.__wguiClickProbe === probe) delete window.__wguiClickProbe;
      }};
      const timer = setTimeout(probe.cleanup, 5000);
      window.__wguiClickProbe = probe;
      return {ok:true};
    }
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

    function containsAcrossShadow(container, el) {
      let cur = el;
      while (cur) {
        if (cur === container) return true;
        cur = parentAcrossShadow(cur);
      }
      return false;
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
      const t = norm(visibleText(el));
      if (t) return t;
      return norm(el.getAttribute("aria-label") || el.getAttribute("title") || "");
    }

    const root = scopeSelector ? queryAll(scopeSelector)[0] : document;
    if (!root) return { ok: false, error: `Scope selector '${scopeSelector}' not found.` };

    const allEls = queryAll("*", root);

    const rawHits = [];
    for (const el of allEls) {
      const tag = (el.tagName || "").toLowerCase();
      if (tag === "html" || tag === "body" || tag === "script" || tag === "style" || tag === "noscript" || tag === "head") continue;
      if (!isTrulyVisible(el, visibility, false)) continue;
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
    const hitByNode = new Map(rawHits.map(hit => [hit.el, hit]));
    const wrappers = new Set();
    for (const inner of rawHits) {
      for (let parent = parentAcrossShadow(inner.el); parent; parent = parentAcrossShadow(parent)) {
        const outer = hitByNode.get(parent);
        if (!outer || (outer.interactive && !inner.interactive && outer.isExact === inner.isExact)) continue;
        wrappers.add(outer);
      }
    }
    const filtered = rawHits.filter(hit => !wrappers.has(hit));

    // If an interactive ancestor directly wraps a matched non-interactive span, promote to the interactive element
    const promoted = [];
    const seen = new Set();
    for (const h of filtered) {
      let target = h.el;
      if (!h.interactive) {
        const anc = target.closest(
          'button, a, [role="button"], [role="option"], [role="menuitem"], [role="tab"], [role="radio"], [role="checkbox"], [role="switch"], label, li'
        );
        if (anc && isTrulyVisible(anc, visibility, true)) {
          const ancLbl = getElLabel(anc);
          if (ancLbl.length <= Math.max(h.lbl.length + 24, 60)) {
            target = anc;
          }
        }
      }
      if (!isTrulyVisible(target, visibility, true)) continue;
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
        if (!isTrulyVisible(m, visibility, true)) continue;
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

  async function pageFillSelector(selector, text, clear, pressEnter, index, blurMode) {
    const found = queryAll(selector);
    const idx = Math.max(0, Number(index) || 0);
    const el = found[idx];
    if (!el) return { ok:false, error:"No editable target at index " + idx + "." };
    if (!editable(el)) return { ok:false, error:"Target is protected or not editable." };
    const form = pressEnter && el.form;
    const root = form ? form.getRootNode() : null;
    const state = {submitted:false, activated:false, invalid:false};
    const seen = e => {
      if (e.type === "submit" && e.target === form) state.submitted = true;
      if (e.type === "invalid" && e.target.form === form) state.invalid = true;
      if (e.type === "click") {
        const button = e.target.closest?.("button,input");
        if (button?.form === form && (button.type === "submit" || button.type === "image")) state.activated = true;
      }
    };
    const types = ["submit", "click", "invalid"];
    for (const type of types) root?.addEventListener(type, seen, true);
    try {
      return await fillTarget(el, selector, text, clear, pressEnter, blurMode, state);
    } finally {
      for (const type of types) root?.removeEventListener(type, seen, true);
    }
  }

  function submitImplicitly(form) {
    // Respect disabled/default buttons and their click handlers, including external buttons.
    const button = Array.from(form.getRootNode().querySelectorAll("button,input"))
      .find(n => n.form === form && (n.type === "submit" || n.type === "image"));
    if (button) {
      if (!disabled(button)) button.click();
      return;
    }
    const blocks = Array.from(form.elements).filter(n => n.tagName === "INPUT" &&
      /^(text|search|url|tel|email|password|date|month|week|time|datetime-local|number)$/.test(n.type));
    if (blocks.length <= 1) form.requestSubmit?.();
  }

  async function fillTarget(el, selector, text, clear, pressEnter, blurMode, state) {
    const byRef = /^@e\d+$/.test(selector);
    const initial = identity(el);
    const form = el.form;
    const valid = () => editable(el) && el.form === form && identity(el) === initial &&
      (!byRef || resolveRef(selector)[0] === el);
    const focused = () => {
      if (!valid()) return false;
      for (let node = el; node; ) {
        const root = node.getRootNode();
        if (root.activeElement !== node) return false;
        if (root === document) return true;
        node = root.host;
      }
      return false;
    };
    const stale = {ok:false, error_code:"STALE_REF", error:"Target changed during focus."};
    const partial = {ok:false, do_not_retry:true, error_code:"TARGET_CHANGED",
      error:"Target changed after input. Check the page before continuing."};
    const event = (type, bubbles = true) => el.dispatchEvent(new FocusEvent(type, {bubbles, composed:true}));
    try { el.scrollIntoView({block:"center", inline:"center", behavior:"instant"}); } catch {}
    const alreadyFocused = focused();
    try { el.focus({preventScroll:true}); } catch { el.focus(); }
    if (!focused()) return stale;
    // Chromium updates activeElement in an inactive tab but defers focus handlers.
    if (!alreadyFocused && !document.hasFocus()) {
      event("focus", false);
      if (!focused()) return stale;
      event("focusin");
    }
    await Promise.resolve();
    if (!focused()) return stale;

    const str = String(text ?? "");
    const tag = el.tagName.toLowerCase();
    const value = () => String(el.isContentEditable ? el.innerText || el.textContent || "" : el.value ?? "");
    const previous = el.isContentEditable ? el.textContent : value();
    let next = clear ? str : previous + str;
    if (tag === "textarea") next = next.replace(/\r\n?/g, "\n");
    if (!el.isContentEditable) {
      // Let Chromium validate types such as number/date without changing the live field.
      const probe = el.cloneNode(false);
      probe.value = next;
      if (probe.value !== next || (el.maxLength >= 0 && next.length > el.maxLength)) {
        return {ok:false, error_code:"VALUE_REJECTED", error:"Text does not fit the field's type or length."};
      }
    }
    const accepted = () => {
      const actual = el.isContentEditable ? el.textContent : value();
      return actual === next || (state.submitted && actual === "");
    };
    const mismatch = {ok:false, do_not_retry:true, error_code:"VALUE_MISMATCH",
      error:"The page changed the value. Verify it before continuing."};
    const combo = el.matches('[role="combobox"],[aria-autocomplete],[aria-haspopup="listbox"]') ||
      el.closest('[role="combobox"],.ant-select,[class*="select-selector"]');
    const shouldBlur = blurMode === true || (blurMode == null && !combo && !pressEnter);
    let native = false;
    if (tag === "textarea" || (tag === "input" && /^(text|search|url|tel)$/.test(el.type))) {
      // Preserve native input events and undo, without a second focus-dependent CDP request.
      el.setSelectionRange(clear ? 0 : previous.length, previous.length);
      if (!focused()) return stale;
      try { native = document.execCommand("insertText", false, str); } catch {}
      if (!focused()) return partial;
      if (!native && value() !== previous) return partial;
    }
    if (!native) {
      if (el.isContentEditable) {
        if (clear) el.textContent = next;
        else el.append(document.createTextNode(str));
      } else {
        const proto = tag === "textarea" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
        if (setter) setter.call(el, next);
        else el.value = next;
        try { el._valueTracker?.setValue(previous); } catch {}
      }
      el.dispatchEvent(new InputEvent("input", {bubbles:true, composed:true, data:str, inputType:"insertText"}));
    }
    await Promise.resolve();
    if (!focused()) return partial;
    if (!accepted()) return mismatch;
    if (!native && (shouldBlur || pressEnter)) {
      el.dispatchEvent(new Event("change", {bubbles:true, composed:true}));
      await Promise.resolve();
      if (!focused()) return partial;
      if (!accepted()) return mismatch;
    }

    let commit = pressEnter && !state.submitted && !state.activated;
    if (commit) {
      for (const type of ["keydown", "keypress", "keyup"]) {
        if (state.submitted || state.activated) break;
        if (commit || type === "keyup") {
          const allowed = el.dispatchEvent(new KeyboardEvent(type,
            {key:"Enter", code:"Enter", keyCode:13, which:13, bubbles:true, composed:true, cancelable:true}));
          commit = commit && allowed;
        }
        await Promise.resolve();
        if (!focused()) return partial;
        if (!accepted()) return mismatch;
      }
      if (commit && !state.submitted && !state.activated && (tag === "textarea" || el.isContentEditable)) {
        if (el.isContentEditable) {
          const selection = document.getSelection();
          selection.collapse(el, el.childNodes.length);
          if (!selection.isCollapsed || selection.focusNode !== el) return partial;
        } else {
          el.setSelectionRange(el.value.length, el.value.length);
        }
        if (!focused() || !document.execCommand("insertLineBreak")) return partial;
        if (tag === "textarea") next += "\n";
        commit = false;
      }
    }
    if (!focused()) return partial;
    if (shouldBlur) {
      const inactive = !document.hasFocus();
      el.blur();
      if (!valid()) return partial;
      if (inactive) {
        event("blur", false);
        if (!valid()) return partial;
        event("focusout");
      }
    }
    await Promise.resolve();
    if (shouldBlur ? !valid() : !focused()) return partial;
    if (!accepted()) return mismatch;
    if (commit && form && !state.submitted && !state.activated && !state.invalid) {
      if (shouldBlur && document.activeElement !== document.body) return partial;
      submitImplicitly(form);
      if (!valid()) return partial;
    }
    return {ok:true, filled:true, tag, value_after:value(), blurred:shouldBlur,
      method:native ? "dom_insert_text" : "dom_value"};
  }

  function pageSnapshotForm(scopeSelector, limit, includeRefs = false) {
    const norm = (s) => String(s || "").replace(/\s+/g, " ").trim();
    const cap = Math.max(1, Math.min(150, Number(limit) || 80));

    function findFormItemContainer(el) {
      return el.closest(
        '.ant-form-item, .ud__form-item, .atsx-form-item, [class*="form-item"], [class*="formItem"], [class*="field-wrapper"], [class*="FormItem"], fieldset, .form-group'
      );
    }

    function extractLabel(el, container) {
      if (el.id) {
        try {
          const lbl = el.getRootNode().querySelector(`label[for="${cssEscapeIdent(el.id)}"]`);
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
          .map((id) => norm((el.getRootNode().getElementById(id) || {}).innerText || ""))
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
        const node = el.getRootNode().getElementById(errId);
        if (node && isTrulyVisible(node)) {
          const t = norm(node.innerText || node.textContent);
          if (t) return t.slice(0, 120);
        }
      }
      if (container) {
        const errNode = container.querySelector(
          '.ant-form-item-explain-error, [role="alert"], [class*="error-msg"], [class*="error-tip"], [class*="errorMessage"], [class*="invalid-feedback"], [class*="field-error"]'
        );
        if (errNode && isTrulyVisible(errNode)) {
          const t = norm(errNode.innerText || errNode.textContent);
          if (t) return t.slice(0, 120);
        }
      }
      if (el.getAttribute("aria-invalid") === "true") return "invalid";
      return "";
    }

    const root = scopeSelector ? queryAll(scopeSelector)[0] : document;
    if (!root) return { ok: false, error: `Scope selector '${scopeSelector}' not found.` };

    const CONTROL_SEL =
      'input:not([type="hidden"]):not([type="button"]):not([type="submit"]):not([type="reset"]), textarea, select, [contenteditable="true"], [role="combobox"], [role="textbox"], [role="checkbox"], [role="radio"], [role="switch"]';
    const BUTTON_SEL = 'button, input[type="submit"], input[type="button"], [role="button"]';

    const allControls = queryAll(CONTROL_SEL, root);
    const allButtons = queryAll(BUTTON_SEL, root);
    if (root.matches?.(CONTROL_SEL)) allControls.unshift(root);
    if (root.matches?.(BUTTON_SEL)) allButtons.unshift(root);

    const fields = [];
    const seen = new Set();
    for (const el of allControls) {
      if (fields.length >= cap) break;
      if (seen.has(el)) continue;
      const tag = (el.tagName || "").toLowerCase();
      const type = tag === "input" ? (el.getAttribute("type") || "text").trim().toLowerCase() : tag === "textarea" || tag === "select" ? tag : (el.getAttribute("role") || "contenteditable");
      const vis = isTrulyVisible(el);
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
      if (isPassword(el)) {
        val = el.value ? "***" : "";
      } else if (type === "checkbox" || type === "radio" || type === "switch") {
        const checked = tag === "input" ? Boolean(el.checked) : el.getAttribute("aria-checked") === "true";
        val = checked ? (el.value && el.value !== "on" ? String(el.value) : "checked") : "";
      } else if (type === "file") {
        val = el.files && el.files.length ? Array.from(el.files).map((f) => f.name).join(", ") : "";
      } else if (tag === "select") {
        val = Array.from(el.selectedOptions, opt => norm(opt.textContent)).join(", ");
      } else if (tag === "input" || tag === "textarea") {
        val = String(el.value || "");
        // For AntD/Lark custom select where input is search box and selected value sits in sibling tag
        if (!val && (el.getAttribute("role") === "combobox" || el.closest(".ant-select, [class*='select']"))) {
          const selWrap = el.closest(".ant-select, .el-select, .ud__select, .mtd-select") ||
            el.parentElement?.closest("[class*='select']");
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
      if (disabled(el)) item.disabled = true;
      if (type === "file" && !vis) item.hidden_file_input = true;
      if (tag === "select" && el.options && el.options.length) {
        item.options = Array.from(el.options).slice(0, 12).map((o) => norm(o.textContent)).filter(Boolean);
      }
      if (includeRefs) item.ref = reference(el);
      fields.push(item);
    }

    const buttons = [];
    const seenBtn = new Set();
    for (const b of allButtons) {
      if (buttons.length >= 25) break;
      if (isPassword(b) || seenBtn.has(b) || !isTrulyVisible(b)) continue;
      seenBtn.add(b);
      const txt = norm(
        (b.tagName || "").toLowerCase() === "input"
          ? b.value || b.getAttribute("aria-label") || ""
          : visibleText(b) || b.getAttribute("aria-label") || ""
      );
      if (!txt) continue;
      const bObj = {
        selector: buildSelector(b),
        text: txt.slice(0, 60),
      };
      if (disabled(b)) bObj.disabled = true;
      if (includeRefs) bObj.ref = reference(b);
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
    const curUrl = location.href || "";
    const curTitle = document.title || "";
    let bodyText = null;
    const getBodyText = () => {
      if (bodyText === null) {
        bodyText = visibleText(document.body);
      }
      return bodyText;
    };

    let selectorMatched = true;
    if (selector) {
      const els = queryAll(selector);
      selectorMatched = els.some((el) => isTrulyVisible(el));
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
    const root = selector ? queryAll(selector)[0] : document.body || document.documentElement;
    if (!root) return { ok: false, error: `Selector '${selector}' not found.` };
    const cap = Math.max(1, Math.min(200000, Number(maxChars) || 30000));
    const raw = /^@e\d+$/.test(selector) && /^(INPUT|TEXTAREA|SELECT)$/i.test(root.tagName)
      ? (isPassword(root) ? "***" : String(controlValue(root) || "")) : visibleText(root);
    const truncated = raw.length > cap;
    const text = truncated ? raw.slice(0, cap) : raw;
    const tabHidden = Boolean(document.hidden);
    const out = {
      ok: true,
      title: document.title || "",
      url: location.href,
      tab_hidden: tabHidden,
      text,
      char_count: text.length,
      link_count: 0,
      links: [],
      truncated,
      total_chars: raw.length,
    };
    if (tabHidden && raw.length < 40) {
      out.hint = "tab_occluded_throttled";
    }
    if (includeLinks) {
      const links = [];
      const seen = new Set();
      for (const a of queryAll("a[href]", root)) {
        if (!isTrulyVisible(a)) continue;
        if (links.length >= 200) break;
        const lbl = visibleText(a).slice(0, 100);
        const key = lbl + "|" + a.href;
        if (a.href && !seen.has(key)) {
          seen.add(key);
          links.push({ text: lbl, url: a.href, href: a.href });
        }
      }
      out.links = links;
      out.link_count = links.length;
    }
    return out;
  }

  function selectInput(cont, writable = true) {
    const inputs = cont?.tagName === "INPUT" ? [cont] : Array.from(cont?.querySelectorAll("input") || []);
    const usable = inputs.filter(input => !isPassword(input) && /^(text|search|email|tel|url)$/.test(input.type) &&
      (!writable || editable(input)));
    return usable.length === 1 ? usable[0] : null;
  }

  function selectControls(el) {
    return (el.getAttribute("aria-controls") || el.getAttribute("aria-owns") || "").trim();
  }

  function pagePrepareSelectTrigger(selector, label, index, optionTexts, multiple, exact) {
    const norm = (s) => String(s || "").replace(/\s+/g, " ").trim();
    function findTriggerByLabel(lblText) {
      const needle = norm(lblText).toLowerCase();
      if (!needle) return null;
      const containers = queryAll('.ant-form-item, .el-form-item, .mtd-form-item, .ud__form-item, .atsx-form-item, [class*="form-item"], [class*="formItem"], [class*="FormItem"], [class*="field-wrapper"], fieldset, .form-group');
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
          if (trig && isTrulyVisible(trig)) return { el: trig, container: cont };
        }
      }
      // Fallback: label[for=...]
      for (const lblEl of queryAll("label")) {
        const t = norm(lblEl.innerText || lblEl.textContent).replace(/^\*\s*|\s*\*$/g, "").toLowerCase();
        if (t === needle || t.includes(needle)) {
          const f = lblEl.getAttribute("for");
          if (f) {
            const target = lblEl.getRootNode().getElementById(f);
            if (target) return { el: target, container: target.closest("form, div") };
          }
          const nested = lblEl.querySelector(TRIGGER_SEL);
          if (nested) return { el: nested, container: lblEl };
        }
      }
      return null;
    }

    let el = null;
    const idx = Math.max(0, Number(index) || 0);
    if (selector) {
      const found = queryAll(selector);
      if (idx < found.length) {
        el = found[idx];
      }
    } else if (label) {
      const hit = findTriggerByLabel(label);
      if (hit) {
        el = hit.el;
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

    if (disabled(el) || isPassword(el)) return { ok: false, error: "Target is disabled or protected." };

    // Native <select> fast path (handles single & multiple cleanly without portal UI)
    if ((el.tagName || "").toLowerCase() === "select") {
      const targets = Array.isArray(optionTexts) ? optionTexts.map(norm).filter(Boolean) : [norm(optionTexts)].filter(Boolean);
      const isMulti = el.multiple;
      if (!targets.length || (!isMulti && targets.length > 1)) {
        return { ok:false, error:"Provide a valid number of options for this select." };
      }
      const opts = Array.from(el.options || []);
      const picks = new Set();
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
        if (disabled(pick)) return { ok:false, error:"Option is disabled: " + t };
        picks.add(pick);
      }
      // Validate every option before mutating the existing selection.
      if (isMulti) {
        for (const o of opts) o.selected = picks.has(o);
      } else {
        const pick = picks.values().next().value;
        el.selectedIndex = pick.index;
      }
      const matched = [...picks].map(o => norm(o.textContent));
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
    const list = el.matches(POPUPS);
    const clickTarget = list ? el :
      el.querySelector(".ant-select-selector, [class*='select-selector'], [role='combobox']") || el;
    if (disabled(clickTarget) || isPassword(clickTarget)) return { ok:false, error:"Protected trigger." };
    try { clickTarget.scrollIntoView({ block: "center", inline: "center", behavior: "instant" }); } catch {}
    // A wrapper may receive the click while its nested input owns the popup.
    const related = list ? [] : el.querySelectorAll('[aria-controls],[aria-owns],[role="combobox"][aria-expanded]');
    const control = !selectControls(clickTarget) && related.length === 1 ? related[0] :
      selectControls(el) ? el : clickTarget;
    const expanded = () => list || control.getAttribute("aria-expanded") === "true" ||
      clickTarget.getAttribute("aria-expanded") === "true";
    // Unlinked menus can render outside their dialog. Remember visible
    // options before focus so a pre-existing peer cannot win the race.
    const prior = !expanded() && !selectControls(control)
      ? new WeakSet(queryAll(OPT_SEL + "," + MENU_ROOTS).filter(el => isTrulyVisible(el))) : null;
    if (!expanded()) { try { clickTarget.focus({ preventScroll: true }); } catch {} }
    if (!clickTarget.isConnected || disabled(clickTarget) || isPassword(clickTarget) ||
        (/^@e\d+$/.test(selector) && resolveRef(selector)[0] !== el)) return {ok:false, error_code:"STALE_REF"};
    const r = clickTarget.getBoundingClientRect();
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    const inViewport = r.width > 0 && r.height > 0 && cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight;
    window.__wguiLastSelectTrigger = window.__wguiLastClickTarget = clickTarget;
    // A generic parent (even a form-item) can contain unrelated inputs.
    window.__wguiLastSelectContainer = list ? clickTarget : clickTarget.closest(
      '.ant-select, .el-select, .mtd-select, .ud__select, [role="combobox"]'
    ) || clickTarget;
    const searchInput = selectInput(window.__wguiLastSelectContainer);
    const ref = reference(clickTarget);
    window.__wguiSelectContext = {ref, prior, control};
    return {
      ok: true,
      native_done: false,
      ref,
      covered: inViewport && !clickTarget.contains(clickTarget.getRootNode().elementFromPoint(cx, cy)),
      already_open: expanded(),
      tab_hidden: Boolean(document.hidden),
      in_viewport: inViewport,
      cx,
      cy,
      w: r.width,
      h: r.height,
      has_search_input: !list && Boolean(searchInput && !searchInput.disabled),
      tag: (clickTarget.tagName || "").toLowerCase(),
    };
  }

  function pageFilterSelectInput(queryText, ref) {
    if (ref && ref !== window.__wguiSelectContext?.ref) return {ok:false, error_code:"STALE_REF"};
    const cont = window.__wguiLastSelectContainer || window.__wguiLastSelectTrigger;
    if (!cont) return { ok: false };
    const inp = selectInput(cont);
    if (!inp || inp.disabled) return { ok: false };
    try { inp.focus({ preventScroll: true }); } catch {}
    if (!editable(inp)) return { ok: false, error: "Search field changed during focus." };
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

  function pageFindPortalOption(optionText, exact, ref) {
    const norm = (s) => String(s || "").replace(/\s+/g, " ").trim();
    const needle = norm(optionText);
    const needleLow = needle.toLowerCase();
    const trigger = window.__wguiLastSelectTrigger;
    const context = window.__wguiSelectContext;
    if ((ref && ref !== context?.ref) || !trigger?.isConnected || disabled(trigger) || isPassword(trigger)) {
      return {ok:false, error_code:"STALE_REF", error:"Select control changed."};
    }
    const modal = 'dialog,[role="dialog"],[role="alertdialog"],[aria-modal="true"]';
    const control = context?.control || trigger;
    if (!control.isConnected || disabled(control) || isPassword(control)) return {ok:false, error_code:"STALE_REF"};
    const controls = selectControls(control);
    let all;
    if (trigger.matches(POPUPS)) {
      // An open list is already the scope. Its center may itself be an option.
      all = queryAll(OPT_SEL, trigger).filter(el => closestOwner(el, POPUPS) === trigger);
    } else if (controls) {
      // The related popup may not have mounted yet. Never substitute a sibling.
      all = controls.split(/\s+/).flatMap(id => {
        const root = control.getRootNode().getElementById(id);
        return root ? queryAll(OPT_SEL, root.closest(".ant-select-dropdown,.el-select-dropdown") || root) : [];
      });
    } else {
      const owner = closestOwner(trigger, modal);
      const pool = queryAll(OPT_SEL + "," + POPUPS).filter(el => {
        if (el === trigger) return false;
        const v = visibilityInfo(el);
        if (v.hidden || v.transparent) return false;
        if (trigger.contains(el)) {
          // Ignore selected chips and templates that only resemble options.
          return v.sized && (el.matches(POPUPS + ',[role="option"],[role^="menuitem"]') ||
            trigger.contains(closestOwner(el, MENU_ROOTS)));
        }
        // Ignore new rows rendered inside an old peer menu as well.
        if (context?.prior) {
          for (let n = el; n && !n.contains(trigger); n = parentAcrossShadow(n)) {
            if (context.prior.has(n)) return false;
          }
        }
        const scope = closestOwner(el, modal);
        return scope === owner || (!scope && !!context?.prior);
      });
      const local = pool.filter(el => trigger.contains(el));
      const candidates = local.length ? local : pool;
      const owners = new Set();
      all = [];
      for (const el of candidates) {
        if (el.matches(POPUPS)) {
          owners.add(el);
        } else if (isTrulyVisible(el)) {
          owners.add(closestOwner(el, MENU_ROOTS) || el.parentElement);
          all.push(el);
        }
      }
      if (owners.size > 1) return {ok:false, error_code:"AMBIGUOUS_OPTION",
        error:"Unclear menu ownership. Select using the listbox ref."};
    }
    const visibleSamples = [];
    const matches = [];
    const seen = new Set();
    for (const el of all) {
      if (seen.has(el) || !isTrulyVisible(el)) continue;
      seen.add(el);
      if (
        disabled(el) ||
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
    window.__wguiLastSelectOption = window.__wguiLastClickTarget = chosen.el;
    return {
      ok: true,
      found: true,
      ref: reference(chosen.el),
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
    if (cont.matches('[role="listbox"],[role="menu"]')) {
      return {value_after:queryAll('[aria-selected="true"],[aria-checked="true"]',cont)
        .map(el => norm(el.innerText || el.textContent)).join(", ")};
    }
    const tags = Array.from(
      cont.querySelectorAll(
        '.ant-select-selection-item, .el-select__tags-text, .mtd-select-tag, .ud__select__tag, [class*="selection-item"], [class*="select-value"], [class*="tag-content"]'
      )
    )
      .map((el) => norm(el.innerText || el.textContent || el.getAttribute("title") || ""))
      .filter(Boolean);
    if (tags.length) return { value_after: Array.from(new Set(tags)).join(", ") };
    const inp = selectInput(cont, false);
    if (inp && inp.value) return { value_after: norm(inp.value) };
    return { value_after: norm(cont.innerText || cont.textContent || "").slice(0, 120) };
  }

  async function pageSetDate(selector, label, values, index, pressEnter, resolveOnly = false) {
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

    function checkDateTarget(el) {
      if (disabled(el) || isPassword(el)) throw new Error("Date input is disabled or protected.");
    }

    function readInputValues(inpList, expectedCount) {
      const count = Math.max(1, Math.min(expectedCount, inpList.length));
      const vals = [];
      for (let i = 0; i < count; i++) {
        checkDateTarget(inpList[i]);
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
      const cands = queryAll(".ant-calendar-picker-container, .ant-picker-dropdown, .el-picker-panel");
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
      checkDateTarget(inp);
      const prev = String(inp.value || "");
      try { inp.focus({ preventScroll: true }); } catch { try { inp.focus(); } catch {} }
      checkDateTarget(inp);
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
      checkDateTarget(inp);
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
      const found = queryAll(selector);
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
      const containers = queryAll('.ant-form-item, .el-form-item, .mtd-form-item, .ud__form-item, [class*="form-item"], [class*="formItem"], fieldset, .form-group');
      for (const cont of containers) {
        const lblEl = cont.querySelector('label, .ant-form-item-label, .el-form-item__label, [class*="label"], legend');
        if (!lblEl) continue;
        const t = norm(lblEl.innerText || lblEl.textContent).replace(/^\*\s*|\s*\*$/g, "").toLowerCase();
        if (t === needle || t.includes(needle)) {
          const foundInputs = Array.from(cont.querySelectorAll('input:not([type="hidden"])')).filter(isVisible);
          if (foundInputs.length) {
            if (resolveOnly) return targetPath(foundInputs.length > 1 ? cont : foundInputs[0]);
            inputs = foundInputs;
            break;
          }
        }
      }
    }
    if (inputs.some(disabled)) return {ok:false, error:"Date input disabled."};
    if (inputs.some(isPassword)) return { ok: false, error: "Password input is not a date." };
    if (!inputs.length) {
      return {
        ok: false,
        set_date: false,
        error_code: "NO_DATE_TARGET",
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
          checkDateTarget(targetInputs[0]);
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
          try {
            try { inp.focus({ preventScroll: true }); } catch { try { inp.focus(); } catch {} }
            checkDateTarget(inp);
            try { inp.click(); } catch {}
            setReactInputValue(inp, valStr, pressEnter !== false);
            try { inp.dispatchEvent(new FocusEvent("blur", { bubbles: false, composed: true })); } catch {}
            try { inp.dispatchEvent(new FocusEvent("focusout", { bubbles: true, composed: true })); } catch {}
          } finally {
            if (wasReadOnly) inp.readOnly = true;
          }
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
            try { setReactInputValue(inp, String(values[i] ?? "").trim(), pressEnter !== false); }
            finally { if (wasRO) inp.readOnly = true; }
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

  function pageSnapshotPage(p) {
    const max = Math.max(1, Math.min(1000, Number(p.max_nodes) || 160));
    const selector = p.root_selector || p.selector;
    const root = selector ? queryAll(selector)[0] : document;
    if (!root) return { ok: false, error: "Page root was not found." };
    const roles = { NAV:"navigation", MAIN:"main", ASIDE:"complementary", DIALOG:"dialog", A:"link",
      BUTTON:"button", SUMMARY:"button", SELECT:"combobox", TEXTAREA:"textbox", TABLE:"table",
      HEADER:"banner", FOOTER:"contentinfo", FORM:"form" };
    const inputRoles = { button:"button", submit:"button", reset:"button", checkbox:"checkbox",
      radio:"radio", range:"slider", number:"spinbutton", search:"searchbox", file:"button" };
    const interactive = new Set(("button link textbox searchbox combobox listbox tab option menuitem menuitemradio " +
      "menuitemcheckbox radio checkbox switch treeitem slider spinbutton scrollbar").split(" "));
    const structural = new Set("navigation main complementary dialog alertdialog heading table grid treegrid banner contentinfo form tablist menu alert region".split(" "));
    const clean = s => String(s || "").replace(/\s+/g," ").trim().slice(0,120);
    const nodes = [];
    let truncated = false;
    const stack = [[root, 0]];
    while (stack.length) {
      const [el, depth] = stack.pop();
      let childDepth = depth;
      if (el.nodeType === 1) {
        const tag = el.tagName.toUpperCase();
        const v = visibilityInfo(el);
        if (v.hidden || (v.transparent && !p.include_hover_actions)) continue;
        const heading = /^H[1-6]$/.test(tag);
        const role = el.getAttribute("role")?.toLowerCase() ||
          (heading ? "heading" : tag === "INPUT" ? inputRoles[el.type] || "textbox" :
            el.hasAttribute("contenteditable") && el.isContentEditable ? "textbox" :
            roles[tag] || (tag !== "IFRAME" && (el.tabIndex >= 0 || el.hasAttribute("onclick")) ? "button" : ""));
        const active = interactive.has(role) && (tag !== "A" || el.hasAttribute("href") || el.tabIndex >= 0);
        const hover = active && p.include_hover_actions && isHoverOnlyInteractive(el);
        if ((active || (!p.interactive_only && structural.has(role))) && (isTrulyVisible(el) || hover)) {
          if (nodes.length >= max) { truncated = true; break; }
          const label = controlLabel(el);
          const fallback = tag === "INPUT" && role === "button" && !isPassword(el) ? el.value :
            hover ? el.textContent : active || role === "heading" || role === "alert" ? visibleText(el) : "";
          const name = clean(label || fallback || el.getAttribute("name") || el.id);
          const item = { depth, role, name };
          if (el.id && el.id !== name && el.id.length <= 64 && ["combobox","listbox","menu"].includes(role)) {
            item.id = el.id;
          }
          if (role === "heading") item.level = Number(el.getAttribute("aria-level") || tag.slice(1)) || 1;
          if (active) {
            item.ref = reference(el, !!hover);
            if (hover) item.hover_only = true;
            if (disabled(el)) item.disabled = true;
            if (tag === "INPUT") item.type = el.type;
            if (["textbox","searchbox","combobox","spinbutton","slider"].includes(role) && el.value != null) {
              item.value = isPassword(el) ? (el.value ? "***" : "") : clean(controlValue(el));
            }
            for (const state of ["expanded","selected","checked"]) {
              const raw = el.getAttribute("aria-" + state);
              if (raw != null) item[state] = raw === "mixed" ? raw : raw === "true";
              else if (state === "checked" && /^(radio|checkbox)$/.test(el.type)) item.checked = el.checked;
              else if (state === "selected" && tag === "OPTION") item.selected = el.selected;
            }
            if (el.hasAttribute("aria-current")) item.current = el.getAttribute("aria-current");
          }
          if (["table","grid","treegrid"].includes(role)) {
            item.rows = Number(el.getAttribute("aria-rowcount")) || el.querySelectorAll("tr,[role=row]").length;
            item.columns = Number(el.getAttribute("aria-colcount")) ||
              el.querySelector("tr,[role=row]")?.querySelectorAll("td,th,[role=gridcell],[role=columnheader]").length || 0;
          }
          nodes.push(item);
          childDepth++;
        }
      }
      const assigned = el.assignedElements?.({ flatten: true });
      const children = assigned?.length ? assigned : (getShadowRoot(el) || el).children;
      for (let i = (children?.length || 0) - 1; i >= 0; i--) stack.push([children[i], childDepth]);
    }
    return { ok: true, nodes, node_count: nodes.length, truncated, title: document.title,
      url: location.href, tab_hidden: Boolean(document.hidden) };
  }

  function pageWait(p) {
    // Use a fresh visibility and text cache on every mutation, not every node.
    const probe = () => windowsGuiDOM("pageWaitForProbe", p.selector, p.text, p.text_gone, p.url_contains);
    const first = probe();
    if (!first.ok || first.matched) return first;
    return new Promise(resolve => {
      let last = first, done = false, timer, deadline, queued = false;
      const observer = new MutationObserver(records => {
        for (const r of records) {
          for (const added of r.addedNodes) {
            if (added.nodeType !== 1) continue;
            if (p.observeFrames && (added.matches("iframe,frame") || added.querySelector("iframe,frame"))) {
              // Ask the host to enumerate the new document once, using the
              // original deadline. A parent cannot inspect a cross-site frame.
              check();
              if (!done) navigate();
              return;
            }
            watchRoots(added);
          }
        }
        if (!queued) { queued = true; queueMicrotask(check); }
      });
      const waiters = p.waitId && (globalThis[Symbol.for("windows-gui.waiters")] ??= new Map());
      const finish = value => {
        if (done) return;
        done = true;
        if (waiters) waiters.delete(p.waitId);
        observer.disconnect();
        clearInterval(timer);
        clearTimeout(deadline);
        for (const event of ["pagehide","beforeunload"]) removeEventListener(event, navigate);
        resolve(value);
      };
      if (waiters) waiters.set(p.waitId, () => finish(last));
      const navigate = () => finish({ ...last, ok: false, error_code: "PAGE_NAVIGATED" });
      const observed = new WeakSet();
      function observe(scope) {
        if (observed.has(scope)) return;
        observed.add(scope);
        observer.observe(scope, { childList: true, subtree: true, attributes: true, characterData: true });
      }
      function watchRoots(root = document) {
        if (root === document) observe(document);
        const shared = windowsGuiDOM("helpers");
        const walk = el => {
          const sr = shared.getShadowRoot(el);
          if (sr) { observe(sr); watchRoots(sr); }
        };
        walk(root);
        for (const el of root.querySelectorAll("*")) walk(el);
      }
      function check() {
        queued = false;
        if (done) return;
        last = probe();
        if (last.matched || !last.ok) finish(last);
      }
      watchRoots();
      for (const event of ["pagehide","beforeunload"]) addEventListener(event, navigate, { once: true });
      timer = setInterval(() => { watchRoots(); check(); }, 500);
      deadline = setTimeout(() => finish(probe()), Math.max(1, p.timeout_ms || 10000));
    });
  }

  const TABLE = 'table,[role="table"],[role="grid"],[role="treegrid"]';
  const ROW = 'tr,[role="row"],.ag-row';
  const CELL = 'th,td,[role="cell"],[role="gridcell"],[role="columnheader"],[role="rowheader"],.ag-cell';
  const LIST_ROW = ROW + ',li,[role="listitem"],[role="option"],[aria-posinset],[data-row-key],[data-row-index],' +
    '.rc-virtual-list-holder-inner > *,.ReactVirtualized__List > * > *';

  function closestOwner(el, selector) {
    for (let parent = parentAcrossShadow(el); parent; parent = parentAcrossShadow(parent)) {
      if (parent.matches(selector)) return parent;
    }
    return null;
  }

  function clipText(text, limit) {
    // Do not leave a dangling high surrogate in JSON returned to Python.
    const value = text.slice(0, limit);
    return /[\uD800-\uDBFF]$/.test(value) ? value.slice(0, -1) : value;
  }

  function cellText(el) {
    return visibleText(el, true).replace(/\s+/g, " ").trim();
  }

  function displayed(el) {
    const v = visibilityInfo(el);
    return el.isConnected && !v.hidden && !v.transparent && (v.sized || v.display === "contents");
  }

  // Pinned AG Grid columns are separate DOM rows in sibling panes. Combine
  // only fragments with the same logical index in this grid and viewport.
  const fragments = new WeakMap();
  function joinPinnedRows(rows) {
    const panes = ".ag-pinned-left-cols-container,.ag-pinned-right-cols-container," +
      ".ag-pinned-left-header,.ag-pinned-right-header";
    if (!rows.some(row => row.closest(panes))) return rows;
    const grids = new Map(), result = [];
    for (const row of rows) {
      const pane = row.closest(panes + ",.ag-center-cols-container,.ag-header-container");
      const index = row.getAttribute("aria-rowindex") || row.getAttribute("row-index");
      if (!pane || index == null) { result.push(row); continue; }
      const owner = row.closest(".ag-body-viewport,.ag-header") || closestOwner(row, TABLE);
      const id = (pane.matches(".ag-header-container,.ag-pinned-left-header,.ag-pinned-right-header") ?
        "header:" : "row:") + index;
      if (!grids.has(owner)) grids.set(owner, new Map());
      const group = grids.get(owner);
      const rank = pane.className.includes("pinned-left") ? 0 : pane.className.includes("pinned-right") ? 2 : 1;
      if (!group.has(id)) {
        group.set(id, row);
        result.push(row);
        fragments.set(row, []);
      }
      const parts = fragments.get(group.get(id));
      parts[rank] = row;
    }
    return result;
  }

  function rowCells(row) {
    return (fragments.get(row) || [row]).flatMap(part => queryAll(CELL, part).filter(el => {
      if (closestOwner(el, ROW) !== part) return false;
      const v = visibilityInfo(el);
      // An empty inline gridcell can have zero width but still owns a column.
      return el.isConnected && !v.hidden && !v.transparent;
    }));
  }

  function headerRow(row, cells) {
    return !!row.closest("thead") || (cells.length > 0 && cells.every(el =>
      el.matches('[role="columnheader"],th:not([scope="row"]):not([scope="rowgroup"]):not([role="rowheader"])')));
  }

  function expandRows(rows, table, left, budget, cellsLeft, positions) {
    const lines = [], carry = new Map();
    const maxCols = 256;
    let width = 0, clipped = false, lastGroup, lastIndex = -1, headerCount = 0;
    // Budget the expansion itself. A single span can describe millions of
    // cells, including empty strings which don't count toward max_chars.
    let available = budget;
    for (const row of rows) {
      if (lines.length - headerCount >= left || lines.length >= cellsLeft) break;
      const cells = rowCells(row);
      const header = lines.length === headerCount && headerRow(row, cells);
      if (header && headerCount >= 32) break;
      if (!header && !available) break;
      const group = row.closest('thead,tbody,tfoot,[role="rowgroup"]') || table;
      if (lastGroup !== group) carry.clear();
      lastGroup = group;
      // A hidden row or a gap in ARIA indices still consumes its span.
      const rowIndex = Number(row.getAttribute("aria-rowindex")) || positions.get(row);
      const distance = Math.max(1, rowIndex - lastIndex);
      lastIndex = rowIndex;
      const line = [];
      const place = (col, text) => {
        if (text.length > available) clipped = true;
        line[col] = clipText(text, available);
        available -= line[col].length;
      };
      for (const [col, span] of carry) {
        if (span.left >= distance) place(col, span.text);
        span.left -= distance;
        if (span.left <= 0) carry.delete(col);
      }
      let col = Math.max(0, (Math.floor(Number(row.getAttribute("aria-colindex"))) || 1) - 1);
      for (const cell of cells) {
        const raw = key => Number(cell.getAttribute("aria-" + key) || cell.getAttribute(key));
        const across = Math.max(1, Math.floor(raw("colspan")) || 1);
        const down = (cell.getAttribute("aria-rowspan") ?? cell.getAttribute("rowspan")) === "0" ? Infinity :
          Math.max(1, Math.floor(raw("rowspan")) || 1);
        const explicit = Math.floor(raw("colindex"));
        if (explicit > 0) col = Math.max(col, explicit - 1);
        while (line[col] !== undefined) col++;
        if (col + across > maxCols) clipped = true;
        if (col >= maxCols) break;
        const text = cellText(cell);
        for (let i = 0; i < across && col < maxCols; i++, col++) {
          place(col, text);
          if (down > 1) carry.set(col, {text, left:down - 1});
        }
      }
      if (Math.max(width, line.length) * (lines.length + 1) > cellsLeft) break;
      if (header) headerCount++;
      width = Math.max(width, line.length);
      lines.push(line);
    }
    const rectangular = lines.map(line => Array.from({length:width}, (_, i) => line[i] ?? ""));
    return {lines:rectangular, clipped, headerCount, cellCount:lines.length * Math.max(1, width)};
  }

  function pageExtractTables(p) {
    const scope = p.selector ? queryAll(p.selector) : [document];
    if (!scope.length) return {ok:false, error_code:"NOT_FOUND", error:"No matching table or container. Omit selector to read all tables and ARIA grids."};
    const tables = [], seen = new Set();
    const limit = Math.max(1, Math.min(100, p.limit || 30));
    let left = Math.max(1, Math.min(5000, p.max_items || 500));
    let budget = Math.max(1, Math.min(200000, p.max_chars || 30000));
    let truncated = false, cellsLeft = 60000;
    for (const root of scope) {
      const sources = root.matches?.(TABLE) ? [root] : queryAll(TABLE, root);
      if (!root.matches?.(TABLE)) {
        // Some ARIA row groups omit their enclosing grid.
        for (const row of queryAll('[role="row"]', root)) {
          if (!closestOwner(row, TABLE)) {
            const group = row.closest('[role="rowgroup"]') || parentAcrossShadow(row);
            if (group && !sources.includes(group)) sources.push(group);
          }
        }
      }
      for (const table of sources) {
        if (seen.has(table) || !displayed(table)) continue;
        seen.add(table);
        if (tables.length >= limit || !left || !budget || !cellsLeft) { truncated = true; break; }
        const allRows = joinPinnedRows(queryAll(ROW, table).filter(row => {
          const owner = closestOwner(row, TABLE);
          return owner === table || (!owner &&
            (row.closest('[role="rowgroup"]') || parentAcrossShadow(row)) === table);
        }));
        const positions = new Map(allRows.map((row, i) => [row, i + 1]));
        const rows = allRows.filter(displayed);
        const {lines, clipped, headerCount, cellCount} = expandRows(rows, table, left, budget, cellsLeft, positions);
        cellsLeft -= cellCount;
        const headers = headerCount ? lines[0].map((_, i) =>
          [...new Set(lines.slice(0, headerCount).map(line => line[i]).filter(Boolean))].join(" / ")) : [];
        const data = [];
        let limited = clipped || lines.length < rows.length;
        for (const line of [headers, ...lines.slice(headerCount)]) {
          if (line !== headers && !budget) { limited = true; break; }
          for (let i = 0; i < line.length; i++) {
            if (line[i].length > budget) limited = true;
            line[i] = clipText(line[i], budget);
            budget -= line[i].length;
          }
          if (line !== headers) data.push(line);
        }
        const count = rows.length - headerCount;
        const declared = Number(table.getAttribute("aria-rowcount"));
        if (declared > count + headerCount) limited = true;
        tables.push({headers, rows:data, total_rows:count, truncated:limited,
          ...(declared > 0 ? {declared_rows:declared} : {})});
        left -= data.length;
        if (limited) truncated = true;
      }
    }
    return {ok:true, tables, table_count:tables.length, truncated, tab_hidden:document.hidden,
      ...(truncated ? {hint:"Increase max_items/max_chars or use scroll_collect on a virtual container."} : {})};
  }

  function scrollTarget(p) {
    const root = p.selector ? queryAll(p.selector)[p.index || 0] : document;
    if (!root || (root !== document && !displayed(root))) return null;
    const scrollable = el => el.clientHeight > 0 && el.scrollHeight > el.clientHeight + 1 &&
      (el === document.scrollingElement || /^(auto|scroll|overlay|hidden)$/.test(getComputedStyle(el).overflowY));
    if (root !== document && scrollable(root)) return {el:root, scope:root};
    let best, bestScore = -1;
    for (const el of queryAll("*", root)) {
      if (!scrollable(el) || !displayed(el)) continue;
      const list = el.matches('[role="grid"],[role="list"],[role="listbox"],.ag-body-viewport,.rc-virtual-list-holder') ||
        el.querySelector(LIST_ROW);
      const score = (list ? 100 : 0) + (el === document.scrollingElement ? 0 : 150) +
        Math.min(9, el.scrollHeight / el.clientHeight);
      if (score > bestScore) { best = el; bestScore = score; }
    }
    if (best) return {el:best, scope:best};
    if (root !== document) {
      for (let el = parentAcrossShadow(root); el; el = parentAcrossShadow(el)) {
        if (scrollable(el)) return {el, scope:root};
      }
      return {el:root, scope:root};
    }
    const list = queryAll(TABLE + ',ul,ol,[role="list"],[role="listbox"]').find(displayed);
    return list ? {el:list, scope:list} : null;
  }

  function renderedItems(scope, scroller, maxRows) {
    const box = scroller.getBoundingClientRect();
    const top = scroller === document.scrollingElement ? 0 : box.top + scroller.clientTop;
    const bottom = top + scroller.clientHeight;
    let rows = queryAll(LIST_ROW, scope).filter(displayed);
    if (!rows.length) {
      // Plain recycled divs often sit inside a translated inner spacer.
      let parent = scope;
      for (let depth = 0; depth < 6; depth++) {
        const root = getShadowRoot(parent) || parent;
        rows = Array.from(root.children || []).filter(displayed);
        if (rows.length !== 1 || !rows[0].children.length) break;
        parent = rows[0];
      }
    }
    rows = joinPinnedRows(rows);
    const roots = new Set(rows), items = [];
    for (const row of rows) {
      let nested = false;
      for (let el = parentAcrossShadow(row); el && el !== scope; el = parentAcrossShadow(el)) {
        if (roots.has(el)) { nested = true; break; }
      }
      if (nested) continue;
      const bounds = row.getBoundingClientRect();
      if (bounds.height && (bounds.bottom <= top || bounds.top >= bottom)) continue;
      const cells = row.matches(ROW) ? rowCells(row) : [];
      if (headerRow(row, cells)) continue;
      const value = cells.length ? cells.slice(0, 256).map(cellText) : cellText(row);
      const empty = typeof value === "string" ? !value : !value.some(Boolean);
      const id = ["aria-rowindex", "aria-posinset", "data-row-key", "row-index"]
        .map(attr => row.getAttribute(attr)).find(v => v != null && v !== "");
      // A stable position distinguishes even completely identical rows.
      // Do not trust data-index/data-row-index: they may only be pool slots.
      const position = Math.round(bounds.top - top + scroller.scrollTop);
      const hash = JSON.stringify(value);
      const key = id != null ? "id:" + id :
        bounds.height ? "pos:" + position : "text:" + hash;
      const loading = !!row.closest('[aria-busy="true"]') ||
        /^(?:loading|正在加载|加载中)[.。…]*$/i.test(Array.isArray(value) ? value.join("").trim() : value);
      // Empty busy rows must stay in the pending sample. Wait briefly for
      // empty data slots, retaining intentional blanks in structured grids.
      if (empty && !loading && !cells.length && id == null &&
          !row.matches("[data-index],[data-row-index]")) continue;
      items.push({key, hash, value, empty, loading, node:row, top:bounds.top});
      if (items.length >= 5001) break;
    }
    // Pools may reuse slots in a circular order unrelated to the DOM order.
    return items.sort((a, b) => a.top - b.top).slice(0, maxRows);
  }

  async function pageScrollCollect(p) {
    const start = performance.now();
    const cap = Math.max(1, Math.min(5000, p.max_items || 500));
    const maxSteps = Math.max(1, Math.min(300, p.max_steps || 60));
    const end = start + Math.max(1, Math.min(30000, p.timeout_ms || 15000));
    let budget = Math.max(1, Math.min(200000, p.max_chars || 30000));
    const target = scrollTarget(p);
    if (!target) return {ok:false, error_code:"NOT_FOUND", error:"Specify the scrolling list's selector."};
    const {el, scope} = target;
    const original = el.scrollTop;
    const items = [], seen = new Map();
    let steps = 0, stop = "max_steps", incomplete = false;
    const move = top => {
      const previous = el.scrollTop;
      el.scrollTo({top, behavior:"instant"});
      // In a hidden document Chromium can defer scroll events until activation.
      // Notify scroll-driven lists without bringing the tab to the foreground.
      if (document.hidden && el.scrollTop !== previous) {
        const wholePage = el === document.scrollingElement;
        (wholePage ? document : el).dispatchEvent(new Event("scroll", {bubbles:wholePage}));
      }
    };
    let resume;
    const pause = ms => new Promise(resolve => {
      const timer = setTimeout(resolve, Math.max(0, Math.min(ms, end - performance.now())));
      resume = () => { clearTimeout(timer); resolve(); };
    });
    const key = Symbol.for("windows-gui.collect");
    const active = globalThis[key] ||= new WeakMap();
    if (active.has(el)) return {ok:false,error_code:"COLLECTION_BUSY",error:"This list is already being read."};
    const ticket = {cancelled:false};
    active.set(el, ticket);
    const controllers = globalThis[Symbol.for("windows-gui.collect.cancel")] ||= new Map();
    if (p.collectionId) controllers.set(p.collectionId, () => { ticket.cancelled = true; resume?.(); });
    const ready = () => !ticket.cancelled && el.isConnected && scope.isConnected && performance.now() < end;
    const snap = getComputedStyle(el).scrollSnapType !== "none";
    const oldSnap = [el.style.getPropertyValue("scroll-snap-type"), el.style.getPropertyPriority("scroll-snap-type")];
    try {
      if (snap) el.style.setProperty("scroll-snap-type", "none", "important");
      // If the list starts in the middle, don't record that page before
      // the framework has actually repainted the first viewport.
      let previous = [];
      const sample = () => windowsGuiDOM("renderedItems", scope, el, cap + 1);
      if (original && ready()) {
        const initial = sample();
        if (!Array.isArray(initial)) return initial;
        previous = initial;
        move(0);
        if (!document.hidden) await pause(42);
      }
      collect: while (steps < maxSteps && ready()) {
        steps++;
        // Re-enter the shared function with fresh visibility/text caches.
        // A recycled DOM node can represent a new row after each scroll.
        let rows, fresh = false, pending = false, lastSignature, quiet = 0;
        const until = Math.min(end, performance.now() + 950);
        const prior = new Map(previous.map(row => [row.key, row.hash]));
        const slots = new Map(previous.map(row => [row.node, row]));
        const grace = performance.now() + 350;
        do {
          rows = sample();
          if (!Array.isArray(rows)) return rows;
          fresh = rows.some(row => !prior.has(row.key));
          // Renderers often recycle a slot by changing the logical index
          // first, leaving its old text or a loading placeholder for a tick.
          pending = rows.some(row => row.loading ||
            (prior.has(row.key) && prior.get(row.key) !== row.hash));
          // A subset of slots can lag behind the rest. Compare each slot
          // independently, and bound the wait for genuinely repeated text.
          const unchanged = rows.some(row => {
            const old = slots.get(row.node);
            return row.empty || (old && old.key !== row.key && old.hash === row.hash);
          });
          const signature = JSON.stringify(rows.map(r => [r.key, r.hash]));
          if (lastSignature !== signature) {
            lastSignature = signature;
            quiet = performance.now();
          }
          if (fresh && !pending && (document.hidden || performance.now() - quiet >= 75) &&
              (!unchanged || performance.now() >= grace)) break;
          if (performance.now() >= until || !ready()) break;
          // In a hidden tab timers can share a one-second wakeup. Let
          // outstanding renderer timers run before checking these slots.
          await pause(document.hidden ? 380 : 28);
        } while (ready());
        if ((!fresh && (previous.length || steps > 1)) || pending) incomplete = true;
        if (!ready()) break;
        const here = el.scrollTop;
        if (here >= el.scrollHeight - el.clientHeight - 1) {
          // Give append-on-demand lists a chance to extend, and sample the
          // final viewport again in case its contents arrived after its IDs.
          const settleUntil = Math.min(end, performance.now() + 450);
          do {
            await pause(75);
          } while (ready() && performance.now() < settleUntil && el.scrollHeight - el.clientHeight <= here + 1);
          if (!ready()) break;
          const settled = sample();
          if (!Array.isArray(settled)) return settled;
          if (settled.length) rows = settled;
        }
        previous = rows;
        for (const {key, value, loading} of rows) {
          if (loading) { incomplete = true; continue; }
          const idx = seen.get(key);
          if (idx == null && items.length >= cap) { stop = "max_items"; break collect; }
          const size = x => typeof x === "string" ? x.length : x.reduce((sum, s) => sum + s.length, 0);
          const change = size(value) - (idx == null ? 0 : size(items[idx]));
          if (change > budget) { stop = "max_chars"; break collect; }
          if (idx == null) {
            seen.set(key, items.length);
            items.push(value);
          } else {
            items[idx] = value;
          }
          budget -= change;
        }
        if (here >= el.scrollHeight - el.clientHeight - 1) {
          stop = incomplete ? "stalled" : "end"; break;
        }
        if (items.length >= cap) { stop = "max_items"; break; }
        if (steps >= maxSteps || !ready()) break;
        // Keep overlapping rows, including when the viewport is not a whole
        // multiple of the row height. Use scrollTop, never a wheel event.
        move(Math.min(el.scrollHeight - el.clientHeight, here + Math.max(1, Math.floor(el.clientHeight * .75))));
        if (!document.hidden) await pause(42);
        if (el.scrollTop - here > el.clientHeight + 1) incomplete = true;
        if (el.scrollTop <= here && ready()) { stop = "stalled"; break; }
      }
      if (ticket.cancelled) stop = "cancelled";
      else if (!el.isConnected || !scope.isConnected) stop = "detached";
      else if (performance.now() >= end) stop = "timeout";
    } finally {
      try {
        if (el.isConnected && el.scrollTop !== original) {
          move(original);
          // Re-enabling snap while the old pool is still at the last page
          // can move us back to the bottom.
          // Restoration has a small independent budget even on Esc/timeout.
          if (snap && !document.hidden) await new Promise(resolve => setTimeout(resolve, 150));
        }
      } finally {
        if (snap && el.style.getPropertyValue("scroll-snap-type") === "none") {
          el.style.setProperty("scroll-snap-type", ...oldSnap);
        }
        if (p.collectionId) controllers.delete(p.collectionId);
        active.delete(el);
      }
    }
    const restored = el.isConnected && Math.abs(el.scrollTop - original) < 1;
    if (!restored && stop === "end") stop = "restore_failed";
    return {ok:true, items, total_items:items.length, steps, stop_reason:stop,
      truncated:stop !== "end", restored,
      elapsed_ms:Math.round(performance.now() - start), tab_hidden:document.hidden};
  }

  function pageFingerprint() {
    // Opt-in only. Neither form values nor the raw URL are part of the public diff.
    const key = Symbol.for("windows-gui.diff.ids");
    const ids = globalThis[key] ||= {nodes:new WeakMap(), next:1};
    const dialogs = [], errors = new Set(), toasts = new Set();
    const descriptions = new Set(), fallback = new Set();
    const dialog = 'dialog[open],[role="dialog"],[role="alertdialog"]';
    const modal = dialog + ',[aria-modal="true"],.modal.show,.ant-modal,.el-dialog,.MuiDialog-paper';
    const invalid = '[aria-invalid="true"],[aria-invalid="grammar"],[aria-invalid="spelling"]';
    const validation = '.error,.error-message,.field-error,.validation-error,.invalid-feedback,' +
      '.ant-form-item-explain-error,.el-form-item__error,.MuiFormHelperText-root.Mui-error,[data-error]';
    const toast = '[role="alert"],[role="status"],.toast,.alert,.ant-message-notice,.ant-notification-notice,' +
      '.el-message,.el-notification,.MuiSnackbar-root,[data-toast]';
    const text = el => clipText(cellText(el), 512);
    const add = (set, el) => {
      if (!el || set.size >= 32 || !displayed(el) || isPassword(el)) return;
      const value = text(el);
      if (value) set.add(value);
    };
    for (const el of queryAll([modal, invalid, validation, toast, "[aria-describedby]"].join(","))) {
      if (!displayed(el)) continue;
      if (el.matches(dialog) || (el.matches(modal) && !closestOwner(el, modal) &&
          !queryAll(dialog, el).some(displayed))) {
        if (!ids.nodes.has(el)) ids.nodes.set(el, performance.timeOrigin + ":" + ids.next++);
        dialogs.push(ids.nodes.get(el));
      }
      if (el.matches(validation)) add(errors, el);
      const explicit = el.getAttribute("aria-errormessage");
      const description = el.getAttribute("aria-describedby");
      if (explicit && el.matches(invalid)) {
        for (const id of explicit.split(/\s+/)) if (id) add(errors, el.getRootNode().getElementById(id));
      }
      if (description) {
        for (const id of description.split(/\s+/)) {
          if (!id) continue;
          const node = el.getRootNode().getElementById(id);
          add(descriptions, node);
          if (!explicit && el.matches(invalid)) add(fallback, node);
        }
      }
      if (el.matches(toast) && !closestOwner(el, toast)) add(toasts, el);
    }
    const current = {url:location.href, dialogs, errors:[...errors], toasts:[...toasts],
      descriptions:[...descriptions], fallback:[...fallback]};
    return {ok:true, fingerprint:current};
  }

  async function pageCommand(action, p) {
    const sel = p.selector || "";
    const idx = Math.max(0, Number(p.index) || 0);
    const byRef = /^@e\d+$/.test(sel);
    const node = byRef ? resolveRef(sel)[0] : null;
    if (byRef && !node && action !== "wait_for") {
      return { ok: false, error_code: "STALE_REF", error: "Reference expired. Take a fresh snapshot_page." };
    }
    if (action === "extract_tables") return pageExtractTables(p);
    if (action === "scroll_collect") return pageScrollCollect(p);
    if (action === "_fingerprint") return pageFingerprint();
    if (action === "snapshot_page") return pageSnapshotPage(p);
    if (action === "snapshot_form") return pageSnapshotForm(sel, p.limit, true);
    if (action === "query_selector") return pageQuerySelector(sel, p.limit, true);
    if (action === "get_text") return pageGetText(sel, p.include_links !== false, p.max_chars);
    if (action === "wait_for") {
      if (p.probe_only) return pageWaitForProbe(sel, p.text, p.text_gone, p.url_contains);
      const result = await pageWait(p);
      if (p.notifyWait && (result.error_code === "PAGE_NAVIGATED" || (result.matched && p.positiveWait))) {
        chrome.runtime.sendMessage({ type:"wgui_frame_match", waitId:p.waitId, result }).catch(() => {});
      }
      return result;
    }
    if (node && !isTrulyVisible(node) && !(action === "click" && isHoverOnlyInteractive(node))) {
      return { ok:false, error_code:"STALE_REF", error:"The referenced control is hidden. Refresh snapshot_page." };
    }
    if (node && disabled(node)) return { ok:false, error:"Target disabled." };
    if (node && isPassword(node)) return { ok: false, error: "Password entry requires human input." };
    if (action === "click") return pageClickSelector(sel, idx, true);
    if (action === "fill") return { ...await pageFillSelector(sel, p.text, p.clear !== false, !!p.press_enter, idx, p.blur ?? null),
      tab_hidden:Boolean(document.hidden) };
    if (action === "set_date") {
      const dates = Array.isArray(p.text) ? p.text : String(p.text).split(/\s*(?:~|至|\bto\b)\s*/i);
      return pageSetDate(sel, p.label, dates, idx, p.press_enter !== false);
    }
    if (action === "select_option") {
      const opt = p.option_text ?? p.text;
      const opts = Array.isArray(opt) ? opt : [opt];
      const prep = pagePrepareSelectTrigger(sel, p.label, idx, opts, p.multiple || opts.length > 1, p.exact);
      if (!prep.ok || prep.native_done) return prep;
      const trigger = window.__wguiLastSelectTrigger;
      if (!prep.already_open) {
        const delivery = pageFinishRefClick(prep.ref, true);
        if (!delivery.ok) return delivery;
      }
      const selected = [];
      for (const label of opts) {
        let found;
        for (let i = 0; i < 22; i++) {
          found = windowsGuiDOM("pageFindPortalOption", label, p.exact, prep.ref);
          if (!found.ok) return {...found, selected};
          if (found.found) break;
          if (window.__wguiLastSelectTrigger !== trigger) return {ok:false,error:"Selection interrupted."};
          if (i === 5 && prep.has_search_input) windowsGuiDOM("pageFilterSelectInput",label, prep.ref);
          await new Promise(resolve => setTimeout(resolve, 100));
        }
        if (!found?.found) return { ok:false, error:"Option not found", selected };
        if (window.__wguiLastSelectTrigger !== trigger || !window.__wguiLastSelectOption?.isConnected) {
          return {ok:false, error_code:"STALE_REF"};
        }
        const delivery = pageFinishRefClick(found.ref, true);
        if (!delivery.ok) return {...delivery, selected};
        selected.push(found.text);
      }
      return { ok:true, selected, ...pageReadSelectValue() };
    }
    return { ok: false, error: "Unsupported frame action." };
  }

  const actions = { pageCommand, renderedItems, pageFingerprint, pageFinishRefClick, pageResolveTarget, pageFileHandle, pageQuerySelector, pageSnapshotForm, pageWaitForProbe, pageGetText,
    pageClickSelector, pageClickText, pageFillSelector, pageSetDate,
    pagePrepareSelectTrigger, pageFindPortalOption, pageReadSelectValue, pageFilterSelectInput };
  try {
    const result = actions[method](...args);
    return result instanceof Promise ? result.catch(e => ({ ok: false, error: String(e.message || e) })) : result;
  } catch (e) {
    return { ok: false, error: String(e.message || e) };
  }
}
