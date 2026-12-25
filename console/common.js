// ALMITA web: shared browser helpers (no framework, no external requests, no globals except window.AlmitaUI).
// The backend is the source of truth: nothing here decides that an operation is allowed, it only makes the real state visible,
// keeps requests bounded, and makes double submits and silent failures difficult.
(function () {
  "use strict";
  const U = {};
  const DASH = "—";

  // ------------------------------------------------------------------ presentation mode (BL-094)
  // /present/<page> serves these same pages with <html data-present>; styles.css then zooms the whole page for a projector.
  // Canvases are sized from clientWidth (unzoomed CSS px) while the pointer and getBoundingClientRect are in zoomed px, so
  // backing stores and hit tests go through these helpers. Outside presentation mode they are the plain values.
  U.PRESENT = document.documentElement.hasAttribute("data-present");
  U.uiZoom = () => {
    const z = U.PRESENT ? parseFloat(getComputedStyle(document.documentElement).zoom) : 1;
    return Number.isFinite(z) && z > 0 ? z : 1;
  };
  U.pixelRatio = () => (window.devicePixelRatio || 1) * U.uiZoom();
  U.pointerXY = (ev, el) => {
    const r = el.getBoundingClientRect(), z = U.uiZoom();
    return { x: (ev.clientX - r.left) / z, y: (ev.clientY - r.top) / z };
  };
  U.pageHref = (href) => (U.PRESENT && href.startsWith("/") && !href.startsWith("/vnc/") ? "/present" + href : href);

  // ------------------------------------------------------------------ text safety and formatting
  const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  U.esc = (v) => String(v === null || v === undefined ? "" : v).replace(/[&<>"']/g, (c) => ESC[c]);
  U.finite = (v) => typeof v === "number" && Number.isFinite(v);
  U.num = (v, digits = 1, unit = "") => (U.finite(v) ? v.toLocaleString(undefined, { maximumFractionDigits: digits }) + (unit ? " " + unit : "") : DASH);
  U.fixed = (v, digits = 2, unit = "") => (U.finite(v) ? v.toFixed(digits) + (unit ? " " + unit : "") : DASH);
  U.mhz = (hz, digits = 6) => (U.finite(hz) ? (hz / 1e6).toFixed(digits) + " MHz" : DASH);
  U.msps = (hz, digits = 2) => (U.finite(hz) ? (hz / 1e6).toFixed(digits) + " MS/s" : DASH);
  U.bytes = (b) => {
    if (!U.finite(b)) return DASH;
    if (b >= 1024 ** 3) return (b / 1024 ** 3).toFixed(2) + " GiB";
    if (b >= 1024 ** 2) return (b / 1024 ** 2).toFixed(1) + " MiB";
    return Math.round(b / 1024) + " KiB";
  };
  U.hms = (seconds) => {
    if (!U.finite(seconds)) return "--:--:--";
    const s = Math.max(0, Math.round(seconds));
    const p = (n) => String(n).padStart(2, "0");
    return `${p(Math.floor(s / 3600))}:${p(Math.floor((s % 3600) / 60))}:${p(s % 60)}`;
  };
  // RA is always shown with its unit (hours) and Dec in degrees: never a bare number.
  U.raHours = (h, digits = 4) => (U.finite(h) ? `${h.toFixed(digits)} h` : DASH);
  U.decDeg = (d, digits = 4) => (U.finite(d) ? `${d.toFixed(digits)}°` : DASH);
  U.deg = (d, digits = 3) => (U.finite(d) ? `${d.toFixed(digits)}°` : DASH);
  // Times are always labelled UTC (backend/provenance are UTC); a bare clock time is ambiguous and never shown.
  U.utc = (iso) => {
    if (!iso) return DASH;
    const t = Date.parse(iso);
    if (!Number.isFinite(t)) return String(iso);
    return new Date(t).toISOString().replace("T", " ").slice(0, 19) + " UTC";
  };
  U.utcTime = (iso) => {
    const full = U.utc(iso);
    return full === DASH ? DASH : full.slice(11);
  };
  // Shared "pattern min alt ... (margin ...)" phrase for an ALIGN sky area (HI candidate or the SOLAR area) -
  // the temporal check across the WHOLE run, not just the instant PLAN/REFRESH was clicked: which point, when,
  // and by how much. Used by both align.js and pipeline.js so the wording never drifts between the two pages.
  U.temporalMarginText = (a) => {
    if (!U.finite(a.pattern_min_altitude_deg)) return "";
    const sign = a.pattern_margin_deg >= 0 ? "+" : "";
    return ` · pattern min alt ${a.pattern_min_altitude_deg.toFixed(2)}° at point ${a.pattern_min_altitude_point_index} ` +
      `(${U.utcTime(a.pattern_min_altitude_utc)}) — margin ${sign}${a.pattern_margin_deg.toFixed(2)}° vs MIN ELEVATION` +
      (U.finite(a.run_duration_s) ? ` over a ${Math.round(a.run_duration_s / 60)} min run` : "");
  };
  U.stateClass = (state) => "status-" + String(state || "unknown").toLowerCase().replace(/[^a-z0-9]+/g, "_");
  U.setBadge = (el, text) => { if (el) { el.textContent = text; el.className = "badge " + U.stateClass(text); } };

  // ------------------------------------------------------------------ bounded, explicit API calls
  const DEFAULT_TIMEOUT_MS = 15000;
  const LONG = { start: 130000, stop: 150000, preflight: 60000, plan: 120000 };  // real long operations: never a short timeout
  U.timeouts = LONG;
  // Never throws. Resolves {ok, status, data, error:{kind: timeout|network|http|parse, endpoint, message, retryable, requestId}}.
  U.api = async function (path, opts) {
    const o = opts || {};
    const method = o.method || "GET";
    const timeoutMs = o.timeoutMs || DEFAULT_TIMEOUT_MS;
    const endpoint = `${method} ${path}`;
    const ctl = typeof AbortController === "function" ? new AbortController() : null;
    const timer = ctl ? setTimeout(() => ctl.abort(), timeoutMs) : null;
    let res;
    try {
      res = await fetch((o.root || "") + path, {
        method, cache: "no-store",
        headers: o.body !== undefined ? { "Content-Type": "application/json" } : undefined,
        body: o.body !== undefined ? JSON.stringify(o.body) : undefined,
        signal: ctl ? ctl.signal : undefined,
      });
    } catch (err) {
      if (timer) clearTimeout(timer);
      const timedOut = !!(err && err.name === "AbortError");
      return { ok: false, status: 0, data: null, error: {
        kind: timedOut ? "timeout" : "network", endpoint, requestId: null, retryable: true,
        message: timedOut ? `no response within ${Math.round(timeoutMs / 1000)} s (backend slow or busy; the operation may still be in progress)`
                          : "backend not reachable (server down or network lost)" } };
    }
    if (timer) clearTimeout(timer);
    let text = "";
    try { text = await res.text(); } catch (e) { /* connection dropped mid-body: handled as a parse failure below */ }
    let data = null, parseFailed = false;
    if (text) { try { data = JSON.parse(text); } catch (e) { parseFailed = true; } }
    const requestId = (res.headers && res.headers.get("X-Request-Id")) || (data && data.request_id) || null;
    if (!res.ok) {
      const message = (data && (data.error || data.message || data.reason)) || `HTTP ${res.status}`;
      return { ok: false, status: res.status, data, error: { kind: "http", endpoint, requestId,
        message: String(message).slice(0, 300), retryable: res.status >= 500 || res.status === 408 || res.status === 429 } };
    }
    if (parseFailed || (res.status !== 204 && data === null)) {
      return { ok: false, status: res.status, data: null, error: { kind: "parse", endpoint, requestId, retryable: true,
        message: "backend answered with something that is not valid JSON" } };
    }
    return { ok: true, status: res.status, data, error: null, requestId };
  };
  U.errorText = (err) => {
    if (!err) return "";
    if (typeof err === "string") return err;
    return `${err.endpoint}: ${err.message}` + (err.requestId ? ` [request ${err.requestId}]` : "") + (err.retryable ? " — you can retry" : "");
  };
  U.showError = (el, err) => {
    if (!el) return;
    const text = U.errorText(err);
    el.textContent = text;
    el.hidden = !text;
    el.setAttribute("role", "alert");
  };
  // Envelope routes (ALIGN/CALIBRATE) answer HTTP 200 with {ok, blocked, reason, data}: a blocked outcome is a result, not a transport failure.
  U.blockedText = (body) => (body && body.blocked ? (body.reason || "blocked by the backend") : "");

  // ------------------------------------------------------------------ buttons: no double submit, reasons when disabled
  U.setEnabled = (btn, enabled, reason) => {
    if (!btn) return;
    btn.dataset.holdDisabled = enabled ? "" : "1";
    btn.disabled = !enabled || btn.dataset.busy === "1";
    btn.title = !enabled && reason ? reason : btn.dataset.baseTitle || "";
    const slot = btn.id ? document.querySelector(`.reason[data-for="${btn.id}"]`) : null;
    if (slot) { slot.textContent = !enabled && reason ? `${btn.textContent.trim()}: ${reason}` : ""; }
  };
  // Wraps an async handler: re-entry is ignored while it runs (a fast second click / Enter never becomes a second POST).
  U.guard = (btn, fn, busyText) => async function (ev) {
    if (ev && ev.type === "submit" && ev.preventDefault) ev.preventDefault();
    if (btn.dataset.busy === "1") return undefined;
    btn.dataset.busy = "1";
    const label = btn.textContent;
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
    if (busyText) btn.textContent = busyText;
    try {
      return await fn(ev);
    } finally {
      btn.dataset.busy = "";
      btn.removeAttribute("aria-busy");
      // Put the label back only if fn left it alone: a handler that re-renders its button (STATUS LNA: "SWITCH LNA OFF"
      // -> "SWITCH LNA ON") must keep its new label, not get the pre-click one back.
      if (busyText ? btn.textContent === busyText : btn.textContent === label) btn.textContent = label;
      btn.disabled = btn.dataset.holdDisabled === "1";
    }
  };

  // ------------------------------------------------------------------ polling: one timer chain, no overlap, backoff, pause when hidden
  // fn() resolves false (or throws) on failure. State: CONNECTING -> LIVE -> STALE (no success for a while) -> DISCONNECTED (repeated failures).
  U.poller = function (fn, opts) {
    const o = Object.assign({ intervalMs: 2000, hiddenIntervalMs: null, staleAfterMs: null, maxBackoffMs: 30000, onState: null }, opts || {});
    const staleAfter = o.staleAfterMs || Math.max(3 * o.intervalMs, 10000);
    let timer = null, inflight = false, stopped = true, failures = 0, lastOk = 0, lastState = null, ticks = 0;
    const state = () => (failures >= 2 ? "DISCONNECTED" : !lastOk ? "CONNECTING" : (Date.now() - lastOk > staleAfter ? "STALE" : "LIVE"));
    const emit = () => { const s = state(); if (o.onState) o.onState(s, { lastOkAt: lastOk, failures }); lastState = s; };
    function schedule() {
      clearTimeout(timer);
      timer = null;
      if (stopped) return;
      if (document.hidden && o.hiddenIntervalMs === null) return;      // hidden tab: no polling; visibilitychange resumes it
      const base = document.hidden ? o.hiddenIntervalMs : o.intervalMs;
      // backoff never polls FASTER than the normal interval (a 60 s poller used to retry every 30 s while failing)
      timer = setTimeout(tick, failures ? Math.max(base, Math.min(base * Math.pow(2, failures), o.maxBackoffMs)) : base);
    }
    async function tick() {
      if (inflight || stopped) return;
      inflight = true;
      ticks += 1;
      try {
        const ok = await fn();
        if (ok === false) failures += 1; else { failures = 0; lastOk = Date.now(); }
      } catch (e) {
        failures += 1;
      } finally {
        inflight = false;
        emit();
        schedule();
      }
    }
    function onVisibility() { if (!document.hidden && !stopped) { clearTimeout(timer); tick(); } }
    return {
      start() { if (!stopped) return; stopped = false; document.addEventListener("visibilitychange", onVisibility); tick(); },
      stop() { stopped = true; clearTimeout(timer); timer = null; document.removeEventListener("visibilitychange", onVisibility); },
      now() { clearTimeout(timer); return tick(); },
      state, get lastOkAt() { return lastOk; }, get ticks() { return ticks; }, get running() { return !stopped; },
    };
  };

  // ------------------------------------------------------------------ DAY / NIGHT theme (operator 2026-10-18: outdoors in sunlight the dark UI cannot be read)
  // One attribute on <html>: data-theme="day" | "night" (styles.css :root = NIGHT, :root[data-theme="day"] = DAY). Chosen per
  // BROWSER (localStorage, never the server), default NIGHT. Each page's <head> applies it before first paint; this applies it
  // again for a page whose head has no such script. Every storage access is wrapped: a blocked/private storage just means NIGHT.
  // Charts drawn in JS read the colours through U.cssVar and redraw on the "almita-theme" event - no request, no timer.
  U.THEME_KEY = "almita-theme";
  U.THEME_EVENT = "almita-theme";
  function readStoredTheme() {
    try { return window.localStorage.getItem(U.THEME_KEY) === "day" ? "day" : "night"; } catch (e) { return "night"; }
  }
  function writeStoredTheme(theme) {
    try { window.localStorage.setItem(U.THEME_KEY, theme); } catch (e) { /* storage blocked: the choice lasts for this page only */ }
  }
  U.theme = () => (document.documentElement.getAttribute("data-theme") === "day" ? "day" : "night");
  U.isDay = () => U.theme() === "day";
  // a CSS custom property of the CURRENT theme (e.g. U.cssVar("--text")); fallback when unreadable
  U.cssVar = function (name, fallback) {
    try { const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim(); return v || fallback || ""; } catch (e) { return fallback || ""; }
  };
  // the same token with an alpha (tokens are #rgb / #rrggbb; anything else is returned as it is)
  U.cssRgba = function (name, alpha, fallback) {
    const v = U.cssVar(name, fallback);
    let m = /^#([0-9a-f])([0-9a-f])([0-9a-f])$/i.exec(v);
    if (m) m = [m[0], m[1] + m[1], m[2] + m[2], m[3] + m[3]]; else m = /^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(v);
    if (!m) return v;
    return `rgba(${parseInt(m[1], 16)},${parseInt(m[2], 16)},${parseInt(m[3], 16)},${alpha})`;
  };
  // "var(--x)" -> its current value (canvas cannot use var()); any other colour unchanged
  U.resolveColor = function (c) {
    const m = /^var\((--[\w-]+)(?:\s*,\s*([^)]+))?\)$/.exec(String(c || "").trim());
    return m ? U.cssVar(m[1], m[2] || "") : c;
  };
  // DATA colours (series, sky-map points/areas) keep their hue in DAY; only the ones that would vanish on white get a darker
  // shade of the same hue. NIGHT returns the colour unchanged.
  const DAY_DATA_COLORS = {
    "#5cc8e6": "#007ea8", "#9b8cf2": "#5b3fd0", "#5ec98d": "#11804a", "#e6b85c": "#a86400", "#65b7d8": "#00507a",
    "#39ff14": "#1a9a00", "#e5484d": "#c8102e", "#ff2d2d": "#e00000", "#ffffff": "#111111", "#e6edf1": "#05080a",
    "#55c985": "#00692c", "#e36b6b": "#b3001b", "#c98500": "#a86a00",
  };
  U.dataColor = function (c) {
    const r = U.resolveColor(c);
    return U.isDay() ? (DAY_DATA_COLORS[String(r).toLowerCase()] || r) : r;
  };
  U.onThemeChange = function (fn) { window.addEventListener(U.THEME_EVENT, () => { try { fn(U.theme()); } catch (e) { console.error("theme redraw failed (isolated):", e); } }); };
  function markThemeButtons(root, t) {
    for (const b of root.querySelectorAll(".theme-btn")) {
      const on = b.dataset.theme === t;
      b.classList.toggle("active", on); b.setAttribute("aria-pressed", on ? "true" : "false");
    }
  }
  U.setTheme = function (theme, opts) {
    const t = theme === "day" ? "day" : "night";
    const changed = U.theme() !== t || !document.documentElement.hasAttribute("data-theme");
    document.documentElement.setAttribute("data-theme", t);
    if (!(opts && opts.store === false)) writeStoredTheme(t);
    markThemeButtons(document, t);
    if (changed) window.dispatchEvent(new CustomEvent(U.THEME_EVENT, { detail: { theme: t } }));
    return t;
  };
  U.setTheme(readStoredTheme(), { store: false });
  // another tab changed it: follow (the storage event carries it; nothing is polled)
  window.addEventListener("storage", (ev) => { try { if (ev.key === U.THEME_KEY) U.setTheme(readStoredTheme(), { store: false }); } catch (e) { /* ignore */ } });
  // DAY | NIGHT, two buttons beside the mount buttons in every page header (never a combo box). English like the rest of the
  // console (operator 2026-11-17: "todo esto debería ser day or night ... está toda la weá en inglés")
  const THEME_CHOICES = [{ theme: "day", label: "DAY", title: "Day theme: light, high contrast for direct sunlight" },
                         { theme: "night", label: "NIGHT", title: "Night theme: dark" }];
  U.themeToggle = function (nav) {
    if (!nav || document.getElementById("theme-toggle")) return null;
    const box = document.createElement("span");
    box.id = "theme-toggle"; box.className = "theme-toggle";
    box.setAttribute("role", "group"); box.setAttribute("aria-label", "Screen theme");
    for (const c of THEME_CHOICES) {
      const b = document.createElement("button");
      b.type = "button"; b.className = "theme-btn"; b.textContent = c.label; b.dataset.theme = c.theme; b.title = c.title;
      b.addEventListener("click", () => U.setTheme(c.theme));
      box.appendChild(b);
    }
    nav.appendChild(box);
    markThemeButtons(box, U.theme());                 // the header may not be in the document yet: mark its own buttons
    return box;
  };
  // ------------------------------------------------------------------ AUDIO (operator 2026-11-17): hear the hydrogen
  // One ON/OFF button between the mount and DAY/NIGHT, in every page header. NOT science: sdr_audio.js (loaded on the first
  // click, so pages that never use it load nothing) turns the spectra into sound in THIS browser; ON also starts the idle
  // reader (sdr_audio.py), which samples the SDR only while nothing else uses it and stops itself when no page listens.
  // The sound lives in this page: changing page or closing the tab ends it.
  let audioLoading = null;
  function loadAudioEngine() {
    if (window.AlmitaAudio) return Promise.resolve(window.AlmitaAudio);
    if (!audioLoading) audioLoading = new Promise((resolve, reject) => {
      const sc = document.createElement("script");
      sc.src = "/sdr_audio.js"; sc.async = true;
      sc.onload = () => (window.AlmitaAudio ? resolve(window.AlmitaAudio) : reject(new Error("sdr_audio.js loaded without AlmitaAudio")));
      sc.onerror = () => { audioLoading = null; reject(new Error("sdr_audio.js could not be loaded")); };
      document.head.appendChild(sc);
    });
    return audioLoading;
  }
  function audioStatusText(st) {
    if (!st) return "";
    if (!st.source) return st.note || "waiting";
    const a = st.analysis || {};
    if (!a.found) return `${st.source.toUpperCase()} spectra · ${a.reason || "nothing yet"} (${a.spectra || 0} spectra heard)`;
    return `${st.source.toUpperCase()} spectra · window ${(a.lowHz / 1e6).toFixed(3)}–${(a.highHz / 1e6).toFixed(3)} MHz · `
      + `${a.velocityKmS >= 0 ? "+" : ""}${a.velocityKmS.toFixed(0)} km/s · excess ${(a.meanExcess * 100).toFixed(1)} % (peak ${(a.peak * 100).toFixed(1)} %)`;
  }
  U.audioToggle = function (nav) {
    if (!nav || document.getElementById("audio-toggle")) return null;
    const box = document.createElement("span");
    box.id = "audio-toggle"; box.className = "audio-toggle";
    const b = document.createElement("button");
    b.type = "button"; b.className = "audio-btn"; b.setAttribute("aria-pressed", "false");
    const IDLE_TITLE = "AUDIO: listen to the hydrogen (not science). ON plays the spectra as sound in this browser and lets an idle "
      + "reader sample the SDR while nothing else uses it; captures always come first.";
    const show = (on, title) => {
      b.textContent = on ? "AUDIO ON" : "AUDIO OFF"; b.classList.toggle("active", on); b.setAttribute("aria-pressed", on ? "true" : "false");
      b.title = title || IDLE_TITLE;
    };
    show(false);
    b.addEventListener("click", async () => {
      b.disabled = true;
      try {
        const A = await loadAudioEngine();
        if (A.running) { await A.stop(); show(false); }
        else {
          show(true, "AUDIO ON · starting…");
          await A.start((st) => show(true, "AUDIO ON · " + audioStatusText(st)));
        }
      } catch (err) {
        show(false, "AUDIO failed: " + (err && err.message || err));
        window.alert("AUDIO failed: " + (err && err.message || err));
      } finally { b.disabled = false; }
    });
    box.appendChild(b);
    nav.appendChild(box);
    return box;
  };

  // every sky view / HI4PI legend drawn by this file redraws itself with the new colours
  U.onThemeChange(() => {
    for (const c of document.querySelectorAll("canvas")) {
      if (c.__skyArgs && c.isConnected) U.drawSkyView(c, c.__skyArgs[0], c.__skyArgs[1]);
      if (c.__legendArgs && c.isConnected) U.drawHi4piLegend(c, c.__legendArgs[0], c.__legendArgs[1]);
    }
  });

  // ------------------------------------------------------------------ shared page chrome (header, health strip, footer)
  // Operator's order (2026-10-15): STATUS PIPELINE LOBE ALIGN CALIBRATE OBSERVE MONITOR REDUCE SCIENCE.
  const NAV = [
    { key: "STATUS", href: "/status.html" }, { key: "PIPELINE", href: "/pipeline.html" }, { key: "LOBE", href: "/lobe.html" },
    { key: "TRANSIT", href: "/transit.html" },
    { key: "ALIGN", href: "/align.html" }, { key: "CALIBRATE", href: "/calibrate.html" }, { key: "OBSERVE", href: "/observe.html" },
    { key: "MONITOR", href: "/" }, { key: "REDUCE", href: "/reduce.html" }, { key: "SCIENCE", href: "/science.html" }, { key: "SESSIONS", href: "/sessions.html" }, { key: "SURVEY", href: "/survey.html" }, { key: "EXPERIMENT", href: "/experiment.html" },
    { key: "DESKTOP", href: "/vnc/", newTab: true },   // the Pi's desktop (noVNC) through this port and login - vnc_proxy.py
  ];
  function consoleBase() { return ""; }  // MONITOR is served by this same origin (single web port)
  U.consoleBase = consoleBase;

  U.mountHeader = function (section, subtitle) {
    const header = document.getElementById("almita-header");
    if (!header) return null;
    header.classList.add("topbar");
    header.textContent = "";
    const brand = document.createElement("div");
    const h1 = document.createElement("h1");
    h1.textContent = section;                     // the logo to its left already says ALMITA
    const tag = document.createElement("span");
    tag.className = "readonly";
    tag.textContent = subtitle || "";
    brand.append(h1, tag);
    const nav = document.createElement("nav");
    nav.className = "obs-nav";
    nav.setAttribute("aria-label", "ALMITA sections");
    const items = NAV.map((it) => (it.key === "MONITOR" ? { key: "MONITOR", href: consoleBase() + "/" } : it));
    for (const it of items) {
      const a = document.createElement("a");
      a.className = "obs-nav-link" + (it.key === section ? " active" : "");
      a.href = U.pageHref(it.href);
      if (it.newTab) { a.target = "_blank"; a.rel = "noopener"; }
      a.textContent = it.key;
      if (it.key === section) a.setAttribute("aria-current", "page");
      nav.appendChild(a);
    }
    if (U.PRESENT) {                              // back to this same page at normal size
      const out = document.createElement("a");
      out.className = "obs-nav-link";
      out.href = location.pathname.replace(/^\/present/, "") || "/";
      out.textContent = "EXIT PRESENT";
      nav.appendChild(out);
    }
    U.mountStopButton(nav);
    const strip = document.createElement("div");
    strip.className = "hdr-status";
    strip.id = "hdr-status";
    strip.setAttribute("aria-live", "polite");
    header.append(brand, nav, strip);
    return strip;
  };

  // STOP MOUNT: on every page, independent of any job's own STOP. The server stops whatever could move the mount
  // again (observation, ALIGN, wizard, gain pilot), aborts the movement, switches tracking off and READS THE MOUNT
  // BACK; the answer shown is that readback. It is a software stop over INDI, and it says so.
  U.mountStopButton = function (nav) {
    if (!nav || document.getElementById("btn-mount-stop")) return null;
    const b = document.createElement("button");
    b.type = "button"; b.id = "btn-mount-stop"; b.className = "danger-action mount-stop"; b.textContent = "STOP MOUNT";
    b.title = "Stop the mount now (software stop over INDI - not a physical brake)";
    b.addEventListener("click", async () => {
      if (!window.confirm("STOP MOUNT now?\n\nThis stops the running observation and every job that can move the mount, aborts the "
        + "movement, switches tracking off and then reads the mount back.\n\nIt is a SOFTWARE stop over INDI - not a physical brake. "
        + "If the mount keeps moving, use Ekos, the hand controller or its power.")) return;
      const label = b.textContent;
      b.disabled = true; b.textContent = "STOPPING…";
      let text;
      try {
        const r = await U.api("/api/mount/stop", { method: "POST", body: { confirm: true }, timeoutMs: 170000 });
        if (!r.ok) text = "PARADA NO CONFIRMADA — the request failed: " + U.errorText(r.error) + "\n\nCheck the mount NOW (Ekos / hand controller).";
        else {
          const d = r.data.data;
          text = (d.device ? "Mount: " + d.device + "\n" : "") + d.summary + (d.confirmed ? "" : "\n\nCHECK THE MOUNT NOW (Ekos / hand controller).")
            + (d.signalled.length ? "\n\nStop sent to: " + d.signalled.join(", ") : "\n\nNo running observation or movement job.")
            + (d.notes.length ? "\n" + d.notes.join("\n") : "") + "\n\n" + d.limits;
        }
      } catch (err) { text = "PARADA NO CONFIRMADA — " + (err && err.message || err) + "\n\nCheck the mount NOW (Ekos / hand controller)."; }
      b.disabled = false; b.textContent = label;
      window.alert(text);
    });
    U.mountDeviceToggle(nav);
    U.sdrDeviceToggle(nav);
    U.audioToggle(nav);
    U.themeToggle(nav);
    nav.appendChild(b);
    return b;
  };

  // MOUNT: which INDI mount every page drives - the real LX200 OnStep (default) or INDI's Telescope Simulator. ONE value on
  // the server for all pages and for STOP MOUNT; the server refuses to switch while anything uses the mount. Chosen with
  // buttons (operator, 2026-10-17). With the simulator selected every page shows a banner: nothing real moves.
  const MOUNT_CHOICES = [{ device: "LX200 OnStep", label: "LX200" }, { device: "Telescope Simulator", label: "SIMULATOR" }];
  U.MOUNT_SIMULATOR = "Telescope Simulator";
  U.mountDeviceToggle = function (nav) {
    if (!nav || document.getElementById("mount-device")) return null;
    const box = document.createElement("span");
    box.id = "mount-device"; box.className = "mount-device";
    box.setAttribute("role", "group"); box.setAttribute("aria-label", "Mount device");
    let current = null;
    const buttons = MOUNT_CHOICES.map((c) => {
      const b = document.createElement("button");
      b.type = "button"; b.className = "mount-device-btn"; b.textContent = c.label; b.dataset.device = c.device; b.title = "Mount: " + c.device;
      b.addEventListener("click", () => choose(c.device));
      box.appendChild(b);
      return b;
    });
    function render(device) {
      current = device;
      for (const b of buttons) {
        const on = b.dataset.device === device;
        b.classList.toggle("active", on); b.setAttribute("aria-pressed", on ? "true" : "false");
      }
      const sim = device === U.MOUNT_SIMULATOR;
      document.body.classList.toggle("mount-simulated", sim);
      let banner = document.getElementById("mount-sim-banner");
      if (sim && !banner) {
        banner = document.createElement("div");
        banner.id = "mount-sim-banner"; banner.className = "mount-sim-banner"; banner.setAttribute("role", "status");
        banner.textContent = "MOUNT: TELESCOPE SIMULATOR — nothing real moves; captures and results are NOT sky data. SYNC is blocked.";
        const top = nav.closest(".topbar") || document.getElementById("almita-header");
        if (top) top.after(banner); else document.body.prepend(banner);
      }
      if (!sim && banner) banner.remove();
    }
    async function refresh() {
      const r = await U.api("/api/mount/device", { timeoutMs: 8000 });
      if (r.ok) render(r.data.data.device);
    }
    async function choose(device) {
      if (device === current) return;
      const why = device === U.MOUNT_SIMULATOR
        ? "Every page (ALIGN, LOBE, CALIBRATE, OBSERVE, STOP MOUNT) will drive INDI's Telescope Simulator: nothing real moves and nothing captured is sky data."
        : "Every page (ALIGN, LOBE, CALIBRATE, OBSERVE, STOP MOUNT) will drive the REAL mount again.";
      if (!window.confirm(`Switch the mount to ${device}?\n\n${why}`)) return;
      buttons.forEach((b) => { b.disabled = true; });
      const r = await U.api("/api/mount/device", { method: "POST", body: { device }, timeoutMs: 15000 });
      buttons.forEach((b) => { b.disabled = false; });
      if (!r.ok) { window.alert("Mount NOT switched: " + U.errorText(r.error)); await refresh(); return; }
      render(r.data.data.device);
    }
    nav.appendChild(box);
    refresh();
    // another tab may have switched it: read it again when this tab comes back (no extra poller - the header keeps one)
    document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
    return box;
  };

  // SDR: REAL (rtl_tcp on the capture Pi) or SIM (the notebook's simulator: INDI Telescope Simulator + a simulated SDR
  // whose sky is the Parkes GASS survey through the 20 deg beam, no Sun). Operator 2026-12-15, for the ALMA demo with
  // the Pi off. SIM also puts the mount on the simulator; the server refuses while anything uses the SDR or the mount.
  U.sdrDeviceToggle = function (nav) {
    if (!nav || document.getElementById("sdr-device")) return null;
    const box = document.createElement("span");
    box.id = "sdr-device"; box.className = "mount-device sdr-device";
    box.setAttribute("role", "group"); box.setAttribute("aria-label", "SDR device");
    let current = null;
    const buttons = [{ device: "REAL", label: "SDR" }, { device: "SIM", label: "SDR SIM" }].map((c) => {
      const b = document.createElement("button");
      b.type = "button"; b.className = "mount-device-btn"; b.textContent = c.label; b.dataset.device = c.device;
      b.title = c.device === "SIM" ? "SDR: simulator on this machine (sky: Parkes GASS)" : "SDR: the real rtl_tcp on the capture Pi";
      b.addEventListener("click", () => choose(c.device));
      box.appendChild(b);
      return b;
    });
    function render(device) {
      current = device;
      for (const b of buttons) {
        const on = b.dataset.device === device;
        b.classList.toggle("active", on); b.setAttribute("aria-pressed", on ? "true" : "false");
      }
      const sim = device === "SIM";
      document.body.classList.toggle("sdr-simulated", sim);
      let banner = document.getElementById("sdr-sim-banner");
      if (sim && !banner) {
        banner = document.createElement("div");
        banner.id = "sdr-sim-banner"; banner.className = "mount-sim-banner"; banner.setAttribute("role", "status");
        banner.textContent = "SDR: SIMULATOR — the sky is the Parkes GASS survey through a 20° beam (no Sun); nothing here is ALMITA sky data.";
        const top = nav.closest(".topbar") || document.getElementById("almita-header");
        if (top) top.after(banner); else document.body.prepend(banner);
      }
      if (!sim && banner) banner.remove();
    }
    async function refresh() {
      const r = await U.api("/api/sdr/device", { timeoutMs: 8000 });
      if (r.ok) render(r.data.data.device);
    }
    async function choose(device) {
      if (device === current) return;
      const why = device === "SIM"
        ? "The simulator starts on this machine (INDI Telescope Simulator + simulated SDR, sky = Parkes GASS, no Sun). The mount switches to the Telescope Simulator. Nothing captured is sky data."
        : "New connections go to the real SDR on the capture Pi again. The mount stays on the Telescope Simulator until you switch it.";
      if (!window.confirm(`Switch the SDR to ${device}?\n\n${why}`)) return;
      buttons.forEach((b) => { b.disabled = true; });
      const r = await U.api("/api/sdr/device", { method: "POST", body: { device }, timeoutMs: 45000 });
      buttons.forEach((b) => { b.disabled = false; });
      if (!r.ok) { window.alert("SDR NOT switched: " + U.errorText(r.error)); await refresh(); return; }
      render(r.data.data.device);
      const m = document.getElementById("mount-device");     // SIM moved the mount too: let its buttons show it
      if (m) document.dispatchEvent(new Event("visibilitychange"));
    }
    nav.appendChild(box);
    refresh();
    document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
    return box;
  };

  function chip(label, value, klass) {
    const s = document.createElement("span");
    s.className = "chip";
    const l = document.createElement("span");
    l.className = "chip-label";
    l.textContent = label;
    const v = document.createElement("span");
    v.className = "chip-value " + klass;
    v.textContent = value;
    s.append(l, v);
    return s;
  }

  U.chip = chip;

  // Compact instrument health in every operating page header: OBSERVATION / MAIN SDR / INDI + LIVE|STALE|DISCONNECTED of this very link.
  U.mountHealthStrip = function (strip, opts) {
    if (!strip) return null;
    const o = Object.assign({ intervalMs: 5000 }, opts || {});
    let last = null;
    const render = (linkState, meta) => {
      strip.textContent = "";
      const h = last && last.data;
      if (h) {
        strip.appendChild(chip("OBSERVATION", h.workflows.observation.state, U.stateClass(h.workflows.observation.state)));
        strip.appendChild(chip("MAIN SDR", h.dependencies.main_sdr.state, U.stateClass(h.dependencies.main_sdr.state)));
        strip.appendChild(chip("INDI", h.dependencies.indi.state, U.stateClass(h.dependencies.indi.state)));
      }
      const age = meta && meta.lastOkAt ? " " + U.utcTime(new Date(meta.lastOkAt).toISOString()) : "";
      strip.appendChild(chip("LINK", linkState + age, U.stateClass(linkState)));
    };
    const p = U.poller(async () => {
      const r = await U.api("/api/system/health", { timeoutMs: 8000 });
      if (!r.ok) return false;
      last = r.data;
      return true;
    }, { intervalMs: o.intervalMs, onState: render });
    // STALE can start without any poll finishing: re-evaluate every second
    const ticker = setInterval(() => render(p.state(), { lastOkAt: p.lastOkAt }), 1000);
    render("CONNECTING", { lastOkAt: 0 });
    p.start();
    return { poller: p, health: () => last, dispose() { p.stop(); clearInterval(ticker); } };
  };

  U.mountFooter = async function () {
    const footer = document.getElementById("almita-footer");
    if (!footer) return;
    footer.classList.add("site-footer");
    footer.textContent = "";
    const parts = ["ALMITA", "Felipe Fridman"];
    const a = document.createElement("a");
    a.href = "https://github.com/almita-radio/almita";
    a.textContent = "GitHub project";
    a.rel = "noopener";
    a.target = "_blank";
    const span = document.createElement("span");
    span.textContent = parts.join(" · ") + " · ";
    footer.append(span, a);
    const info = document.createElement("span");
    info.id = "footer-version";
    info.textContent = " · build …";
    footer.appendChild(info);
    const url = (document.body && document.body.dataset.versionUrl) || "/api/system/version";
    const r = await U.api(url, { timeoutMs: 5000 });
    const v = r.ok ? (r.data && r.data.data ? r.data.data : r.data) : null;
    info.textContent = v ? ` · build ${v.git_short_sha || "unknown"} · started ${U.utc(v.started_utc)} · ${v.transport || "HTTP"}` : " · build unknown (version unavailable)";
  };

  // ------------------------------------------------------------------ calibration profile explorer (server disk)
  // One explorer for every page that picks a calibration profile (OBSERVE, REDUCE): one directory of the SERVER's
  // data/calibration at a time (/api/observe/calibration-profiles/browse), breadcrumbs, folders, each profile with
  // its Hz / sps / dB and compatibility, why a file cannot be selected. Read-only: nothing is copied or overwritten.
  // Elements: <prefix>-browse, -picker, -crumbs, -picker-note, -table (tbody), -close.
  // opts: query(extra) -> URLSearchParams string with the values to compare against; currentPath() -> the
  // selection (opens its folder); onSelect(file); onError(text); against: words for the note ("this observation").
  U.fmtProfileValues = (s) => (s ? `${s.center_frequency_hz} Hz · ${s.sample_rate_hz} sps · ${s.gain_db} dB` : "—");
  U.mountProfileExplorer = function (prefix, opts) {
    const el = (id) => document.getElementById(`${prefix}-${id}`);
    const cell = (tr, text, cls) => { const td = document.createElement("td"); td.textContent = text; if (cls) td.className = cls; tr.appendChild(td); return td; };
    function render(view) {
      const crumbs = el("crumbs"); crumbs.textContent = "";
      view.breadcrumbs.forEach((b, i) => {
        if (i) { const sep = document.createElement("span"); sep.textContent = "/"; crumbs.appendChild(sep); }
        const btn = document.createElement("button"); btn.type = "button"; btn.textContent = i === 0 ? view.root : b.name;
        btn.addEventListener("click", () => browse(b.path)); crumbs.appendChild(btn);
      });
      const nProfiles = view.files.filter((f) => f.type === "profile").length;
      el("picker-note").textContent = `${view.dir}/ on the ALMITA server — ${view.dirs.length} folder(s), ${nProfiles} profile(s). `
        + `Compatibility is checked against ${opts.against || "the values above"}. Selecting never copies or overwrites a file.`;
      const tbody = el("table").querySelector("tbody"); tbody.textContent = "";
      const open = (label, path) => {
        const tr = document.createElement("tr"); cell(tr, label, "fx-name"); cell(tr, ""); cell(tr, "folder");
        const b = document.createElement("button"); b.type = "button"; b.textContent = "OPEN"; b.addEventListener("click", () => browse(path));
        cell(tr, "").appendChild(b); tbody.appendChild(tr);
      };
      if (view.parent) open("../", view.parent);
      for (const d of view.dirs) open(d.name + "/", d.path);
      for (const f of view.files) {
        const tr = document.createElement("tr"); const c = f.compatibility || {};
        cell(tr, f.name + (f.summary && f.summary.created_utc ? `\ncreated ${U.utc(f.summary.created_utc)}` : ""), "fx-name");
        cell(tr, f.valid ? U.fmtProfileValues(f.summary)
          + (f.spur_bins !== undefined && f.spur_bins !== null
             ? `\ninterference channels: ${f.spur_bins}${f.spur_warning ? " ⚠ more than usual" + (f.spur_regions_mhz && f.spur_regions_mhz.length ? " (at " + f.spur_regions_mhz.join(", ") + " MHz)" : "") : ""}` : "")
          : "—");
        cell(tr, !f.valid ? `REJECTED: ${f.error}` : (c.status === "INCOMPATIBLE" ? `REJECTED: ${c.reason}` : `${c.status}: ${c.reason}`));
        const b = document.createElement("button"); b.type = "button"; b.textContent = "SELECT"; b.disabled = !f.selectable;
        b.addEventListener("click", () => { el("picker").hidden = true; opts.onSelect(f); });
        cell(tr, "").appendChild(b);
        if (!f.selectable) tr.className = "row-warn";
        tbody.appendChild(tr);
      }
    }
    async function browse(dir) {
      const r = await U.api(`/api/observe/calibration-profiles/browse?${opts.query({ dir: dir || "" })}`, { timeoutMs: 30000 });
      if (!r.ok) { if (opts.onError) opts.onError(`could not browse the server: ${r.error.message}`); return false; }
      render(r.data.data);
      el("picker").hidden = false;
      return true;
    }
    el("browse").addEventListener("click", U.guard(el("browse"), async () => {
      const cur = (opts.currentPath() || "").trim();        // open where the current selection lives, else the root
      const dir = cur.startsWith("data/calibration/") ? cur.slice(0, cur.lastIndexOf("/")) : "";
      if (!(await browse(dir)) && dir) await browse("");
    }, "OPENING…"));
    el("close").addEventListener("click", () => { el("picker").hidden = true; });
    return { browse };
  };

  // ------------------------------------------------------------------ REAL operations (shared by PIPELINE, ALIGN and CALIBRATE)
  // Every job is a real ALMITA command started by /api/ops/*; the backend decides PASS / PARTIAL / FAIL from its exit code and result files.
  function mk(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
  U.mountReadout = function (kv, badge, intervalMs) {
    const p = U.poller(async () => {
      const r = await U.api("/api/ops/mount", { timeoutMs: 12000 });
      if (!r.ok) { U.setBadge(badge, "UNREADABLE"); return false; }
      const m = r.data.data;
      kv.textContent = "";
      const add = (k, v) => { kv.append(mk("dt", "", k), mk("dd", "", v)); };
      if (m.error) { U.setBadge(badge, "ERROR"); add("MOUNT", m.error); return true; }
      const idle = (m.eod_state === "Idle" || m.eod_state === "Ok") && !m.parked && (m.mount_state === "Idle" || m.mount_state === null);
      U.setBadge(badge, idle ? "IDLE" : String(m.mount_state || m.eod_state).toUpperCase());
      add("RA", U.raHours(m.ra_h)); add("DEC", U.decDeg(m.dec_deg)); add("TRACKING", String(m.tracking).toUpperCase());
      add("PARK", m.parked ? "PARKED" : "UNPARKED"); add("PIER", (m.pier || []).join(", ") || "—"); add("ONSTEP ERROR", String(m.onstep_error)); add("READ", U.utc(m.read_utc));
      return true;
    }, { intervalMs: intervalMs || 5000 });
    p.start();
    return p;
  };
  // ------------------------------------------------------------------ logs follow their last line (BL-098)
  // Every scrolling log box in the console uses ONE rule (operator 2026-11-06: "siempre aparezca visible la última
  // línea"): on its first fill, or while the operator is at the bottom, it shows the last line after every update;
  // if the operator scrolled up to read, it holds exactly there until they scroll back down. The box must be
  // REUSED between polls - a freshly created <pre> starts at the top (the bug REDUCE/SCIENCE had).
  const NEAR_BOTTOM_PX = 24;    // slack (~1-2 lines) so "at the bottom" survives sub-pixel rounding
  U.logAtBottom = (el) => el.scrollTop + el.clientHeight >= el.scrollHeight - NEAR_BOTTOM_PX;
  // A box filled while it is not displayed (a hidden step, a collapsed panel) has no height, so "the bottom" cannot be
  // set then: the operator's choice (follow / reading higher up) is remembered in data-tail-follow and a
  // ResizeObserver (plus a 1 s backstop) puts the last line in view as soon as the box gets a size - even if its job ended meanwhile and no
  // poll will come again (operator 2026-11-10: "siempre viendo ... la última línea en aparecer").
  const shown = (el) => el.clientHeight > 0;
  function watchTail(pre) {
    pre.addEventListener("scroll", () => { if (shown(pre)) pre.dataset.tailFollow = U.logAtBottom(pre) ? "1" : "0"; }, { passive: true });
    // only on the hidden -> shown edge: while the box is on screen, scrolling is the operator's alone
    let wasShown = shown(pre);
    const onAppear = () => {
      const now = shown(pre);
      if (now && !wasShown && pre.dataset.tailFollow !== "0") pre.scrollTop = pre.scrollHeight;
      wasShown = now;
    };
    if (window.ResizeObserver) new ResizeObserver(onAppear).observe(pre);       // at once, when the browser lays it out
    const backstop = setInterval(() => {                                         // and a 1 s backstop that needs no layout event
      if (!pre.isConnected && pre.dataset.tailFilled === "1") { clearInterval(backstop); return; }   // box replaced: done
      onAppear();
    }, 1000);
  }
  U.followTail = function (pre, apply) {
    const first = pre.dataset.tailFilled !== "1";
    if (first) watchTail(pre);
    const follow = first || (shown(pre) ? U.logAtBottom(pre) : pre.dataset.tailFollow !== "0");
    const top = pre.scrollTop;
    apply();
    pre.dataset.tailFilled = "1";
    pre.dataset.tailFollow = follow ? "1" : "0";
    pre.scrollTop = follow ? pre.scrollHeight : top;
  };
  // A job's log box inside `container`: the same node while it is the same job (scroll kept), a new one otherwise.
  U.jobLogPre = function (container, jobId) {
    let pre = container.querySelector("pre.job-log");
    if (!pre || pre.dataset.jobId !== String(jobId)) {
      if (pre) pre.remove();
      pre = document.createElement("pre");
      pre.className = "job-log";
      pre.dataset.jobId = String(jobId);
    }
    return pre;
  };

  // A job fact as one readable line: a long list (e.g. the 400 file signatures of a REDUCE PLAN) is summarised and a
  // huge object cut - the panel is for reading; the full value stays in the job's own result files (2026-11-10).
  const FACT_LIST_MAX = 8, FACT_TEXT_MAX = 600;
  U.factText = function (v) {
    if (Array.isArray(v) && v.length > FACT_LIST_MAX) return `${v.length} items (full list in the job's result files)`;
    const t = typeof v === "object" ? JSON.stringify(v) : String(v);
    return t.length > FACT_TEXT_MAX ? `${t.slice(0, FACT_TEXT_MAX)}… (${t.length} characters; full value in the job's result files)` : t;
  };

  U.jobPanel = function (container, badge, opts) {
    const o = Object.assign({ onEnd: null, onChange: null, onError: null, stopLabel: "STOP THIS JOB", afterLog: null }, opts || {});
    const st = { jobId: null, poller: null, last: null };
    const afterLogHome = o.afterLog ? o.afterLog.parentNode : null;   // where it goes back to when the panel is cleared
    const fail = (err) => { if (o.onError) o.onError(err); };
    function render(j) {
      st.last = j;
      // The panel is rebuilt on every poll (state/verdict/exit/artifacts can all change) EXCEPT the log <pre> of the
      // same job: it stays in place (a detached or brand-new node loses its scroll and starts at the top) and
      // U.followTail keeps its last line visible unless the operator scrolled up to read (BL-098).
      const oldLogPre = container.querySelector(".job-log");
      const keep = oldLogPre && oldLogPre.dataset.jobId === String(j.job_id) ? oldLogPre : null;
      const newLogText = j.log_tail || "";
      for (const child of Array.from(container.childNodes)) if (child !== keep) child.remove();
      if (badge) U.setBadge(badge, j.state === "RUNNING" ? "RUNNING" : j.verdict);
      const head = mk("div", "obs-summary");
      head.append(mk("div", "", `job ${j.job_id} · ${j.state} · ${j.verdict} · exit ${j.exit_code === null ? "—" : j.exit_code} · ${U.hms(j.elapsed_s)}`));
      if (j.detail) head.append(mk("div", "", j.detail));
      if (j.progress) head.append(mk("div", "", `real samples written so far: ${j.progress.samples_written}`));
      const f = j.facts || {};
      for (const k of Object.keys(f)) {
        const v = f[k];
        if (v === null || v === undefined || v === "") continue;
        head.append(mk("div", "muted", `${k}: ${U.factText(v)}`));
      }
      if (j.state === "RUNNING") {
        // The stop control comes FIRST and is styled as the page's danger action: while a real job runs (it may be
        // moving the mount) it must be the most visible thing in the panel, not a plain button under the details.
        const bar = mk("div", "obs-actions job-stop");
        const b = mk("button", "danger-action", o.stopLabel);
        b.type = "button";
        b.addEventListener("click", U.guard(b, async () => {
          if (!confirm(`${o.stopLabel} now?\n\nThis sends a clean stop (SIGINT) to the running job. It does NOT brake the mount: a GOTO already `
                       + "in progress may finish. To halt the mount itself at once, use Ekos or the hand controller.")) return;
          const r = await U.api(`/api/ops/stop/${j.job_id}`, { method: "POST", body: { confirm: true }, timeoutMs: 20000 });
          fail(r.ok ? null : r.error);
        }));
        bar.append(b, mk("span", "obs-summary", "clean stop (SIGINT) · a GOTO in progress may finish · to halt the mount at once use Ekos or the hand controller"));
        container.insertBefore(bar, keep);
      }
      container.insertBefore(head, keep);
      const logPre = keep || U.jobLogPre(container, j.job_id);
      if (!keep) container.appendChild(logPre);
      U.followTail(logPre, () => { if (logPre.textContent !== newLogText) logPre.textContent = newLogText; });
      if (o.afterLog) container.appendChild(o.afterLog);  // the page's own node (e.g. ALIGN's live reading): moved, never rebuilt here
      if (j.artifacts && j.artifacts.length) {
        const list = mk("div", "job-artifacts"), imgs = mk("div", "thumbs");
        list.append(mk("div", "muted", `artifacts in ${j.output_dir} (${j.artifacts.length})`));
        for (const a of j.artifacts) {
          const label = `${a.path.split("/").slice(-2).join("/")} · ${U.bytes(a.size)}`;
          if (!a.viewable) { list.append(mk("span", "muted", label + "  ")); continue; }
          const link = mk("a", "", label);
          link.href = "/api/ops/file?path=" + encodeURIComponent(a.path); link.target = "_blank"; link.rel = "noopener";
          list.append(link, document.createTextNode("  "));
          if (a.path.toLowerCase().endsWith(".png") && imgs.children.length < 8) {
            const im = mk("img"); im.src = link.href; im.alt = a.path; im.loading = "lazy"; im.style.maxWidth = "320px";
            const wrap = mk("a"); wrap.href = link.href; wrap.target = "_blank"; wrap.rel = "noopener"; wrap.appendChild(im); imgs.appendChild(wrap);
          }
        }
        container.append(list, imgs);
      }
      if (o.onChange) o.onChange(j);
    }
    st.attach = function (jobId) {
      if (st.poller) st.poller.stop();
      st.jobId = jobId;
      st.poller = U.poller(async () => {
        const r = await U.api(`/api/ops/job/${jobId}?tail=200`, { timeoutMs: 15000 });
        if (!r.ok) return false;
        render(r.data.data);
        if (r.data.data.state !== "RUNNING") { st.poller.stop(); if (o.onEnd) o.onEnd(r.data.data); }
        return true;
      }, { intervalMs: 2000 });
      st.poller.start();
    };
    st.start = async function (stage, params, confirmText) {
      const r = await U.api(`/api/ops/start/${stage}`, { method: "POST", body: { params, confirm: confirmText === undefined ? null : confirmText }, timeoutMs: 60000 });
      if (!r.ok) { fail(r.error); return false; }
      fail(null);
      st.attach(r.data.data.job_id);
      return true;
    };
    st.recover = async function (stage, opts) {     // after a reload: the backend, not this page, remembers the latest job of this stage
      const r = await U.api("/api/ops/jobs", { timeoutMs: 15000 });
      if (!r.ok) return;
      const row = (r.data.data || []).find((x) => x.stage === stage);
      // runningOnly: a reload re-adopts only a job that is still RUNNING (to see and STOP it); a finished one is not
      // brought back, so the page starts clean (ALIGN, operator 2026-10-17)
      if (row && (!(opts && opts.runningOnly) || row.state === "RUNNING")) st.attach(row.job_id);
    };
    // Clean stop (SIGINT) of this panel's job if it is RUNNING, then wait until the server reports it ended.
    // Resolves true when nothing is left running, false (with onError) when the stop failed or it did not end in time.
    st.stopAndWait = async function (timeoutMs) {
      const j = st.last;
      if (!j || j.state !== "RUNNING") return true;
      const s = await U.api(`/api/ops/stop/${j.job_id}`, { method: "POST", body: { confirm: true }, timeoutMs: 20000 });
      if (!s.ok) { fail(s.error); return false; }
      const end = Date.now() + (timeoutMs || 60000);
      while (Date.now() < end) {
        const r = await U.api(`/api/ops/job/${j.job_id}?tail=200`, { timeoutMs: 15000 });
        if (r.ok) { render(r.data.data); if (r.data.data.state !== "RUNNING") { if (st.poller) st.poller.stop(); return true; } }
        await new Promise((res) => setTimeout(res, 1000));
      }
      fail({ message: `job ${j.job_id} did not end within ${Math.round((timeoutMs || 60000) / 1000)} s of its stop - check it before planning again` });
      return false;
    };
    // Forget the shown job (its files stay on the server): the panel is empty again, as on a fresh page.
    st.clear = function () {
      if (st.poller) st.poller.stop();
      st.jobId = null; st.last = null;
      container.textContent = "";
      if (o.afterLog && afterLogHome) afterLogHome.appendChild(o.afterLog);
      if (badge) U.setBadge(badge, "—");
      if (o.onChange) o.onChange(null);
    };
    return st;
  };

  // ------------------------------------------------------------------ ALIGN ring pattern (shared by align.html and pipeline.html)
  U.ringConfig = function (radiiEl, pointsEl) {
    const radii = radiiEl.value.split(",").map((s) => s.trim()).filter((s) => s !== "").map(Number);
    const points = Number(pointsEl.value);
    const valid = radii.length >= 1 && radii.length <= 8 && radii.every((r) => Number.isFinite(r) && r > 0 && r <= 45) &&
      new Set(radii.map((r) => r.toFixed(9))).size === radii.length && Number.isInteger(points) && points >= 3 && points <= 64;
    return { radii, points, valid };
  };
  U.renderRingPatternTotal = function (rc, totalEl) {
    if (!rc.valid) { totalEl.textContent = "pattern: invalid ring radii / points (each radius 0-45° and unique, 1-8 rings, 3-64 points/ring)"; return; }
    totalEl.textContent = `pattern: center + ${rc.radii.length} ring(s) x ${rc.points} = ${1 + rc.radii.length * rc.points} positions (radii ${rc.radii.join(", ")}°)`;
  };
  // Exact-match check between a PLAN job's recorded request params (job.params, as the server stored it verbatim)
  // and the params the web would submit right now - used to detect an OBSOLETE PLAN (parameters or the selected
  // A/B/C centre changed since PLAN ran) so a stale preview/table is never presented as if it were current.
  U.paramsEqual = function (a, b) {
    if (!a || !b) return false;
    const norm = (o) => JSON.stringify({
      reference: o.reference, ring_radii: (o.ring_radii || []).map(Number), ring_points: Number(o.ring_points),
      capture_time: Number(o.capture_time), beam_fwhm: Number(o.beam_fwhm), min_elevation: Number(o.min_elevation),
      center_ra_hours: o.center_ra_hours === undefined ? null : Number(o.center_ra_hours),
      center_dec_deg: o.center_dec_deg === undefined ? null : Number(o.center_dec_deg),
    });
    return norm(a) === norm(b);
  };
  U.renderAlignPreview = function (facts, wrapEl, summaryEl, tableSelector, identity, temporalEl) {
    const tbody = document.querySelector(tableSelector + " tbody");
    if (!facts || !facts.planned_positions || !facts.pattern_config) { wrapEl.hidden = true; if (temporalEl) temporalEl.hidden = true; return; }
    wrapEl.hidden = false;
    const pc = facts.pattern_config;
    const idParts = [];
    if (identity) {
      if (identity.computedUtc) idParts.push(`PLAN computed ${U.utc(identity.computedUtc)}`);
      if (identity.areaLabel) idParts.push(`candidate ${identity.areaLabel}`);
      if (facts.center) idParts.push(`centre RA ${Number(facts.center.ra_hours).toFixed(4)} h / Dec ${Number(facts.center.dec_deg).toFixed(3)}°`);
    }
    summaryEl.textContent = (idParts.length ? idParts.join(" · ") + " · " : "") +
      `${pc.total_positions} positions (center + ${pc.ring_radii_deg.length} ring(s) x ${pc.ring_points_per_ring}, radii ${pc.ring_radii_deg.join(", ")}°) · ` +
      `max separation from center: ${U.finite(facts.max_separation_from_center_deg) ? facts.max_separation_from_center_deg.toFixed(4) : "?"}°`;
    // Temporal check across the WHOLE run (alignment.pattern_temporal_altitudes(), the SAME function RUN itself
    // re-runs before its first movement) - which point falls lowest, when, and by how much, not just an instant.
    if (temporalEl) {
      const tc = facts.temporal_check;
      if (tc && U.finite(tc.min_altitude_deg)) {
        temporalEl.hidden = false;
        temporalEl.textContent = (tc.ok === false ? "⚠ TEMPORAL CHECK FAILED — " : "✓ temporal check OK — ") +
          `minimum altitude over the ${Math.round((tc.run_duration_s || 0) / 60)} min run: ${tc.min_altitude_deg.toFixed(2)}° ` +
          `at point ${tc.min_altitude_point_index} (${U.utc(tc.min_altitude_utc)}) — margin ${tc.margin_deg >= 0 ? "+" : ""}${tc.margin_deg.toFixed(2)}° ` +
          `vs MIN ELEVATION ${tc.min_elevation_deg}°`;
        temporalEl.style.color = tc.ok === false ? "var(--warn,#e6b85c)" : "";
      } else {
        temporalEl.hidden = true;
      }
    }
    tbody.textContent = "";
    let ring = 0, inRing = 0;
    for (const row of facts.planned_positions) {
      if (row.index > 0) { inRing++; if (inRing > pc.ring_points_per_ring) { inRing = 1; ring++; } }
      const tr = document.createElement("tr");
      const cells = [row.index, row.index === 0 ? "center" : `ring ${ring + 1} (r=${pc.ring_radii_deg[ring]}°)`,
        U.raHours(row.ra_hours, 6), U.decDeg(row.dec_deg, 5), row.separation_from_center_deg.toFixed(4) + "°",
        U.finite(row.elapsed_offset_s) ? U.utcTime(row.capture_start_utc) + ` (t+${Math.round(row.elapsed_offset_s)}s)` : "—",
        U.finite(row.alt_min_deg) ? row.alt_min_deg.toFixed(2) + "°" : "—"];
      for (const c of cells) { const td = document.createElement("td"); td.textContent = c; tr.appendChild(td); }
      tbody.appendChild(tr);
    }
  };

  // ------------------------------------------------------------------ ALIGN Alt/Az sky view (zenith at centre, horizon at the edge)
  // Draws: altitude rings (30/60 deg) + horizon, N/E/S/O, an optional faint HI intensity overlay (a real but SYNTHETIC model, never
  // Almita data), and each area as an OUTLINE circle only (never individual capture points, per the design brief). The operator judges
  // physical obstructions (hills, buildings) visually - this view carries no obstacle model.
  // Perceptually ordered dark-blue -> teal -> yellow -> red ramp (t in [0,1]), used only for the HI4PI overlay.
  U.hi4piColormap = function (t) {
    t = Math.max(0, Math.min(1, t));
    const stops = [[6, 12, 40], [20, 80, 130], [40, 170, 150], [210, 210, 70], [230, 90, 60]];
    const seg = Math.min(stops.length - 2, Math.floor(t * (stops.length - 1)));
    const localT = t * (stops.length - 1) - seg;
    const a = stops[seg], b = stops[seg + 1];
    return [Math.round(a[0] + (b[0] - a[0]) * localT), Math.round(a[1] + (b[1] - a[1]) * localT), Math.round(a[2] + (b[2] - a[2]) * localT)];
  };

  U.drawSkyView = function (canvas, data, opts) {
    // Optional (backward compatible, ALIGN passes none of these): opts.colors {label: css}, opts.path [[az,alt],...]
    // drawn as the visiting order; per area: order (number shown before the label) and warn (dashed red outline).
    // opts.points [{az_deg, alt_deg, below_min}] (OBSERVE's grid): small white dots, red when below the minimum altitude,
    // the first one ringed; drawn over the path and under the areas.
    // opts.minAlt: the minimum-altitude circle, in green (OBSERVE).
    // opts.dotScale multiplies the point size; opts.ringFirst=false drops the ring on the first point (MONITOR).
    // opts.zoomToPoints: frame the view on the points with opts.zoomMargin (fraction of their extent, each side) -
    // the projection is linear on screen, so only the centre and the scale change and every layer follows (MONITOR).
    // opts.markers [{label, az_deg, alt_deg}]: named objects (ALIGN/OBSERVE: the Magellanic Clouds).
    const o = Object.assign({ selected: null, onPick: null, colors: null, path: null, points: null, minAlt: null, dotScale: 1, ringFirst: true,
                              zoomToPoints: false, zoomMargin: 0.3, markers: null }, opts || {});
    canvas.__skyArgs = [data, opts];                    // the DÍA/NOCHE switch redraws it with the same data (no request)
    const ctx = canvas.getContext("2d");
    const cssW = canvas.clientWidth || 320, cssH = canvas.clientHeight || 320;
    const dpr = U.pixelRatio();
    if (canvas.width !== Math.round(cssW * dpr) || canvas.height !== Math.round(cssH * dpr)) { canvas.width = Math.round(cssW * dpr); canvas.height = Math.round(cssH * dpr); }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const w = cssW, h = cssH;
    let cx = w / 2, cy = h / 2, R = Math.min(w, h) / 2 - 22;
    if (o.zoomToPoints && o.points && o.points.length) {
      const base = (az, alt) => { const r = R * (1 - Math.max(0, Math.min(90, alt)) / 90), t = (az * Math.PI) / 180; return [cx + r * Math.sin(t), cy - r * Math.cos(t)]; };
      const xy = o.points.filter((p) => p.alt_deg >= -5).map((p) => base(p.az_deg, p.alt_deg));
      if (xy.length) {
        let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
        for (const [x, y] of xy) { x0 = Math.min(x0, x); x1 = Math.max(x1, x); y0 = Math.min(y0, y); y1 = Math.max(y1, y); }
        const ext = Math.max(x1 - x0, y1 - y0, 8);
        const S = Math.max(1, Math.min(w, h) / (ext * (1 + 2 * o.zoomMargin)));
        cx = w / 2 + S * (cx - (x0 + x1) / 2); cy = h / 2 + S * (cy - (y0 + y1) / 2); R *= S;
      }
    }
    // the page's own theme (DÍA / NOCHE, styles.css tokens), never the OS theme
    const fg = U.cssVar("--text", "#e6edf1"), muted = U.cssRgba("--muted", 0.75, "#91a2ad"), ringBg = U.cssVar("--panel", "#121a20");
    const okColor = U.cssVar("--ok", "#55c985"), D = U.dataColor;
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = ringBg; ctx.beginPath(); ctx.arc(cx, cy, R + 14, 0, 2 * Math.PI); ctx.fill();
    canvas.__skyProj = { cx, cy, R };                   // the final projection (zoom included): U.skyAzAlt() inverts it
    const rFor = (altDeg) => R * (1 - Math.max(0, Math.min(90, altDeg)) / 90);
    const toXY = (azDeg, altDeg) => { const r = rFor(altDeg), t = (azDeg * Math.PI) / 180; return [cx + r * Math.sin(t), cy - r * Math.cos(t)]; };

    // Continuous HI4PI overlay (real map, beam-smoothed server-side): a small raster upscaled with smoothing for
    // a continuous, faint layer instead of discrete dots. Grid row 0 = North (top), col 0 = West (left) - the
    // server samples it in exactly this canvas orientation, so it blits directly onto the disk with no flipping.
    if (data.hi4pi_grid && data.hi4pi_grid.values_1e20cm2 && data.hi4pi_grid.values_1e20cm2.length) {
      const g = data.hi4pi_grid, n = g.n, vals = g.values_1e20cm2;
      const [vlo, vhi] = g.value_range_1e20cm2 && g.value_range_1e20cm2[1] > g.value_range_1e20cm2[0] ? g.value_range_1e20cm2 : [0, 1];
      let off = canvas.__hiOff;
      if (!off || off.width !== n) { off = document.createElement("canvas"); off.width = n; off.height = n; canvas.__hiOff = off; }
      const octx = off.getContext("2d");
      const img = octx.createImageData(n, n);
      for (let i = 0; i < n * n; i++) {
        const v = vals[i], px4 = i * 4;
        if (v === null || v === undefined) { img.data[px4 + 3] = 0; continue; }
        const t = Math.max(0, Math.min(1, (v - vlo) / Math.max(1e-9, vhi - vlo)));
        const [rr, gg, bb] = U.hi4piColormap(t);
        img.data[px4] = rr; img.data[px4 + 1] = gg; img.data[px4 + 2] = bb; img.data[px4 + 3] = 235;   // faint overall via ctx.globalAlpha below
      }
      octx.putImageData(img, 0, 0);
      ctx.save(); ctx.globalAlpha = 0.55; ctx.imageSmoothingEnabled = true; ctx.imageSmoothingQuality = "high";
      ctx.beginPath(); ctx.arc(cx, cy, R, 0, 2 * Math.PI); ctx.clip();
      ctx.drawImage(off, cx - R, cy - R, 2 * R, 2 * R);
      ctx.restore();
    }

    // altitude rings + horizon (drawn OVER the overlay so they stay legible)
    ctx.strokeStyle = muted; ctx.lineWidth = 1; ctx.font = "9px ui-monospace,monospace";
    for (const alt of [0, 30, 60]) {
      ctx.beginPath(); ctx.arc(cx, cy, rFor(alt), 0, 2 * Math.PI); ctx.stroke();
      const ty = cy - rFor(alt) - 2;
      ctx.fillStyle = ringBg; ctx.fillText(alt + "°", cx + 3, ty);
      ctx.fillStyle = muted; ctx.fillText(alt + "°", cx + 3, ty);
    }
    ctx.fillStyle = fg; ctx.beginPath(); ctx.arc(cx, cy, 2, 0, 2 * Math.PI); ctx.fill();          // zenith
    if (U.finite(o.minAlt) && o.minAlt > 0) {
      ctx.save(); ctx.strokeStyle = okColor; ctx.lineWidth = 2; ctx.setLineDash([6, 4]);
      ctx.beginPath(); ctx.arc(cx, cy, rFor(o.minAlt), 0, 2 * Math.PI); ctx.stroke(); ctx.restore();
      ctx.font = "10px ui-monospace,monospace"; ctx.fillStyle = okColor; ctx.fillText(`min ${o.minAlt}°`, cx - rFor(o.minAlt) * 0.71 - 4, cy + rFor(o.minAlt) * 0.71 + 12);
    }
    ctx.font = "bold 12px ui-monospace,monospace"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
    for (const [label, az] of [["N", 0], ["E", 90], ["S", 180], ["O", 270]]) {
      const [x, y] = toXY(az, -8);
      ctx.lineWidth = 3; ctx.strokeStyle = ringBg; ctx.strokeText(label, x, y);                    // halo so the label reads over any colour
      ctx.fillStyle = fg; ctx.fillText(label, x, y);
    }
    // Sun (context in both modes, small marker)
    if (data.sun) {
      const [x, y] = toXY(data.sun.az_deg, data.sun.alt_deg);
      ctx.fillStyle = data.sun.above_horizon ? D("#e6b85c") : (U.isDay() ? "rgba(168,100,0,0.35)" : "rgba(230,184,92,0.35)");
      ctx.beginPath(); ctx.arc(x, y, 5, 0, 2 * Math.PI); ctx.fill();
      ctx.strokeStyle = ringBg; ctx.lineWidth = 1; ctx.stroke();
    }
    // opts.markers [{label, az_deg, alt_deg}]: named sky objects (the Magellanic Clouds), dashed ring + label
    for (const m of o.markers || []) {
      if (m.alt_deg < 0) continue;
      const [x, y] = toXY(m.az_deg, m.alt_deg);
      ctx.save(); ctx.setLineDash([2, 2]); ctx.lineWidth = 1.5; ctx.strokeStyle = fg;
      ctx.beginPath(); ctx.arc(x, y, 7, 0, 2 * Math.PI); ctx.stroke(); ctx.restore();
      ctx.font = "10px ui-monospace,monospace"; ctx.textAlign = "center"; ctx.lineWidth = 3; ctx.strokeStyle = ringBg;
      ctx.strokeText(m.label, x, y + 15); ctx.fillStyle = fg; ctx.fillText(m.label, x, y + 15);
    }
    // areas: outline circles only, clickable when onPick is set (HI A/B/C)
    canvas.__hitAreas = [];
    const colors = Object.assign({ A: "#5cc8e6", B: "#9b8cf2", C: "#5ec98d", SUN: "#e6b85c" }, o.colors || {});
    for (const k of Object.keys(colors)) colors[k] = D(colors[k]);      // same hues; DAY darkens the ones that vanish on white
    const warnColor = D("#e5484d");
    if (o.path && o.path.length > 1) {                                   // visiting order, drawn under the areas
      ctx.save(); ctx.setLineDash([6, 4]); ctx.lineWidth = 1.5; ctx.strokeStyle = muted; ctx.beginPath();
      o.path.forEach(([az, alt], i) => { const [x, y] = toXY(az, alt); if (i) ctx.lineTo(x, y); else ctx.moveTo(x, y); });
      ctx.stroke(); ctx.restore();
    }
    if (o.points && o.points.length) {
      const dot = Math.max(0.22, Math.min(0.44, 9 / Math.sqrt(o.points.length))) * o.dotScale;   // 0.44 px at 400 points (operator)
      for (const p of o.points) {
        if (p.alt_deg < -5) continue;
        const [x, y] = toXY(p.az_deg, p.alt_deg);
        ctx.beginPath(); ctx.arc(x, y, dot, 0, 2 * Math.PI);
        // MONITOR's running campaign passes p.state: done green, failed orange, pending white; the current point is
        // drawn after the loop as a large red X. OBSERVE passes below_min instead.
        ctx.fillStyle = D(p.state === "done" ? "#39ff14" : p.state === "failed" ? "#e6b85c" : p.below_min ? "#e5484d" : "#ffffff");
        if (p.state !== "current") ctx.fill();
      }
      for (const p of o.points) {
        if (p.state !== "current" || p.alt_deg < -5) continue;
        const [x, y] = toXY(p.az_deg, p.alt_deg), k = 3.5;                                   // half size (operator)
        ctx.save(); ctx.lineCap = "round";
        ctx.strokeStyle = ringBg; ctx.lineWidth = 2.75;                                     // dark halo so it reads on any colour
        ctx.beginPath(); ctx.moveTo(x - k, y - k); ctx.lineTo(x + k, y + k); ctx.moveTo(x + k, y - k); ctx.lineTo(x - k, y + k); ctx.stroke();
        ctx.strokeStyle = D("#ff2d2d"); ctx.lineWidth = 1.5;
        ctx.beginPath(); ctx.moveTo(x - k, y - k); ctx.lineTo(x + k, y + k); ctx.moveTo(x + k, y - k); ctx.lineTo(x - k, y + k); ctx.stroke();
        ctx.restore();
      }
      const first = o.ringFirst ? o.points[0] : null;
      if (first && first.alt_deg >= -5) {
        const [x, y] = toXY(first.az_deg, first.alt_deg);
        ctx.strokeStyle = fg; ctx.lineWidth = 1.5; ctx.beginPath(); ctx.arc(x, y, dot + 4, 0, 2 * Math.PI); ctx.stroke();
      }
    }
    for (const area of data.areas || []) {
      const [x, y] = toXY(area.az_deg, area.alt_deg);
      const edge = toXY(area.az_deg, Math.max(-90, area.alt_deg - area.radius_deg));           // toward the horizon = a real angular radius on this projection
      const rPix = Math.max(4, Math.hypot(edge[0] - x, edge[1] - y));
      const isSel = o.selected === area.label;
      ctx.strokeStyle = ringBg; ctx.lineWidth = isSel ? 5 : 3.5; ctx.setLineDash(area.alt_deg < 0 ? [4, 3] : []);
      ctx.beginPath(); ctx.arc(x, y, rPix, 0, 2 * Math.PI); ctx.stroke();                          // dark halo first so the circle reads over any colour
      ctx.strokeStyle = area.warn ? warnColor : (colors[area.label] || fg); ctx.lineWidth = isSel ? 3 : 1.5;
      if (area.warn) ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.arc(x, y, rPix, 0, 2 * Math.PI); ctx.stroke(); ctx.setLineDash([]);
      if (isSel) { ctx.fillStyle = (colors[area.label] || fg) + "22"; ctx.beginPath(); ctx.arc(x, y, rPix, 0, 2 * Math.PI); ctx.fill(); }
      const ly = y - rPix - 8 < -h / 2 ? y + rPix + 12 : y - rPix - 8;
      const text = (area.order != null ? area.order + " " : "") + area.label + (area.warn ? " !" : "");
      ctx.font = "bold 11px ui-monospace,monospace"; ctx.lineWidth = 3; ctx.strokeStyle = ringBg; ctx.strokeText(text, x, ly);
      ctx.fillStyle = area.warn ? warnColor : (colors[area.label] || fg); ctx.fillText(text, x, ly);
      canvas.__hitAreas.push({ x, y, r: rPix, label: area.label, alt_deg: area.alt_deg });
    }
    if (!canvas.__skyClickBound) {
      canvas.__skyClickBound = true;
      canvas.addEventListener("click", (ev) => {
        if (!canvas.__onPick) return;
        const { x: mx, y: my } = U.pointerXY(ev, canvas);
        for (const a of canvas.__hitAreas || []) { if (Math.hypot(mx - a.x, my - a.y) <= Math.max(a.r, 14)) { canvas.__onPick(a.label); return; } }
      });
    }
    canvas.__onPick = o.onPick || null;
  };

  // A click on a drawSkyView canvas back to {az_deg, alt_deg}; null outside the horizon or before the first draw.
  U.skyAzAlt = function (canvas, ev) {
    const p = canvas.__skyProj;
    if (!p) return null;
    const q = U.pointerXY(ev, canvas);
    const dx = q.x - p.cx, dy = p.cy - q.y, r = Math.hypot(dx, dy);
    if (r > p.R) return null;
    return { az_deg: (((Math.atan2(dx, dy) * 180) / Math.PI) + 360) % 360, alt_deg: 90 * (1 - r / p.R) };
  };
  // Az/alt seen from (lat, lon) at `utc` -> RA (hours) / Dec (deg). Plain spherical astronomy with GMST: no
  // precession, nutation or refraction (well under 1 deg - for picking a region's centre, not for pointing).
  U.azAltToRaDec = function (azDeg, altDeg, latDeg, lonDeg, utc) {
    const d2r = Math.PI / 180, A = azDeg * d2r, a = altDeg * d2r, phi = latDeg * d2r;
    const sinDec = Math.sin(phi) * Math.sin(a) + Math.cos(phi) * Math.cos(a) * Math.cos(A);
    const dec = Math.asin(Math.max(-1, Math.min(1, sinDec)));
    const H = Math.atan2(-Math.sin(A) * Math.cos(a), Math.cos(phi) * Math.sin(a) - Math.sin(phi) * Math.cos(a) * Math.cos(A));
    const jd = new Date(utc).getTime() / 86400000 + 2440587.5;
    const lst = 18.697374558 + 24.06570982441908 * (jd - 2451545.0) + lonDeg / 15;
    const ra = (((lst - H / d2r / 15) % 24) + 24) % 24;
    return { ra_hours: ra, dec_deg: dec / d2r };
  };
  // The inverse: RA (hours) / Dec (deg) -> az/alt seen from (lat, lon) at `utc`. Same plain GMST astronomy (display only).
  U.raDecToAzAlt = function (raHours, decDeg, latDeg, lonDeg, utc) {
    const d2r = Math.PI / 180, phi = latDeg * d2r, dec = decDeg * d2r;
    const jd = new Date(utc).getTime() / 86400000 + 2440587.5;
    const lst = 18.697374558 + 24.06570982441908 * (jd - 2451545.0) + lonDeg / 15;
    const H = (lst - raHours) * 15 * d2r;
    const sinAlt = Math.sin(phi) * Math.sin(dec) + Math.cos(phi) * Math.cos(dec) * Math.cos(H);
    const alt = Math.asin(Math.max(-1, Math.min(1, sinAlt)));
    const az = Math.atan2(-Math.cos(dec) * Math.sin(H), Math.cos(phi) * Math.sin(dec) - Math.sin(phi) * Math.cos(dec) * Math.cos(H));
    return { az_deg: ((az / d2r) + 360) % 360, alt_deg: alt / d2r };
  };

  // Magellanic Clouds (J2000 centres), marked on ALIGN's and OBSERVE's maps (operator 2026-10-27).
  U.MAGELLANIC = [{ label: "LMC", ra_hours: 5.392, dec_deg: -69.756 }, { label: "SMC", ra_hours: 0.877, dec_deg: -72.829 }];
  U.magellanicMarkers = (obs, utc) => (obs ? U.MAGELLANIC.map((m) => ({ label: m.label, ...U.raDecToAzAlt(m.ra_hours, m.dec_deg, obs.latitude_deg, obs.longitude_deg, utc) })) : []);

  // dd/mm HH:MM in Chile's own time (America/Santiago follows its summer/winter change).
  U.chileStamp = function (utc) {
    const parts = {};
    for (const p of new Intl.DateTimeFormat("es-CL", { timeZone: "America/Santiago", day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).formatToParts(new Date(utc))) parts[p.type] = p.value;
    return `${parts.day}/${parts.month} ${parts.hour}:${parts.minute}`;
  };

  // Time stepper under a sky map (operator 2026-10-27; arrows instead of a slider, easier to hit): ◀ / ▶ move U.SKY_PROJECTION_STEP_H (2 h)
  // between the map's own instant and +24 h, label dd/mm HH:MM (+N h). Display only. onChange(hours) on every step;
  // reset() puts it back on "now" without calling onChange.
  U.SKY_PROJECTION_STEP_H = 2;
  U.skyTimeSlider = function (host, onChange) {
    const steps = 24 / U.SKY_PROJECTION_STEP_H;
    host.className = "sky-time";
    host.style.cssText = "display:flex;align-items:center;justify-content:center;gap:10px;max-width:420px;margin:4px auto;font:12px ui-monospace,monospace";
    const el = (tag, props) => Object.assign(document.createElement(tag), props);
    const prev = el("button", { type: "button", className: "mode-btn", textContent: "◀", title: `${U.SKY_PROJECTION_STEP_H} h earlier` });
    const next = el("button", { type: "button", className: "mode-btn", textContent: "▶", title: `${U.SKY_PROJECTION_STEP_H} h later (up to +24 h)` });
    prev.setAttribute("aria-label", `sky ${U.SKY_PROJECTION_STEP_H} h earlier`); next.setAttribute("aria-label", `sky ${U.SKY_PROJECTION_STEP_H} h later`);
    const label = el("b", { className: "sky-time-label" });
    label.style.cssText = "min-width:150px;text-align:center";
    host.replaceChildren(prev, label, next);
    let base = null, step = 0;
    const hours = () => step * U.SKY_PROJECTION_STEP_H;
    const at = () => (base ? new Date(new Date(base).getTime() + hours() * 3600000).toISOString() : null);
    const paint = () => {
      label.textContent = base ? `${U.chileStamp(at())} ${step ? `(+${hours()} h)` : "(now)"}` : "";
      prev.disabled = step === 0; next.disabled = step === steps;
    };
    const go = (d) => { const s = Math.max(0, Math.min(steps, step + d)); if (s === step) return; step = s; paint(); onChange(hours()); };
    prev.addEventListener("click", () => go(-1));
    next.addEventListener("click", () => go(1));
    paint();
    return {
      hours, at,
      setBase(utc) { base = utc; paint(); },
      reset() { step = 0; paint(); },
    };
  };
  // The projected sky layer (HI4PI + Sun) at `atUtc`, cached per instant and beam (the server caches too).
  const projCache = new Map();
  U.fetchSkyProjection = async function (atUtc, beamFwhm) {
    const minute = new Date(atUtc).toISOString().slice(0, 16) + ":00Z";
    const key = `${minute}|${beamFwhm || ""}`;
    if (projCache.has(key)) return projCache.get(key);
    const r = await U.api(`/api/ops/sky/projection?at=${encodeURIComponent(minute)}${beamFwhm ? `&beam_fwhm=${beamFwhm}` : ""}`, { timeoutMs: 30000 });
    if (!r.ok) throw new Error(U.errorText(r.error));
    if (projCache.size > 32) projCache.clear();
    projCache.set(key, r.data.data);
    return r.data.data;
  };

  // Horizontal colour-scale legend for the HI4PI overlay: real cm^-2 values at both ends, drawn on its own canvas.
  U.drawHi4piLegend = function (canvas, valueRange, unit) {
    canvas.__legendArgs = [valueRange, unit];           // redrawn by the DÍA/NOCHE switch
    const ctx = canvas.getContext("2d");
    const cssW = canvas.clientWidth || 300, cssH = canvas.clientHeight || 34;
    const dpr = U.pixelRatio();
    if (canvas.width !== Math.round(cssW * dpr) || canvas.height !== Math.round(cssH * dpr)) { canvas.width = Math.round(cssW * dpr); canvas.height = Math.round(cssH * dpr); }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);
    if (!valueRange) { return; }
    const barH = 10, barY = 4, barX = 2, barW = cssW - 4;
    for (let x = 0; x < barW; x++) {
      const [r, g, b] = U.hi4piColormap(x / (barW - 1));
      ctx.fillStyle = `rgb(${r},${g},${b})`;
      ctx.fillRect(barX + x, barY, 1, barH);
    }
    ctx.strokeStyle = U.cssRgba("--muted", 0.6, "#91a2ad"); ctx.strokeRect(barX, barY, barW, barH);
    ctx.font = "10px ui-monospace,monospace"; ctx.fillStyle = U.cssVar("--text", "#e6edf1"); ctx.textBaseline = "top";
    const fmt = (v) => (v * 1e20).toExponential(1).replace("e+", "e");
    ctx.textAlign = "left"; ctx.fillText(fmt(valueRange[0]), barX, barY + barH + 3);
    ctx.textAlign = "right"; ctx.fillText(fmt(valueRange[1]), barX + barW, barY + barH + 3);
    ctx.textAlign = "center"; ctx.fillText(unit || "N_HI (cm⁻²)", barX + barW / 2, barY + barH + 3);
  };

  window.AlmitaUI = U;
})();
