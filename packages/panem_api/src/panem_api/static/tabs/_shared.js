// Small helpers shared by every dashboard tab module under `tabs/*.js`.
// Unlike `work.js`/`crime.js` (standalone pages, each intentionally
// self-contained/copy-paste per their own docstrings), the tabs all live
// inside one shell (`app.js`) that already imports them, so a shared
// module here is worth the coupling.
//
// Every importer uses a static `import ... from "./_shared.js?v=N"` (or
// `"./tabs/_shared.js?v=N"` from `app.js`) rather than a bare specifier --
// this file is fetched as its own URL by the browser's module loader,
// independently of whatever cache-busting the *importing* file's own URL
// carries, and Discord's Activity iframe embedding is known to cache
// static assets aggressively at its proxy layer regardless of this
// server's own response headers. Bump the `?v=` literal in every one of
// those import statements any time this file's exports change -- a stale
// cached copy missing a new export surfaces as "The requested module
// './_shared.js' does not provide an export named '...'" in whichever
// tabs import it, exactly the bug this convention exists to prevent.

// Dashboard error responses carry the service layer's raw `reason_key`
// (e.g. "bail_insufficient_funds") as `detail` -- the same key `strings.py`
// looks up for a Discord reply, reused here rather than a second set of
// messages (see dashboard_routes.py's `_http_from_service_error`). Turning
// underscores into spaces is a cheap, generic readability pass so every
// tab's error text is presentable without hand-writing a translation for
// each one.
//
// `detail` isn't always that string, though: a request FastAPI itself
// rejects before reaching a route (e.g. a non-numeric character id in the
// URL, which happens if a tab fires a request with no character selected)
// comes back with `detail` as a *list* of `{loc, msg, type}` validation-
// error objects, not a string. The old `typeof text === "string" ? ... :
// text` fallback returned that list/object as-is, and `new Error(...)`
// coerces a non-string argument with `String(...)` -- for a plain object
// or an array of them, that's the ever-informative "[object Object]".
// Always return a string (or a falsy value the caller's own `||` fallback
// catches) instead.
// Turns a raw reason key/message into a complete sentence -- capitalized,
// ending in a period -- rather than the bare lowercase fragment `strings.py`
// keys are written as. Every error surface in the dashboard (`.result-line`,
// `.tab-status.error`) reads a message that passed through this, so it's
// the one place this polish needs to happen.
function toSentence(text) {
  const trimmed = text.trim();
  if (!trimmed) return trimmed;
  const capitalized = trimmed[0].toUpperCase() + trimmed.slice(1);
  return /[.!?]$/.test(capitalized) ? capitalized : `${capitalized}.`;
}

function humanize(text) {
  if (typeof text === "string") return toSentence(text.replaceAll("_", " "));
  if (Array.isArray(text)) {
    const messages = text
      .map((item) => (item && typeof item.msg === "string" ? item.msg : null))
      .filter((msg) => msg !== null);
    if (messages.length > 0) return toSentence(messages.join("; "));
  }
  return undefined;
}

export async function fetchJson(path, options) {
  const response = await fetch(path, options);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(
      humanize(body.detail) || `The server didn't explain what went wrong (HTTP ${response.status}).`
    );
  }
  return body;
}

// Sets a `.tab-status` element's text and toggles its `.error` class to
// match -- the neoclassical dashboard styles a genuine failure (a red
// accent, a small mark) differently from the same element's ordinary
// "Loading…"/empty-state text, so every "Could not load ..." catch block
// should go through this instead of a bare `el.textContent = ...`
// assignment that would leave a stale `.error` class in place (or miss
// applying one) across the element's other, non-error states.
export function setStatusText(el, text, { error = false } = {}) {
  el.textContent = text;
  el.classList.toggle("error", error);
}

const MENU_GAP = 4;

