// ALMITA SURVEY page (operator 2026-12-22: "un botón que diga crear survey, y una caja desplegable donde seleccione el
// survey, que se cargará con avance y también que dé la opción de iniciar/continuar" ... "ninguna de las sesiones y sus
// datos deben aparecer en el survey"). Polls /api/survey/state?id=<chosen>: the survey's own tiles, passes and readings.
// START/CONTINUE makes the chosen survey the active one and starts the pilot (almita-survey, SIGINT on STOP). The map
// draws ONLY this survey's tiles; the HI4PI ghost behind is a reference image, not data.
(function () {
  "use strict";
  const U = window.AlmitaUI;
  const $ = (id) => document.getElementById(id);
  const strip = U.mountHeader("SURVEY", "ONE REGION · ONE SET OF SETTINGS · ITS OWN MAP");
  U.mountFooter();
  U.mountHealthStrip(strip);

  const canvas = $("sv-canvas"), ctx = canvas.getContext("2d");
  const W = canvas.width, H = canvas.height, R2 = Math.SQRT2, RAD = Math.PI / 180;
  let S = null, chosen = null, busy = false, hovered = null, polys = [];
  const ghosts = {};                                // HI4PI reference images: full resolution and smoothed to ALMITA's 20 deg beam
  let bg = "full", showTiles = true, logScale = false;
  let RD = null, rdAt = 0, rdFor = null;           // /api/survey/readings: each tile's area in its own tuned window + the reference               // view buttons: compare the survey with the sky it should resemble
  // the batch in progress (operator 2026-12-22: "me muestra la baldosa que está trabajando?"): its points come from the
  // batch's own capture plan (/api/sessions/points of last_batch.campaign_id), matched to this survey's tiles
  let work = { ids: new Set(), now: null, done: new Set(), label: "" };
  try { chosen = localStorage.getItem("almita-survey-chosen"); } catch (e) { /* private window */ }

  // ------------------------------------------------------------------ projection (galactic Mollweide, l to the LEFT)
  function project(l, b) {
    const lam = -((((l + 180) % 360) + 360) % 360 - 180) * RAD, phi = b * RAD;
    let th = phi;
    for (let k = 0; k < 30; k++) {
      const f = 2 * th + Math.sin(2 * th) - Math.PI * Math.sin(phi), d = 2 + 2 * Math.cos(2 * th);
      if (Math.abs(d) < 1e-9) break;
      th -= f / d;
      if (Math.abs(f) < 1e-9) break;
    }
    // the same mapping as STATUS (sky_tiles.js), so the HI4PI ghost image lines up
    return [(2 * R2 / Math.PI * lam * Math.cos(th) + 2 * R2) / (4 * R2) * W, (R2 - R2 * Math.sin(th)) / (2 * R2) * H];
  }
  function eqToGal(raDeg, decDeg) {              // J2000 -> galactic
    const ra = raDeg * RAD, dec = decDeg * RAD;
    const x = Math.cos(dec) * Math.cos(ra), y = Math.cos(dec) * Math.sin(ra), z = Math.sin(dec);
    const m = [[-0.0548755604, -0.8734370902, -0.4838350155], [0.4941094279, -0.4448296300, 0.7469822445], [-0.8676661490, -0.1980763734, 0.4559837762]];
    const gx = m[0][0] * x + m[0][1] * y + m[0][2] * z, gy = m[1][0] * x + m[1][1] * y + m[1][2] * z, gz = m[2][0] * x + m[2][1] * y + m[2][2] * z;
    return [((Math.atan2(gy, gx) / RAD) + 360) % 360, Math.asin(Math.max(-1, Math.min(1, gz))) / RAD];
  }
  // one tile = the square of side "spacing" around its centre, built in RA/Dec (how the survey laid it out)
  let ringN = {};                                   // tiles per Dec ring: a tile spans its ring's whole RA slot (360/n)
  function tilePoly(t, spacing) {
    const h = spacing / 2, ra0 = t.ra_hours * 15, dec0 = t.dec_deg, pts = [];
    const n = ringN[dec0] || 0;
    const cosd = n > 1 ? spacing / (360 / n) : Math.max(0.15, Math.cos(dec0 * RAD));   // dx / cosd = the slot's RA half-width
    const edge = [];
    for (let i = 0; i <= 6; i++) edge.push([-h + 2 * h * i / 6, -h]);
    for (let i = 1; i <= 6; i++) edge.push([h, -h + 2 * h * i / 6]);
    for (let i = 1; i <= 6; i++) edge.push([h - 2 * h * i / 6, h]);
    for (let i = 1; i < 6; i++) edge.push([-h, h - 2 * h * i / 6]);
    let prev = null, wraps = false;
    for (const [dx, dy] of edge) {
      const dec = Math.max(-89.9, Math.min(89.9, dec0 + dy)), [l, b] = eqToGal(ra0 + dx / cosd, dec), xy = project(l, b);
      if (prev && Math.abs(xy[0] - prev[0]) > W / 3) wraps = true;
      pts.push(xy); prev = xy;
    }
    return wraps ? null : pts;                      // a tile cut by the map's edge is skipped, not drawn across it
  }

  function draw() {
    ctx.clearRect(0, 0, W, H);
    ctx.save(); ctx.beginPath(); ctx.ellipse(W / 2, H / 2, W / 2 - 1, H / 2 - 1, 0, 0, 2 * Math.PI); ctx.fillStyle = "#05070a"; ctx.fill(); ctx.clip();
    const g = ghosts[bg];                            // in colour when the tiles are off, dimmed grey under them
    if (g) { ctx.filter = showTiles ? "grayscale(100%) brightness(55%) contrast(115%)" : "none"; ctx.drawImage(g, 0, 0, W, H); ctx.filter = "none"; }
    ctx.restore();
    ctx.save(); ctx.strokeStyle = "rgba(255,255,255,.08)"; ctx.lineWidth = 1.2;
    for (let l = -180; l <= 180; l += 30) { ctx.beginPath(); for (let b = -90; b <= 90; b += 2) { const [x, y] = project(Math.max(-179.999, Math.min(179.999, l)), b); b === -90 ? ctx.moveTo(x, y) : ctx.lineTo(x, y); } ctx.stroke(); }
    for (let b = -60; b <= 60; b += 30) { ctx.beginPath(); for (let l = -180; l <= 180; l += 2) { const [x, y] = project(Math.max(-179.999, Math.min(179.999, l)), b); l === -180 ? ctx.moveTo(x, y) : ctx.lineTo(x, y); } ctx.stroke(); }
    ctx.restore();
    ctx.save(); ctx.font = "600 20px system-ui,sans-serif"; ctx.textAlign = "center"; ctx.fillStyle = "rgba(255,255,255,.55)"; ctx.shadowColor = "#000"; ctx.shadowBlur = 6;
    for (const [l, b, t] of [[0, 0, "galactic centre"], [280.47, -32.89, "LMC"], [302.8, -44.3, "SMC"]]) { const [x, y] = project(l, b); ctx.fillText(t, x, y - 12); ctx.beginPath(); ctx.arc(x, y, 3, 0, 7); ctx.fill(); }
    { const [l, b] = eqToGal(0, -90), [x, y] = project(l, b); ctx.fillStyle = "rgba(127,216,255,.9)"; ctx.beginPath(); ctx.arc(x, y, 5, 0, 7); ctx.fill(); ctx.fillText("S celestial pole", x, y + 26); }
    ctx.restore();
    polys = [];
    const refMode = bg === "ref";                    // tiles coloured by GASS/HI4PI through the same beam and window
    if (!S || !S.tiles || (!showTiles && !refMode)) return;
    const passes = Math.max(1, S.definition.passes), spacing = S.definition.spacing_deg;
    ringN = {}; for (const t of S.tiles) ringN[t.dec_deg] = (ringN[t.dec_deg] || 0) + 1;
    const val = (t) => { const x = RD && RD.tiles[t.id]; return x ? (refMode ? x.reference : x.reading) : (refMode ? null : t.reading_mean); };
    const vals = S.tiles.map(val).filter((v) => typeof v === "number" && isFinite(v));
    const vmax = vals.length ? Math.max(...vals.map((v) => Math.max(v, 0))) : 0;
    for (const t of S.tiles) {
      const p = tilePoly(t, spacing);
      if (!p) continue;
      polys.push({ t, p });
      const f = Math.min(1, t.passes_done / passes);
      ctx.beginPath(); p.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y))); ctx.closePath();
      if (f > 0) {
        const tv = val(t);
        // LIN: share of the brightest tile. LOG: two decades below it to it - the faint sky (the Magellanic Clouds in
        // a 20 deg beam are ~3 % of the plane) becomes visible, as on the HI4PI image's log scale
        const r = !(vmax > 0 && typeof tv === "number") ? 0
          : logScale ? Math.max(0, Math.min(1, (Math.log10(Math.max(tv, vmax / 100)) - Math.log10(vmax / 100)) / 2)) : Math.max(0, tv) / vmax;
        // the survey's own line area, on the same cool ramp as STATUS; faint until all passes are in
        const c = [Math.round(40 + 190 * r), Math.round(90 + 150 * r), Math.round(170 + 85 * r)];
        ctx.fillStyle = `rgba(${c[0]},${c[1]},${c[2]},${(0.35 + 0.6 * f).toFixed(2)})`; ctx.fill();
        ctx.strokeStyle = f >= 1 ? "rgba(120,235,150,.95)" : "rgba(120,235,150,.6)"; ctx.setLineDash([]);
      } else if (t.behind_sun) { ctx.strokeStyle = "rgba(170,170,185,.6)"; ctx.setLineDash([4, 4]); }
      else { ctx.strokeStyle = "rgba(255,200,120,.75)"; ctx.setLineDash([]); }
      ctx.lineWidth = hovered === t ? 3.5 : 1.6; ctx.stroke(); ctx.setLineDash([]);
      if (work.ids.has(t.id)) {
        ctx.beginPath(); p.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y))); ctx.closePath();
        // red = this batch: filled while being captured, half-filled once captured (until REDUCE credits it), dashed while waiting
        if (work.now === t.id) { ctx.fillStyle = "rgba(255,60,60,.75)"; ctx.fill(); ctx.strokeStyle = "#ff3c3c"; ctx.lineWidth = 4; }
        else if (work.done.has(t.id)) { ctx.fillStyle = "rgba(255,60,60,.35)"; ctx.fill(); ctx.strokeStyle = "rgba(255,60,60,.9)"; ctx.lineWidth = 2.2; }
        else { ctx.strokeStyle = "rgba(255,60,60,.8)"; ctx.lineWidth = 2.2; ctx.setLineDash([6, 4]); }
        ctx.stroke(); ctx.setLineDash([]);
      }
    }
  }

  function inside(p, x, y) {
    let c = false;
    for (let i = 0, j = p.length - 1; i < p.length; j = i++) {
      if ((p[i][1] > y) !== (p[j][1] > y) && x < (p[j][0] - p[i][0]) * (y - p[i][1]) / (p[j][1] - p[i][1]) + p[i][0]) c = !c;
    }
    return c;
  }
  canvas.addEventListener("mousemove", (ev) => {
    const r = canvas.getBoundingClientRect(), x = (ev.clientX - r.left) * W / r.width, y = (ev.clientY - r.top) * H / r.height;
    const hit = polys.find((q) => inside(q.p, x, y));
    const t = hit ? hit.t : null;
    if (t !== hovered) { hovered = t; draw(); }
    $("sv-hover").textContent = t
      ? `${t.id} · RA ${t.ra_hours.toFixed(2)} h · Dec ${t.dec_deg.toFixed(1)}° · l ${t.l.toFixed(1)}° b ${t.b.toFixed(1)}° · passes ${t.passes_done}/${S.definition.passes} (attempts ${t.attempts})`
        + ((RD && RD.tiles[t.id]) ? ` · ALMITA ${RD.tiles[t.id].reading} %·km/s · reference ${RD.tiles[t.id].reference} K·km/s in ${RD.tiles[t.id].window_lsrk_km_s[0]}…${RD.tiles[t.id].window_lsrk_km_s[1]} km/s LSRK`
           : (t.reading_mean != null ? ` · line area ±60 km/s ${t.reading_mean} %·km/s` : "")) + (t.behind_sun ? " · behind the Sun now" : "")
        + (t.last_utc ? ` · last ${U.chileStamp(t.last_utc)}` : "")
      : "Hover a tile.";
  });

  // ------------------------------------------------------------------ the chosen survey
  function tuningText(d) {
    const c = d.frequency_switching_center;
    const where = c === "hi4pi" ? "per tile from HI4PI/GASS (model where GASS does not cover)" : c === "auto" ? "per tile from the rotation model"
      : c == null ? "fixed at the line's rest frequency" : `fixed at ${c} km/s LSRK`;
    const off = d.frequency_switching_offset_hz ? `${Math.round(d.frequency_switching_offset_hz / 1000)} kHz` : "600 kHz";
    return d.frequency_switching ? `tuning ${where} · switch ${off}` : "no frequency switching";
  }
  function render(d) {
    S = d.tiles ? d : null;
    const sel = $("sv-select"), have = new Set();
    const list = d.surveys || [];
    if (sel.options.length !== list.length || [...sel.options].some((o, i) => o.value !== list[i].survey_id)) {
      sel.textContent = "";
      for (const s of list) sel.append(new Option(`${s.survey_id} — ${s.name} (${Math.round(s.fraction * 100)} %)`, s.survey_id));
    }
    for (const s of list) have.add(s.survey_id);
    if (d.survey_id) sel.value = d.survey_id;
    const svc = d.service || {}, running = !!svc.active;
    if (!S) {
      $("sv-badge").textContent = list.length ? "CHOOSE ONE" : "NO SURVEY YET"; $("sv-badge").className = "badge status-unknown";
      $("sv-progress").textContent = list.length ? "" : "Press CREATE SURVEY to make the first one.";
      $("sv-settings").textContent = ""; $("sv-pilot").textContent = "";
      draw(); return;
    }
    const p = d.progress, def = d.definition, pil = d.pilot || {};
    $("sv-fill").style.width = `${(p.fraction * 100).toFixed(1)}%`;
    $("sv-progress").textContent = `${p.passes_done} / ${p.passes_total} passes · ${p.tiles_complete} / ${p.tiles} tiles complete · ${p.batches} batch(es)`
      + (p.behind_sun ? ` · ${p.behind_sun} tile(s) behind the Sun this season` : "") + (p.complete ? " · COMPLETE" : "");
    $("sv-settings").textContent = `${def.capture_seconds} s per point · ${def.passes} pass(es) per tile · ${def.batch_points} tiles per batch · `
      + `spacing ${def.spacing_deg}° · radius ${def.radius_deg}° around RA ${def.centre_ra_hours} h Dec ${def.centre_dec_deg}° · above ${def.min_altitude_deg}° · `
      + `${tuningText(def)} · ${def.keep_iq ? "raw IQ kept" : "spectra only (IQ deleted after REDUCE)"} · ${def.allow_simulator ? "SIMULATOR survey" : "real sky only (LX200)"}`;
    const mine = d.is_active;
    $("sv-pilot").textContent = mine
      ? `pilot: ${svc.state || "?"}${pil.state ? " · " + pil.state : ""}${pil.note ? " · " + pil.note : ""}`
      : (running ? `the pilot is running survey ${d.active_id} - STOP it before starting this one` : `not the active survey (active: ${d.active_id || "none"})`);
    const state = mine && running ? "RUNNING" : p.complete ? "COMPLETE" : p.passes_done ? "PAUSED" : "NOT STARTED";
    $("sv-badge").textContent = state;
    $("sv-badge").className = "badge " + (state === "RUNNING" || state === "COMPLETE" ? "status-ok" : "status-unknown");
    $("sv-go").textContent = p.passes_done || p.batches ? "CONTINUE" : "START";
    $("sv-go").disabled = busy || p.complete || running;
    $("sv-stop").disabled = busy || !(mine && running);
    $("map-badge").textContent = `${p.tiles} TILES`;
    draw();
  }

  const DONE = new Set(["success", "failed"]);
  async function loadWork(d) {
    const lb = d && d.last_batch, pil = (d && d.pilot) || {};
    const live = d && d.is_active && d.service && d.service.active && lb && lb.campaign_id && /CAPTURING|REDUCING|PLANNING/.test(pil.state || "");
    if (!live) { if (work.ids.size) { work = { ids: new Set(), now: null, done: new Set(), label: "" }; draw(); } $("sv-work").textContent = ""; return; }
    const r = await U.api(`/api/sessions/points?id=${encodeURIComponent(lb.campaign_id)}`, { timeoutMs: 20000 });
    if (!r || !r.ok || !r.data || !r.data.ok) return;
    const pts = (r.data.data.points || []).slice().sort((a, b) => Number(a.scan_order) - Number(b.scan_order));
    const near = (ra, dec) => {                       // the survey tile this planned point belongs to
      let best = null, bd = 1e9;
      for (const t of S.tiles) {
        const dra = ((ra - t.ra_hours) * 15 + 540) % 360 - 180, ddec = dec - t.dec_deg;
        const dd = Math.pow(dra * Math.cos(dec * RAD), 2) + ddec * ddec;
        if (dd < bd) { bd = dd; best = t; }
      }
      return best && bd < Math.pow(S.definition.spacing_deg * 0.75, 2) ? best.id : null;
    };
    const ids = new Set(), done = new Set();
    let now = null, nDone = 0;
    for (const p of pts) {
      const id = near(Number(p.ra), Number(p.dec));
      if (!id) continue;
      ids.add(id);
      if (DONE.has(p.capture_status)) { done.add(id); nDone++; }
      else if (!now && pil.state === "CAPTURING") now = id;
    }
    work = { ids, now, done };
    $("sv-work").textContent = `batch ${lb.batch_id} · ${pil.state} · ${nDone}/${pts.length} points captured`
      + (now ? ` · now: ${now}` : pil.state === "REDUCING" ? " · reducing the batch" : "");
    draw();
  }

  async function loadReadings(sid) {                 // every minute, or at once when another survey is chosen
    if (!sid || (sid === rdFor && Date.now() - rdAt < 60000)) return;
    rdAt = Date.now(); rdFor = sid;
    const r = await U.api(`/api/survey/readings?id=${encodeURIComponent(sid)}`, { timeoutMs: 60000 });
    RD = r && r.ok && r.data && r.data.ok ? r.data.data : null;
    setNote(); draw();
  }
  async function load() {
    const q = chosen ? `?id=${encodeURIComponent(chosen)}` : "";
    const r = await U.api("/api/survey/state" + q, { timeoutMs: 20000 });
    if (r && r.ok && r.data && r.data.ok) { $("error-banner").hidden = true; render(r.data.data); loadWork(r.data.data); loadReadings(r.data.data.survey_id); }
    else if (chosen) { chosen = null; try { localStorage.removeItem("almita-survey-chosen"); } catch (e) { /* */ } load(); }
  }
  $("sv-select").addEventListener("change", () => {
    chosen = $("sv-select").value;
    try { localStorage.setItem("almita-survey-chosen", chosen); } catch (e) { /* private window */ }
    hovered = null; load();
  });

  // ------------------------------------------------------------------ START/CONTINUE, STOP (confirmed on the page itself)
  function ask(text, onYes) {
    const box = $("sv-confirm");
    box.textContent = "";
    const yes = document.createElement("button"), no = document.createElement("button");
    yes.type = no.type = "button"; yes.textContent = "YES"; no.textContent = "NO";
    yes.addEventListener("click", () => { box.hidden = true; onYes(); });
    no.addEventListener("click", () => { box.hidden = true; });
    box.append(text + " ", yes, " ", no);
    box.hidden = false;
  }
  async function go() {
    if (!S) return;
    busy = true; $("sv-note").textContent = "making it the active survey…";
    let r = await U.api("/api/survey/select", { method: "POST", body: { survey_id: S.survey_id }, timeoutMs: 30000 });
    if (r.ok) { $("sv-note").textContent = "starting the pilot…"; r = await U.api("/api/survey/start", { method: "POST", body: { confirm: true }, timeoutMs: 240000 }); }
    busy = false;
    $("sv-note").textContent = r.ok ? "pilot started - it plans the first batch now" : `failed: ${U.errorText(r.error)}`;
    load();
  }
  async function stop() {
    busy = true; $("sv-note").textContent = "stopping (the current point ends cleanly first, up to ~3 min)…";
    const r = await U.api("/api/survey/stop", { method: "POST", body: { confirm: true }, timeoutMs: 240000 });
    busy = false;
    $("sv-note").textContent = r.ok ? "stop requested - progress is saved; CONTINUE picks up where it left" : `STOP failed: ${U.errorText(r.error)}`;
    load();
  }
  $("sv-go").addEventListener("click", () => S && ask(`${$("sv-go").textContent} ${S.survey_id}? The pilot moves the mount and uses the SDR by itself, batch after batch, until STOP.`, go));
  $("sv-stop").addEventListener("click", () => ask("STOP the survey pilot? The point being captured ends cleanly and the batch is reduced on the next CONTINUE.", stop));

  // ------------------------------------------------------------------ CREATE SURVEY
  $("sv-new").addEventListener("click", () => { $("sv-create").hidden = false; $("sv-form").elements.survey_id.focus(); });
  $("sv-cancel").addEventListener("click", () => { $("sv-create").hidden = true; });
  $("sv-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target.elements;
    $("sv-form-note").textContent = "creating…";
    const r = await U.api("/api/survey/create", { method: "POST", timeoutMs: 60000, body: {
      survey_id: f.survey_id.value.trim(), name: f.name.value.trim(), whole_sky: true,
      params: { allow_simulator: f.allow_simulator.checked, min_altitude_deg: Number(f.min_altitude_deg.value) } } });
    if (!r.ok) { $("sv-form-note").textContent = `not created: ${U.errorText(r.error)}`; return; }
    const d = r.data.data;
    $("sv-form-note").textContent = `created ${d.survey_id}: ${d.tiles} tiles, ${d.passes_total} passes`;
    chosen = d.survey_id;
    try { localStorage.setItem("almita-survey-chosen", chosen); } catch (e) { /* private window */ }
    $("sv-create").hidden = true;
    load();
  });
  // the one recipe, spelled out under the form (whole_sky_recipe on the server); the lowest altitude is the operator's
  let recipe = null;
  function recipeText() {
    if (!recipe) return;
    const alt = Number($("sv-form").elements.min_altitude_deg.value);
    const MARGIN = 2;                                 // survey.ALT_MARGIN_DEG: the pilot needs the tile this much above the floor
    const top = Math.floor(Math.abs(recipe.site_lat_deg) - MARGIN);   // above this the pole tile is never reachable
    const ok = isFinite(alt) && alt >= 5 && alt <= top;
    const decMax = ok ? Math.min(90, recipe.site_lat_deg + 90 - alt - MARGIN) : NaN;
    $("sv-recipe").textContent = !ok ? `Lowest altitude: a number between 5° and ${top}° (the pole stays at ${Math.abs(recipe.site_lat_deg).toFixed(1)}° here).`
      : `Every survey is the same recipe: the whole sky ${recipe.site || "this site"} can reach above ${alt}° (Dec −90° to ${decMax > 0 ? "+" : ""}${decMax.toFixed(1)}°) · `
      + `tiles every ${recipe.spacing_deg}° · ${recipe.passes} pass · ${recipe.capture_seconds} s per point · frequency switching tuned per tile from HI4PI/GASS · `
      + `${recipe.batch_points} tiles per batch · away from the Sun (${recipe.sun_avoid_deg}°) · spectra only.`
      + (ok && alt < 20 ? " Below 20° the beam takes in ground and city." : "");
  }
  $("sv-form").elements.min_altitude_deg.addEventListener("input", recipeText);
  U.api("/api/survey/recipe", { timeoutMs: 20000 }).then((r) => {
    if (r && r.ok && r.data && r.data.ok) { recipe = r.data.data; recipeText(); }
  });

  for (const kind of ["full", "beam"]) {
    const im = new Image();
    im.onload = () => { ghosts[kind] = im; draw(); };
    im.src = `/api/status/sky-ghost.png?kind=${kind}`;
  }
  const BG_NOTE = {
    full: "Background: HI4PI at full resolution (16 arcmin; its southern sky is Parkes GASS, the north Effelsberg EBHIS) - HI column density, log scale 1-300 ×10²⁰ cm⁻².",
    beam: "Background: the same HI4PI map smoothed to ALMITA's 20° beam - roughly what this dish can see. Compare the survey with this one.",
    none: "No background: only this survey's own tiles.",
    ref: "Reference AS SURVEYED: each tile coloured by GASS (Parkes) through the 20° beam (HI4PI model north of Dec +1), integrated over the same LSRK window that tile was tuned to - what ALMITA should show. Toggle it against the survey.",
  };
  function setNote() {
    const cmp = RD && RD.n_tiles ? ` Survey tiles coloured by their area inside each one's tuned window (not ±60 km/s). ALMITA vs reference on ${RD.n_tiles} tiles: r = ${RD.r} (shapes only: % of Tsys vs K).` : "";
    $("sv-bg-note").textContent = BG_NOTE[bg] + (showTiles || bg === "none" || bg === "ref" ? "" : " Shown in colour (tiles off).") + cmp;
  }
  function setView() {
    $("sv-tiles").textContent = showTiles ? "TILES ON" : "TILES OFF";
    $("sv-tiles").setAttribute("aria-pressed", String(showTiles));
    document.querySelectorAll(".sv-bg").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.bg === bg)));
    setNote();
    if (!showTiles) { hovered = null; $("sv-hover").textContent = "Tiles off."; }
    draw();
  }
  $("sv-tiles").addEventListener("click", () => { showTiles = !showTiles; setView(); });
  $("sv-scale").addEventListener("click", () => { logScale = !logScale; $("sv-scale").textContent = logScale ? "SCALE LOG" : "SCALE LIN"; draw(); });
  document.querySelectorAll(".sv-bg").forEach((b) => b.addEventListener("click", () => { bg = b.dataset.bg; setView(); }));
  setView();
  load();
  setInterval(() => { if (!busy) load(); }, 10000);
})();