// `position: fixed` is normally relative to the viewport -- *unless* an
// ancestor has a `transform`/`perspective`/`filter`/`backdrop-filter`/
// `will-change` (of one of those) or a `contain` that includes layout or
// paint, any of which makes CSS treat that ancestor's own box as the
// containing block for fixed (and absolute) descendants instead, per
// spec. Every `.panel` in this app sets `backdrop-filter: blur(...)`, so
// without accounting for this, `menuEl.style.top = "0px"` here doesn't
// land at the true viewport's top edge -- it lands at the *panel's* top
// edge, which can itself be scrolled well above or below the visible
// area. Returns that ancestor, or `null` if none exists (meaning the
// viewport itself really is the containing block, same as a plain page).
function findFixedContainingBlock(el) {
  let node = el.parentElement;
  while (node) {
    const cs = getComputedStyle(node);
    if (
      cs.transform !== "none" ||
      cs.perspective !== "none" ||
      cs.filter !== "none" ||
      cs.backdropFilter !== "none" ||
      /transform|perspective|filter/.test(cs.willChange) ||
      /layout|paint|strict|content/.test(cs.contain)
    ) {
      return node;
    }
    node = node.parentElement;
  }
  return null;
}

// Pins a `.custom-select-menu`-style popup (already unhidden, so it has
// a real measurable size) to explicit, clamped viewport pixel
// coordinates via `position: fixed`, instead of the CSS `top: calc(100%
// + 4px)` / `.open-up`'s `bottom: calc(100% + 4px)` anchoring this used
// before. That anchoring assumed `getBoundingClientRect()` and `window.
// innerHeight`/`innerWidth` describe the same visible area a CSS
// percentage/calc() anchor resolves against -- true in an ordinary page,
// but Discord's Activity iframe embedding doesn't reliably hold that
// assumption (the same reason a native `<select>` popup is unusable
// here to begin with, per this module's own long-standing note on
// `dropdown()` below): a menu that picked "open upward, CSS handles the
// rest" could still render with its top edge above the visible area in
// a real Activity even though the exact same layout looked fine in an
// ordinary desktop browser tab. Computing the final box from measured
// rects and clamping it into `[0, innerHeight]`/`[0, innerWidth]`
// ourselves, then applying it as fixed pixel coordinates, means the menu
// can only ever end up inside the viewport this code can actually see --
// nothing is left for a CSS anchor to get wrong relative to some other
// notion of "the viewport."
function positionMenu(anchorEl, menuEl) {
  menuEl.style.maxHeight = "";
  menuEl.style.position = "fixed";
  const anchorRect = anchorEl.getBoundingClientRect();
  // The CSS's `min-width: 100%` means "100% of the containing block,"
  // which silently switches from "the toggle's own width" to "the whole
  // viewport's width" the moment `position` above becomes `fixed` --
  // pinning it in pixels up front sidesteps that percentage entirely
  // (and has to happen before the measurement below, since it can change
  // the menu's actual rendered width).
  menuEl.style.minWidth = `${anchorRect.width}px`;
  const menuRect = menuEl.getBoundingClientRect();
  const viewportHeight = window.innerHeight;
  const viewportWidth = window.innerWidth;

  const spaceBelow = viewportHeight - anchorRect.bottom;
  const spaceAbove = anchorRect.top;
  let top;
  if (menuRect.height <= spaceBelow - MENU_GAP) {
    top = anchorRect.bottom + MENU_GAP;
  } else if (menuRect.height <= spaceAbove - MENU_GAP) {
    top = anchorRect.top - MENU_GAP - menuRect.height;
  } else if (spaceBelow >= spaceAbove) {
    const clamped = Math.max(0, spaceBelow - MENU_GAP);
    menuEl.style.maxHeight = `${clamped}px`;
    top = anchorRect.bottom + MENU_GAP;
  } else {
    const clamped = Math.max(0, spaceAbove - MENU_GAP);
    menuEl.style.maxHeight = `${clamped}px`;
    top = anchorRect.top - MENU_GAP - clamped;
  }
  // Belt-and-suspenders: whatever the branch above computed, never let
  // the final box actually land outside the viewport -- re-measuring
  // after `maxHeight` is applied would be the "proper" way to get an
  // exact height, but clamping `top` directly against the viewport using
  // the (possibly still slightly stale) `menuRect.height` is simpler and
  // every bit as effective at guaranteeing the visible result.
  top = Math.max(0, Math.min(top, viewportHeight - menuRect.height));

  let left = anchorRect.left;
  if (left + menuRect.width > viewportWidth) {
    left = anchorRect.right - menuRect.width;
  }
  left = Math.max(0, left);

  // `top`/`left` above are true viewport coordinates; convert them into
  // whatever box this menu's `position: fixed` actually resolves
  // against (see `findFixedContainingBlock`) before writing them out, so
  // the rendered result still lands at that same viewport position
  // either way.
  const containingBlock = findFixedContainingBlock(menuEl);
  if (containingBlock) {
    const containingRect = containingBlock.getBoundingClientRect();
    top -= containingRect.top;
    left -= containingRect.left;
  }

  menuEl.style.top = `${top}px`;
  menuEl.style.left = `${left}px`;
}

// A hand-rolled dropdown standing in for a native <select> -- Discord
// scales/transforms an Activity's iframe content for its own embedding,
// which is known to break Chromium's native select-popup positioning in
// that context (the popup either fails to open or renders somewhere
// invisible/unclickable). This mimics just enough of <select>'s surface
// (a `value` getter/setter, a `disabled` setter, a real "change" event)
// that call sites barely have to change: swap `el("select", {})` for
// `dropdown()`, and repeated `.append(el("option", {value}, label))`
// calls for one `.setOptions([{value, label}, ...])` call.
export function dropdown(initialOptions) {
  const wrapper = el("div", { class: "custom-select" });
  const toggle = el("button", { type: "button", class: "custom-select-toggle" });
  const menu = el("ul", { class: "custom-select-menu" });
  menu.hidden = true;
  wrapper.append(toggle, menu);

  let opts = [];
  let current = "";

  function close() {
    menu.hidden = true;
  }

  function renderMenu() {
    menu.innerHTML = "";
    for (const opt of opts) {
      const button = el(
        "button",
        {
          type: "button",
          class: opt.value === current ? "active" : "",
          onclick: () => {
            current = opt.value;
            toggle.textContent = opt.label;
            close();
            wrapper.dispatchEvent(new Event("change"));
          },
        },
        opt.label
      );
      menu.append(el("li", {}, button));
    }
  }

  toggle.addEventListener("click", () => {
    if (toggle.disabled) return;
    const opening = menu.hidden;
    menu.hidden = !menu.hidden;
    if (!opening) return;
    positionMenu(toggle, menu);
  });
  document.addEventListener("click", (event) => {
    if (!menu.hidden && !event.composedPath().includes(wrapper)) close();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") close();
  });

  Object.defineProperty(wrapper, "value", {
    get: () => current,
    set(v) {
      current = String(v);
      const match = opts.find((o) => o.value === current);
      toggle.textContent = match ? match.label : "";
      renderMenu();
    },
  });
  Object.defineProperty(wrapper, "disabled", {
    get: () => toggle.disabled,
    set(v) {
      toggle.disabled = v;
    },
  });

  wrapper.setOptions = (entries) => {
    opts = entries.map((entry) => ({ value: String(entry.value), label: entry.label }));
    if (!opts.some((o) => o.value === current)) {
      current = opts.length > 0 ? opts[0].value : "";
    }
    const match = opts.find((o) => o.value === current);
    toggle.textContent = match ? match.label : "No options";
    toggle.disabled = opts.length === 0;
    renderMenu();
  };

  if (initialOptions) wrapper.setOptions(initialOptions);
  return wrapper;
}

// A free-typed, narrow-as-you-type combobox standing in for a plain text
// input when there's a known (possibly long) list of valid values -- e.g.
// "pick a good by name" instead of asking a player to type an opaque good
// id from memory (`tabs/social.js`'s trade-offer form used to be exactly
// that: a raw "Good id" text box). A native `<datalist>` would be the
// obvious choice, but it's exactly the kind of browser-native popup
// `dropdown()`'s own comment above already warns breaks inside Discord's
// Activity iframe scaling, so this is hand-rolled the same way: a
// `position: relative` wrapper, a real `<input>` the player types into,
// and a `.custom-select-menu`-styled `<ul>` filtered to whatever
// substring-matches the typed text, reusing `dropdown()`'s open-up-or-
// clamp viewport logic verbatim. Exposes the same `value`/`disabled`
// getter-setter and `setOptions()`/"change" surface as `dropdown()`, so
// a call site looks almost the same either way.
export function searchableCombobox(initialOptions, { placeholder } = {}) {
  const wrapper = el("div", { class: "custom-select searchable-combobox" });
  const input = el("input", {
    type: "text",
    class: "search-input",
    placeholder: placeholder || "Type to search...",
    autocomplete: "off",
  });
  const menu = el("ul", { class: "custom-select-menu" });
  menu.hidden = true;
  wrapper.append(input, menu);

  let opts = [];
  let current = "";

  function close() {
    menu.hidden = true;
  }

  function matchByValue(value) {
    return opts.find((o) => o.value === value);
  }

  function renderMenu(query) {
    const q = (query || "").toLowerCase().trim();
    const visible = q ? opts.filter((o) => o.label.toLowerCase().includes(q)) : opts;
    menu.innerHTML = "";
    if (visible.length === 0) {
      menu.append(el("li", { class: "custom-select-empty" }, "No matches"));
      return;
    }
    for (const opt of visible) {
      const button = el(
        "button",
        {
          type: "button",
          class: opt.value === current ? "active" : "",
          onclick: () => {
            current = opt.value;
            input.value = opt.label;
            close();
            wrapper.dispatchEvent(new Event("change"));
          },
        },
        opt.label
      );
      menu.append(el("li", {}, button));
    }
  }

  function open() {
    menu.hidden = false;
    renderMenu(input.value);
    positionMenu(input, menu);
  }

  input.addEventListener("focus", () => {
    if (!input.disabled) open();
  });
  input.addEventListener("input", () => {
    // Typing again after a selection (or from scratch) clears the
    // stored value until the text matches a real option again --
    // otherwise the submitted id and the visibly displayed text could
    // silently disagree.
    const match = matchByValue(current);
    if (!match || match.label !== input.value) current = "";
    if (menu.hidden) open();
    else renderMenu(input.value);
  });
  input.addEventListener("blur", () => {
    // Deferred so a menu-option's own click (which blurs this input
    // first, per standard mousedown-before-click ordering) still lands
    // and sets `current` before this runs.
    setTimeout(() => {
      const match = matchByValue(current);
      input.value = match ? match.label : "";
    }, 150);
  });
  document.addEventListener("click", (event) => {
    if (!menu.hidden && !event.composedPath().includes(wrapper)) close();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") close();
  });

  Object.defineProperty(wrapper, "value", {
    get: () => current,
    set(v) {
      current = String(v);
      const match = matchByValue(current);
      input.value = match ? match.label : "";
    },
  });
  Object.defineProperty(wrapper, "disabled", {
    get: () => input.disabled,
    set(v) {
      input.disabled = v;
    },
  });

  wrapper.setOptions = (entries) => {
    opts = entries.map((entry) => ({ value: String(entry.value), label: entry.label }));
    if (current && !matchByValue(current)) {
      current = "";
      input.value = "";
    }
    if (!menu.hidden) renderMenu(input.value);
  };

  if (initialOptions) wrapper.setOptions(initialOptions);
  return wrapper;
}

// Auto-resizes a same-origin minigame `<iframe>` (work.html/crime.html/
// vitals.html, all embedded by tabs/work.js|crime.js|jail.js|vitals.js) to
// fit its actual content height, instead of leaving it at dashboard.css's
// `.minigame-frame` fallback height. Those pages report their own
// rendered height via `postMessage({source: "panem-activity", type:
// "resize", height})` any time it changes (a `ResizeObserver` on their
// own `<html>` -- see work.js/crime.js/vitals.js's own `reportSize`) since
// a fixed height can't fit every minigame: Minesweeper's grid grows with
// job level, Solitaire's tableau is several rows tall, and Cook/Bake's
// gauge plus its win/lose text needs more room than Coin Flip does. Before
// this, that extra content either got silently clipped or forced a
// separate scrollbar *inside* the iframe -- easy to miss on a phone,
// which is what "have to scroll to find the minigame" reports were
// actually seeing. Returns an unsubscribe function the caller should run
// once it tears the iframe down (e.g. on tab unmount), so a stale
// listener never outlives its iframe.
export function watchIframeResize(iframe) {
  const listener = (event) => {
    if (event.source !== iframe.contentWindow) return;
    if (!event.data || event.data.source !== "panem-activity" || event.data.type !== "resize") {
      return;
    }
    const height = Number(event.data.height);
    if (Number.isFinite(height) && height > 0) {
      iframe.style.height = `${Math.ceil(height)}px`;
    }
  };
  window.addEventListener("message", listener);
  return () => window.removeEventListener("message", listener);
}

export function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key === "text") {
      node.textContent = value;
    } else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (value !== undefined && value !== null) {
      node.setAttribute(key, value);
    }
  }
  for (const child of children.flat()) {
    if (child == null) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

// Two-step confirmation for destructive buttons, in the page itself.
//
// Never use `window.confirm()`/`alert()`/`prompt()` in the dashboard: it
// runs inside Discord's Activity iframe, where browsers' modal dialogs are
// blocked -- `confirm()` returns false without showing anything, so a
// `if (!confirm(...)) return;` guard makes the button silently do nothing.
//
// Call it first thing in the click handler:
//
//     if (!confirmClick(btn, `Delete "${name}"? This can't be undone.`)) return;
//
// The first click returns false, shows `message` next to the button (or in
// `hint`, if you pass an existing element) and relabels the button
// "Confirm <label>" (or `label`). A second click on that same button, while `message` is
// unchanged, returns true and the handler goes on. The prompt is withdrawn,
// and nothing is performed, when the button loses focus (the user went to
// edit a field or press something else), on Escape, or after `timeoutMs`.
// Put anything the action depends on (the typed character name, say) into
// `message`: if it changes between the clicks, the second click re-asks.
const armedConfirms = new WeakMap();

export function confirmClick(button, message, { hint = null, label: confirmLabel = null, timeoutMs = 10000 } = {}) {
  const armed = armedConfirms.get(button);
  if (armed && armed.message === message) {
    armed.disarm();
    return true;
  }
  if (armed) armed.disarm();

  const label = button.textContent;
  const ownHint = hint === null;
  const note = ownHint ? el("p", { class: "result-line", role: "alert" }) : hint;
  note.className = "result-line";
  const armedLabel = confirmLabel || `Confirm ${label.toLowerCase()}`;
  note.textContent = `${message} Click "${armedLabel}" to proceed, or click elsewhere to cancel.`;
  if (ownHint) button.after(note);
  button.textContent = armedLabel;

  const onKey = (event) => {
    if (event.key === "Escape") disarm();
  };
  const timer = setTimeout(() => disarm(), timeoutMs);
  function disarm() {
    clearTimeout(timer);
    button.removeEventListener("blur", disarm);
    button.removeEventListener("keydown", onKey);
    armedConfirms.delete(button);
    button.textContent = label;
    if (ownHint) note.remove();
    else {
      note.textContent = "";
      note.className = "result-line";
    }
  }
  button.addEventListener("blur", disarm);
  button.addEventListener("keydown", onKey);
  armedConfirms.set(button, { message, disarm });
  return false;
}

export function renderTabIcon(tabName) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", "16");
  svg.setAttribute("height", "16");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.classList.add("tab-icon");
  svg.style.width = "16px";
  svg.style.height = "16px";
  svg.style.maxWidth = "16px";
  svg.style.maxHeight = "16px";
  svg.style.minWidth = "16px";
  svg.style.minHeight = "16px";
  svg.style.flexShrink = "0";
  svg.style.display = "inline-block";
  svg.style.verticalAlign = "middle";

  const icons = {
    map: '<polygon points="1 6 1 22 8 18 16 22 23 18 23 2 16 6 8 2 1 6"></polygon><line x1="8" y1="2" x2="8" y2="18"></line><line x1="16" y1="6" x2="16" y2="22"></line>',
    character: '<path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"></path><circle cx="12" cy="7" r="4"></circle>',
    work: '<rect x="2" y="7" width="20" height="14" rx="2" ry="2"></rect><path d="M16 21V5a2 2 0 0 0-2-2h-4a2 2 0 0 0-2 2v16"></path>',
    market: '<circle cx="9" cy="21" r="1"></circle><circle cx="20" cy="21" r="1"></circle><path d="M1 1h4l2.68 13.39a2 2 0 0 0 2 1.61h9.72a2 2 0 0 0 2-1.61L23 6H6"></path>',
    travel: '<circle cx="12" cy="12" r="10"></circle><polygon points="16.24 7.76 14.12 14.12 7.76 16.24 9.88 9.88 16.24 7.76"></polygon>',
    social: '<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"></path><circle cx="9" cy="7" r="4"></circle><path d="M23 21v-2a4 4 0 0 0-3-3.87"></path><path d="M16 3.13a4 4 0 0 1 0 7.75"></path>',
    jail: '<rect x="3" y="3" width="18" height="18" rx="2"/><line x1="9" y1="3" x2="9" y2="21"/><line x1="15" y1="3" x2="15" y2="21"/><line x1="3" y1="9" x2="21" y2="9"/><line x1="3" y1="15" x2="21" y2="15"/>',
    crime: '<polygon points="12 2 2 7 12 12 22 7 12 2"></polygon><polyline points="2 17 12 22 22 17"></polyline><polyline points="2 12 12 17 22 12"></polyline>',
    housing: '<path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"></path><polyline points="9 22 9 12 15 12 15 22"></polyline>',
    staff: '<circle cx="12" cy="12" r="3"></circle><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"></path>',
    history: '<path d="M3 3v5h5"></path><path d="M3.05 13A9 9 0 1 0 6 5.3L3 8"></path><path d="M12 7v5l4 2"></path>',
    games: '<rect x="2" y="7" width="20" height="14" rx="3" ry="3"></rect><line x1="7" y1="12" x2="7" y2="16"></line><line x1="5" y1="14" x2="9" y2="14"></line><circle cx="15" cy="12" r="1"></circle><circle cx="18" cy="15" r="1"></circle>',
    pets: '<circle cx="8" cy="8" r="2.2"></circle><circle cx="16" cy="8" r="2.2"></circle><circle cx="5" cy="14" r="2"></circle><circle cx="19" cy="14" r="2"></circle><path d="M12 13c-3.3 0-6 2-6 4.5S8.2 21 12 21s6-1.5 6-3.5S15.3 13 12 13z"></path>',
    hobbies: '<path d="M7 3v9.5a5 5 0 0 0 10 0"></path><circle cx="7" cy="3" r="1.3"></circle>',
    museum:
      '<path d="M2 10l10-6 10 6"></path><path d="M3 21h18"></path><path d="M5 21V10M9.5 21V10M14.5 21V10M19 21V10"></path>',
    weather: '<path d="M7 18a4 4 0 0 1-.3-8 5 5 0 0 1 9.6-1.5A4.5 4.5 0 0 1 17 18H7z"></path>',
    bulletin:
      '<rect x="4.5" y="6" width="15" height="14" rx="1.3"></rect><circle cx="12" cy="3.3" r="1.6"></circle><path d="M12 4.9V6"></path><path d="M8 11h8M8 15h5"></path>',
    events:
      '<rect x="3" y="4" width="18" height="18" rx="2" ry="2"></rect><line x1="16" y1="2" x2="16" y2="6"></line><line x1="8" y1="2" x2="8" y2="6"></line><line x1="3" y1="10" x2="21" y2="10"></line>',
    reactions:
      '<path d="M12 3v18"></path><path d="M12 7l-6.3 1 3 6a4 4 0 0 0 6.6 0l3-6-6.3-1z"></path><path d="M4 20.5h16"></path>',
    rumors:
      '<path d="M21 11.5A8.4 8.4 0 0 1 9.4 19.3L4 20.5l1.6-4.8A8.4 8.4 0 1 1 21 11.5z"></path><path d="M8.3 11.2h7.4M8.3 14h4.7"></path>',
  };

  svg.innerHTML = icons[tabName] || icons.map;
  return svg;
}

export function renderIcon(iconName, size = 18) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", String(size));
  svg.setAttribute("height", String(size));
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.classList.add("ui-icon", `icon-${iconName}`);
  svg.style.width = `${size}px`;
  svg.style.height = `${size}px`;
  svg.style.maxWidth = `${size}px`;
  svg.style.maxHeight = `${size}px`;
  svg.style.minWidth = `${size}px`;
  svg.style.minHeight = `${size}px`;
  svg.style.flexShrink = "0";
  svg.style.display = "inline-block";
  svg.style.verticalAlign = "middle";

  const icons = {
    search: '<circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line>',
    pin: '<path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"></path><circle cx="12" cy="10" r="3"></circle>',
    wave: '<path d="M2 12h2M6 8h2M10 4h2M14 6h2M18 10h2M22 12h2M6 16h2M10 20h2M14 18h2M18 14h2"></path>',
    user: '<path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"></path><circle cx="12" cy="7" r="4"></circle>',
    users: '<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"></path><circle cx="9" cy="7" r="4"></circle><path d="M23 21v-2a4 4 0 0 0-3-3.87"></path><path d="M16 3.13a4 4 0 0 1 0 7.75"></path>',
    crest: '<path d="M12 2L2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5"/>',
    "chevron-right": '<polyline points="9 18 15 12 9 6"></polyline>',
    discord: '<path d="M20.317 4.37a19.791 19.791 0 0 0-4.885-1.515.074.074 0 0 0-.079.037c-.21.375-.444.864-.608 1.25a18.27 18.27 0 0 0-5.487 0 12.64 12.64 0 0 0-.617-1.25.077.077 0 0 0-.079-.037A19.736 19.736 0 0 0 3.677 4.37a.07.07 0 0 0-.032.027C.533 9.046-.32 13.58.099 18.057a.082.082 0 0 0 .031.057 19.9 19.9 0 0 0 5.993 3.03.078.078 0 0 0 .084-.028c.462-.63.874-1.295 1.226-1.994.021-.041.001-.09-.041-.106a13.107 13.107 0 0 1-1.872-.892.077.077 0 0 1-.008-.128 10.2 10.2 0 0 0 .372-.292.074.074 0 0 1 .077-.01c3.929 1.793 8.18 1.793 12.061 0a.074.074 0 0 1 .078.01c.12.098.246.198.373.292a.077.077 0 0 1-.006.127 12.299 12.299 0 0 1-1.873.893.077.077 0 0 0-.041.107c.36.698.772 1.362 1.225 1.993a.076.076 0 0 0 .084.028 19.839 19.839 0 0 0 6.002-3.03.077.077 0 0 0 .032-.054c.5-5.177-.838-9.674-3.549-13.66a.061.061 0 0 0-.031-.028zM8.02 15.33c-1.183 0-2.157-1.085-2.157-2.419 0-1.333.956-2.419 2.157-2.419 1.21 0 2.176 1.096 2.157 2.42 0 1.333-.956 2.418-2.157 2.418zm7.975 0c-1.183 0-2.157-1.085-2.157-2.419 0-1.333.955-2.419 2.157-2.419 1.21 0 2.176 1.096 2.157 2.42 0 1.333-.946 2.418-2.157 2.418z"/>',
  };

  if (iconName === "discord") {
    svg.setAttribute("fill", "currentColor");
    svg.setAttribute("stroke", "none");
  }

  svg.innerHTML = icons[iconName] || "";
  return svg;
}
