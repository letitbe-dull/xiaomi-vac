/**
 * Xiaomi Vac Card — "Atlas".
 * Map-forward, calm, native. Swipe between the vacuum image and the map(s);
 * persistent chrome (status/battery + vibrancy control tray). Infinite loop.
 *
 *   type: custom:xiaomi-vac-card
 *   vacuum: vacuum.kevin_jonas
 * Optional: map (camera), water/fan/activeMap (select), display toggles
 *
 * Map data comes from the integration's vector endpoint
 * (/api/xiaomi_vac/map/{entry_id}) — room polygons, walls, path, dock, etc.
 */

const ACCENT = {            // state-driven accent (information, not decoration)
  cleaning: "#30b65a", returning: "#e8973a", paused: "#e8973a",
  error: "#e2483d", docked: "#5b6470", idle: "#5b6470", unknown: "#5b6470",
};
// states in which the vacuum can be moving — the map poll runs at the MQTT
// frame cadence (~3s) during these, 8s otherwise (see _pollMs)
const _ACTIVE_STATES = new Set(["cleaning", "returning", "paused"]);
// room fill palette (translucent so it reads on light or dark floors)
const ROOM_TINTS = [
  ["rgba(90,150,220,.30)", "rgba(90,150,220,.85)"],
  ["rgba(70,185,160,.30)", "rgba(70,185,160,.85)"],
  ["rgba(210,170,90,.32)", "rgba(210,170,90,.9)"],
  ["rgba(170,130,220,.30)", "rgba(170,130,220,.85)"],
  ["rgba(225,120,140,.30)", "rgba(225,120,140,.85)"],
  ["rgba(120,190,90,.30)", "rgba(120,190,90,.85)"],
];
const HTML_ESCAPES = {
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
};
const cap = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : "");
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => HTML_ESCAPES[c]);
const roomIndexById = (rooms) => Object.fromEntries((rooms || []).map((r, i) => [r.id, i]));

// model short-form: "dreame.vacuum.mb1808" -> "dreame.mb1808" (strips the middle "vacuum" segment)
const modelShort = (m) => {
  if (!m) return "";
  const model = String(m);
  const p = model.split(".");
  return (p.length >= 3 && p[1] === "vacuum") ? p[0] + "." + p.slice(2).join(".") : model;
};
// shape 1 is the default fallback for unmapped models
const MODEL_SHAPE = Object.fromEntries([
  [1, ["dreame.mb1808","dreame.mc1808","xiaomi.e101gb","xiaomi.ov21cn","xiaomi.ov21gl","xiaomi.ov31gl","xiaomi.ov42gl","xiaomi.ov43gb","xiaomi.pv21cn","xiaomi.pv32cn","dreame.md1808","dreame.p2008","dreame.p2140a","dreame.p2140o","dreame.p2140p","ijai.v10","ijai.v14","roidmi.v66"]],
  [2, ["dreame.p2029","dreame.p2028","dreame.p2028a","dreame.p2150b","dreame.p2150o"]],
  [3, ["xiaomi.ov51gl","ijai.v2","ijai.v3","xiaomi.c104","rockrobo.v1","xiaomi.d110ch","xiaomi.d103cn","xiaomi.d102gl","xiaomi.d102ev","xiaomi.d101","xiaomi.c107","xiaomi.c102gl","xiaomi.c102cn","xiaomi.c101eu","xiaomi.c101","dreame.p2114a","dreame.p2114o","dreame.r2210","dreame.r2209","dreame.r2211o","dreame.r2228","dreame.r2228o","dreame.r2228z","dreame.r2232a","dreame.r2233","dreame.r2246","dreame.r2247","dreame.r2254","dreame.s5"]],
  [4, ["ijai.v17","ijai.v18","ijai.v19","xiaomi.b106eu"]],
  [5, ["dreame.p2041","dreame.p2041o"]],
  [6, ["dreame.p2009","dreame.p2036"]],
  [7, ["dreame.p2157","dreame.p2259","dreame.p1250a"]],
  [8, ["ijai.v13","ijai.v1","viomi.v24"]],
  [9, ["dreame.p1248o"]],
  [10, ["xiaomi.d106gl","xiaomi.c103","xiaomi.b108gl"]],
  [11, ["viomi.v12","xiaomi.ov71gl","viomi.v13","xiaomi.b106bk","xiaomi.d109gl","dreame.r2215","dreame.r2216o","dreame.r2235"]],
  [12, ["xiaomi.b112","xiaomi.b112gl","xiaomi.c108","viomi.v45"]],
  [13, ["xiaomi.b112bk"]],
  [14, ["viomi.v19"]],
  [15, ["viomi.v40","viomi.v17","viomi.v38","viomi.v22","viomi.v15"]],
  [16, ["viomi.v35"]],
  [17, ["viomi.v23"]],
].flatMap(([shape, ids]) => ids.map((id) => [id, shape])));

const lottieSrc = (model, state) => {
  const shape = MODEL_SHAPE[modelShort(model)] || 1;
  const anim = { cleaning: "vacuuming", returning: "returning", paused: "paused" }[state] || "charging";
  return `/xiaomi-vac-card/lottie/shape-${shape}-${anim}.json`;
};
let _lottieP = null;
const _lottieData = {};
const loadLottie = () => {
  if (window.lottie) return Promise.resolve(window.lottie);
  return _lottieP || (_lottieP = new Promise((res) => {
    const s = document.createElement("script");
    s.src = "/xiaomi-vac-card/lottie.min.js";
    s.onload = () => res(window.lottie);
    s.onerror = () => { _lottieP = null; res(null); };
    document.head.appendChild(s);
  }));
};
const fetchLottie = (src) => {
  if (!_lottieData[src]) _lottieData[src] = fetch(src).then((r) => r.json()).catch(() => null);
  return _lottieData[src];
};
// "rgba(90,150,220,.30)" -> [r,g,b,a] for direct canvas pixel writes
const parseRGBA = (s) => {
  const n = (s.match(/[\d.]+/g) || []).map(Number);
  return [n[0] | 0, n[1] | 0, n[2] | 0, n[3] == null ? 1 : n[3]];
};

// Tray icons use HA's bundled MDI set via <ha-icon> so they render identically
// to native cards (the old hand-rolled SVGs were janky and inconsistent).
const MDI = {
  play: "mdi:play", pause: "mdi:pause", dock: "mdi:home-map-marker",
  locate: "mdi:map-marker-radius", fan: "mdi:fan", water: "mdi:water", map: "mdi:layers",
  tools: "mdi:tools", zone: "mdi:vector-rectangle", zoomReset: "mdi:fit-to-screen-outline",
};
const ZONE_CLEAN_MODELS = new Set([
  "ijai.vacuum.v17",
  "ijai.vacuum.v18",
  "ijai.vacuum.v19",
  "xiaomi.vacuum.c107",
  "xiaomi.vacuum.d101",
  "xiaomi.vacuum.d102ev",
  "xiaomi.vacuum.d102gl",
  "xiaomi.vacuum.d109gl",
  "xiaomi.vacuum.e101gb",
  "xiaomi.vacuum.ov21gl",
  "xiaomi.vacuum.ov21cn",
  "xiaomi.vacuum.ov43gb",
  "xiaomi.vacuum.ov51gl",
  "xiaomi.vacuum.ov71gl",
  "xiaomi.vacuum.pv21cn",
  "xiaomi.vacuum.pv32cn",
]);
// Shared page-swipe feel — used by both _setupSwipe (vacuum-image <-> map
// pages) and _setupZoomDraw's own single-finger drag-to-page-swipe (a
// zoomable map page owns every pointer that lands on it outright, so it
// replicates this instead of handing the gesture off to _setupSwipe and
// risking a race on whichever finger lands first in a pinch).
const SWIPE_TH = 8, SWIPE_COMMIT = 0.16, SWIPE_VEL = 0.45;
// Union across all models — `key` is the translation_key sensor.py assigns,
// kept in sync with its XiaomiSensorDescription catalogue by hand.
// _consumableRows() drops the ones a given device doesn't expose.
const CONSUMABLES = [
  { key: "main_brush_life", icon: "mdi:broom", label: "Main brush" },
  { key: "side_brush_life", icon: "mdi:broom", label: "Side brush" },
  { key: "filter_life", icon: "mdi:air-filter", label: "Filter" },
  { key: "mop_life", icon: "mdi:layers-triple-outline", label: "Mop pad" },
  { key: "dust_bag_life", icon: "mdi:trash-can-outline", label: "Dust bag" },
  { key: "detergent_life", icon: "mdi:cup-water", label: "Detergent" },
  { key: "sensor_life", icon: "mdi:leak", label: "Sensors" },
];
// `charging` overlays a bolt — docked-and-charging reads identically to
// docked-and-full otherwise (same grey accent, same fill bar).
const batteryIcon = (p, charging) =>
  `<svg viewBox="0 0 26 24"><rect x="1" y="6.5" width="20" height="11" rx="2.5" fill="none" stroke="currentColor" stroke-width="1.6"/><rect x="22.5" y="9.5" width="2" height="5" rx="1" fill="currentColor"/><rect x="3" y="8.5" width="${Math.max(0, 0.16 * p)}" height="7" rx="1" fill="currentColor"/>` +
  (charging ? `<path d="M12.4,7 L8.4,12.6 L11,12.6 L10.4,17 L14.4,11.2 L11.8,11.2 Z" fill="var(--xv-card)" stroke="currentColor" stroke-width="0.7" stroke-linejoin="round"/>` : "") +
  `</svg>`;
const vacuumFallbackSvg = () =>
  `<svg class="vac-fallback" viewBox="0 0 220 220" aria-hidden="true">
    <circle cx="110" cy="112" r="86" fill="none" stroke="currentColor" stroke-width="3"/>
    <path d="M24 111c8 3 15 8 19 15 10 41 37 70 67 70s57-29 67-70c4-7 11-12 19-15" fill="none" stroke="currentColor" stroke-width="7" stroke-linecap="round"/>
    <circle cx="110" cy="66" r="23" fill="var(--xv-card)" stroke="currentColor" stroke-width="3"/>
    <rect x="105" y="150" width="10" height="24" rx="5" fill="var(--xv-card)" stroke="currentColor" stroke-width="2"/>
    <path d="M47 102h126" stroke="currentColor" stroke-width="1.4" opacity=".25"/>
  </svg>`;
const TOGGLE_DEFAULTS = {
  show_vacuum_page: true,
  show_map: true,
  show_controls: true,
  show_fan: true,
  show_water: true,
  show_active_map: true,
  show_room_labels: true,
  allow_room_cleaning: true,
  allow_zone_cleaning: true,
  show_consumables: true,
  show_zoom: true,
  max_zoom: 6,
};

class XiaomiVacCard extends HTMLElement {
  static getConfigElement() { return document.createElement("xiaomi-vac-card-editor"); }
  static getStubConfig(hass) {
    const vac = Object.keys(hass.states).find((e) => e.startsWith("vacuum."));
    const map = Object.keys(hass.states).find((e) => e.startsWith("camera.") && e.endsWith("_map"));
    return { vacuum: vac || "vacuum.xiaomi_vac", ...(map ? { map } : {}) };
  }

  setConfig(config) {
    this._config = config || {};
    this._sel = new Set();        // selected room ids
    this._pendSel = {};           // optimistic select values, keyed by entity_id
    this._pendSelT = {};
    this._mapsData = [];          // list of map vectors from the endpoint
    this._zoneMode = false;
    this._zoneRect = null;
    this._pages = [];
    this._pos = 1; this._real = 0;
    this._fetchedFor = null;
    if (this._anim) { this._anim.destroy(); this._anim = null; }
    this._animWrap = null; this._animSrc = null;
    if (this._root) { this.innerHTML = ""; this._root = null; }
  }
  set hass(hass) {
    const prev = this._hass;
    this._hass = hass;
    if (!this._config) return;
    if (!this._root) this._build();
    if (this._hint) return;
    this._maybeFetch();
    // `hass` is replaced on EVERY state change anywhere in HA; only repaint when
    // an entity WE show actually changed (strict-equality per the frontend docs).
    if (prev && !this._relevantChanged(prev, hass)) return;
    try { this._update(); } catch (e) { console.error("[xiaomi-vac-card]", e); }
  }
  _relevantChanged(a, b) {
    const eids = [
      this._config.vacuum,
      this._batteryEid(),
      this._waterEid(),
      this._fanEid(),
      this._activeMapEid(),
      ...CONSUMABLES.map((c) => this._consumableEid(c.key)).filter(Boolean),
    ];
    return eids.some((e) => (a.states[e]) !== (b.states[e]));
  }
  // Auto-detected via the entity registry (device_id + translation_key) rather
  // than guessing an entity_id from the vacuum's object_id — the select's slug
  // isn't guaranteed to match the vacuum's (renamed device, id collision, etc).
  _activeMapEid() {
    if (this._config.activeMap) return this._config.activeMap;
    return this._registryEid("select", "active_map") ||
      `select.${this._base()}_active_map`;   // fallback if registry lookup misses
  }
  // Entity ids are localised on non-English installs (sensor.la_kelly_bateria),
  // so the battery/fan/water guesses from the vacuum's object_id miss there too.
  // Explicit card option first, then registry, then the English guess.
  _batteryEid() {
    return this._config.battery || this._registryEid("sensor", "battery") ||
      `sensor.${this._base()}_battery`;
  }
  _fanEid() {
    return this._config.fan || this._registryEid("select", "fan_speed") ||
      `select.${this._base()}_fan_speed`;
  }
  _waterEid() {
    return this._config.water || this._registryEid("select", "water_level") ||
      `select.${this._base()}_water_level`;
  }
  // Find the entity on the vacuum's device with this translation_key; cached
  // per key while the hit still has a state. Null when the registry misses.
  _registryEid(domain, key) {
    this._regEidCache = this._regEidCache || {};
    const hit = this._regEidCache[key];
    if (hit && this._st(hit)) return hit;
    const ents = this._hass && this._hass.entities;
    const vacEnt = ents && ents[this._config.vacuum];
    const deviceId = vacEnt && vacEnt.device_id;
    if (!ents || !deviceId) return null;
    const found = Object.keys(ents).find((eid) =>
      eid.startsWith(domain + ".") &&
      ents[eid].device_id === deviceId &&
      ents[eid].translation_key === key);
    if (found) this._regEidCache[key] = found;
    return found || null;
  }
  // Same registry-lookup pattern as _activeMapEid(): the consumable sensors'
  // entity_id can carry an area-name prefix HA auto-generates on first setup
  // (e.g. "sensor.nappali_julika_neni_main_brush_life"), so guessing from the
  // vacuum's own object_id would miss them — resolve by device_id + the
  // translation_key sensor.py assigns each one instead.
  _consumableEid(key) { return this._registryEid("sensor", key); }
  
  // One row per sensor the integration actually provides.
  _consumableRows() {
    return CONSUMABLES.flatMap((c) => {
      const eid = this._consumableEid(c.key);
      const st = eid && this._st(eid);
      if (!st || st.attributes.restored) return [];
      const n = Number(st.state);
      const pct = Number.isNaN(n) ? null : Math.max(0, Math.min(100, n));
      return [{ ...c, eid, pct }];
    });
  }
  getCardSize() { return 10; }   // ~50px/unit; the card is a fixed 520px
  connectedCallback() {
    // The map endpoint reflects the MQTT P-frame cadence (~3s) while the
    // vacuum is moving, so poll at that rate then; 8s otherwise. Chained
    // setTimeout (not setInterval) so a slow fetch can never overlap itself.
    // The generation stops a fetch still in flight across a detach/re-attach
    // (dashboard edit mode moves cards) from starting a second chain.
    const gen = this._pollGen = (this._pollGen || 0) + 1;
    const tick = () => {
      this._poll = setTimeout(() => {
        Promise.resolve(this._refreshMap()).finally(() => {
          if (this.isConnected && this._pollGen === gen) tick();
        });
      }, this._pollMs());
    };
    tick();
    // Pause polling while scrolled off-screen (a long dashboard mounts every
    // card at once); _refreshMap also guards on document visibility.
    if ("IntersectionObserver" in window) {
      this._io = new IntersectionObserver((es) => { this._onScreen = es.some((e) => e.isIntersecting); });
      this._io.observe(this);
    } else { this._onScreen = true; }
  }
  disconnectedCallback() {
    clearTimeout(this._poll);
    if (this._io) { this._io.disconnect(); this._io = null; }
    if (this._ro) { this._ro.disconnect(); this._ro = null; }
    if (this._anim) { this._anim.destroy(); this._anim = null; }
  }

  _base() { return (this._config.vacuum || "").split(".")[1] || ""; }
  // Poll cadence: fast while the vacuum could be moving (the P-frame stream
  // updates the served position every ~3s), relaxed otherwise.
  _pollMs() {
    const st = this._st(this._config.vacuum);
    return st && _ACTIVE_STATES.has(st.state) ? 3000 : 8000;
  }
  _st(eid) { return this._hass && this._hass.states[eid]; }
  _svc(d, s, data = {}) { this._hass.callService(d, s, data); }
  _enabled(name) { return this._config[name] !== false; }
  _mapOffset() { return this._enabled("show_vacuum_page") ? 1 : 0; }
  // Settles a possibly-cloned carousel position (0 or N+1, the loop clones)
  // to its real 1..N equivalent — shared by _setupSwipe's own grab-during-
  // snap handling and _setupZoomDraw's replica of it.
  _realPos() {
    const n = this._pages.length;
    return ((this._pos - 1) % n + n) % n + 1;
  }
  _entryId() {
    const eid = this._config.map || this._config.vacuum;
    const ent = this._hass && this._hass.entities && this._hass.entities[eid];
    return ent && ent.config_entry_id;
  }

  /* ---------------- data ---------------- */
  _maybeFetch() {
    const target = this._config.map || this._config.vacuum;
    if (this._fetchedFor === target) return;
    this._fetchedFor = target;
    this._refreshMap();
  }
  async _refreshMap() {
    if (!this._hass || !this._config.vacuum) return;
    if (!this._enabled("show_map")) return;
    // Don't poll the API for a tab in the background or a card scrolled out of
    // view. `_onScreen` is undefined until the observer first fires — treat that
    // as visible so the very first fetch isn't skipped.
    if (document.visibilityState === "hidden" || this._onScreen === false) return;
    // Resolve server-side from the entity_id (robust); fall back to entry_id.
    const target = this._entryId() || this._config.map || this._config.vacuum;
    try {
      const r = await this._hass.callApi("GET", `xiaomi_vac/map/${encodeURIComponent(target)}`);
      const maps = (r && Array.isArray(r.maps)) ? r.maps : [];
      const changed = JSON.stringify(maps) !== JSON.stringify(this._mapsData);
      this._mapsData = maps;
      if (changed) { this._rebuild(); this._update(); }
    } catch (e) {
      if (!this._warned) { this._warned = true; console.warn("[xiaomi-vac-card] map fetch failed:", e && e.message ? e.message : e); }
      if (this._mapsData.length) { this._mapsData = []; this._rebuild(); this._update(); }
    }
  }
  // Rebuilding the track resets the DOM; never do it mid-swipe (it would yank the
  // carousel) or mid-pinch/pan (it would yank the pointer capture out from under
  // the user's fingers — the gesture would just silently stop responding).
  // Defer to the next settle, and keep the user on their current page.
  _rebuild() {
    const track = this._root && this._root.querySelector(".track");
    if (this._down || this._zoomDown || (track && track.classList.contains("anim"))) {
      this._pendingRebuild = true;
      return;
    }
    this._buildPages(true);
  }

  /* ---------------- build shell ---------------- */
  _build() {
    this._root = document.createElement("ha-card");
    if (!this._config.vacuum) {
      this._hint = true;
      this._root.innerHTML =
        `<div style="padding:18px;color:var(--secondary-text-color);font-size:14px">` +
        `Set a <b style="color:var(--primary-text-color)">vacuum</b> entity in the card configuration.</div>`;
      this.appendChild(this._root);
      return;
    }
    this._hint = false;
    this._root.innerHTML = `
      <style>
        :host,ha-card{--xv-accent:${ACCENT.docked};
          --xv-card:var(--ha-card-background,var(--card-background-color,#fff));
          --xv-ink:var(--primary-text-color);--xv-muted:var(--secondary-text-color);
          --xv-floor:var(--secondary-background-color,#eef1f5);}
        ha-card{overflow:hidden;position:relative;height:520px;border-radius:var(--ha-card-border-radius,20px);container-type:inline-size}
        .vp{position:absolute;inset:0;overflow:hidden;touch-action:pan-y}
        .track{display:flex;height:100%;will-change:transform}
        .track.anim{transition:transform .34s cubic-bezier(.32,.72,0,1)}
        .slide{flex:0 0 100%;height:100%;position:relative;overflow:hidden}
        .topbar{position:absolute;top:0;left:0;right:0;z-index:5;display:flex;align-items:center;
          justify-content:space-between;padding:16px 18px;pointer-events:none;
          background:linear-gradient(180deg,var(--xv-card),transparent)}
        .status{display:flex;align-items:center;gap:8px;font-size:15px;font-weight:600;color:var(--xv-ink)}
        .dot{width:9px;height:9px;border-radius:50%;background:var(--xv-accent);
          box-shadow:0 0 0 4px color-mix(in srgb,var(--xv-accent) 18%,transparent);transition:background .3s}
        .batt{display:flex;align-items:center;gap:6px;font-size:14px;font-weight:500;color:var(--xv-ink)}
        .batt .btxt{line-height:1;transform:translateY(1px)}
        .batt .bicon{display:flex}
        .batt svg{width:23px;height:23px;display:block}
        .pg-img{display:flex;flex-direction:column;align-items:center;justify-content:center;
          background:radial-gradient(120% 90% at 50% 0%,var(--xv-card),var(--xv-floor))}
        .pg-img .stage{width:200px;height:200px;display:grid;place-items:center}
        .lottie-wrap{width:100%;height:100%;transform:scale(3);transform-origin:50% 38%}
        .lottie-wrap svg{display:block}
        .vac-fallback{width:100%;height:100%;color:color-mix(in srgb,var(--xv-muted) 55%,transparent);
          transform:scale(.333);transform-origin:50% 38%}
        .pg-img .nm{margin-top:20px;font-size:20px;font-weight:600;color:var(--xv-ink)}
        .pg-img .sub{margin-top:2px;font-size:13px;color:var(--xv-muted)}
        /* pad the map into the visible window so room polygons never draw under
           the status bar or the floating tray — the SVG scales to fit the inset */
        .pg-map{background:radial-gradient(120% 90% at 50% 0%,var(--xv-card),var(--xv-floor));
          box-sizing:border-box;padding:56px 14px 92px}
        .pg-map svg{width:100%;height:100%;display:block;transform-origin:0 0}
        .map-badge{position:absolute;top:64px;right:20px;z-index:4;background:var(--xv-accent);color:#fff;
          font-size:11px;font-weight:700;letter-spacing:.03em;text-transform:uppercase;padding:5px 10px;
          border-radius:9px;box-shadow:0 4px 12px color-mix(in srgb,var(--xv-accent) 40%,transparent);
          pointer-events:none}
        .zone-btn{position:absolute;top:64px;left:20px;z-index:5;width:36px;height:36px;border:0;border-radius:11px;
          background:color-mix(in srgb,var(--xv-card) 88%,transparent);
          backdrop-filter:blur(12px) saturate(180%);-webkit-backdrop-filter:blur(12px) saturate(180%);
          color:var(--xv-ink);display:grid;place-items:center;cursor:pointer;
          box-shadow:0 2px 10px rgba(0,0,0,.14);transition:background .2s,color .2s}
        .zone-btn ha-icon{--mdc-icon-size:20px}
        .zone-btn.on{background:var(--xv-accent);color:#fff}
        .zone-btn:focus-visible{outline:2px solid var(--xv-accent);outline-offset:2px}
        .pg-map.zoning svg{cursor:crosshair;touch-action:none}
        .pg-map.zoning .rm{pointer-events:none}
        /* pan-y (inherited from .vp) at scale 1 so a thumb on the map still
           scrolls the dashboard; the browser only loses the touch once the
           map is actually zoomed and panning it means something. */
        .pg-map.zoomable.zoomed svg{touch-action:none}
        .pg-map svg.zoom-anim{transition:transform .25s ease}
        .zoom-reset{position:absolute;bottom:110px;right:20px;z-index:5;width:36px;height:36px;border:0;border-radius:11px;
          background:color-mix(in srgb,var(--xv-card) 88%,transparent);
          backdrop-filter:blur(12px) saturate(180%);-webkit-backdrop-filter:blur(12px) saturate(180%);
          color:var(--xv-ink);display:grid;place-items:center;cursor:pointer;
          box-shadow:0 2px 10px rgba(0,0,0,.14)}
        .zoom-reset ha-icon{--mdc-icon-size:20px}
        .zoom-reset:focus-visible{outline:2px solid var(--xv-accent);outline-offset:2px}
        .zone-rect{fill:color-mix(in srgb,var(--xv-accent) 20%,transparent);stroke:var(--xv-accent);
          stroke-width:0.08;stroke-dasharray:0.22 0.14}
        .zonetag{position:absolute;left:50%;bottom:150px;z-index:6;transform:translateX(-50%);
          background:var(--xv-accent);color:#fff;font-size:13px;font-weight:600;padding:10px 16px;border-radius:12px;
          box-shadow:0 6px 18px rgba(0,0,0,.25);opacity:0;transition:opacity .18s,transform .18s;
          pointer-events:none;white-space:nowrap;cursor:pointer;border:0}
        .zonetag.show{opacity:1;transform:translateX(-50%) translateY(-5px);pointer-events:auto}
        .zonetag.show:not(.ready){opacity:.92;background:#2b2f36;color:#fff;box-shadow:0 0 0 1px rgba(255,255,255,.22),0 6px 18px rgba(0,0,0,.25);cursor:default}
        .rm{cursor:pointer;transition:stroke-width .12s}
        /* a mouse click triggers :focus (not :focus-visible), so the UA default
           outline paints a near-black ring hugging the path — kill it on tap */
        .rm:focus{outline:none}
        /* selection feedback is driven by the real selected state, not focus, so a
           mouse tap (no :focus-visible) still shows the room outlined in the accent */
        .rm[aria-pressed="true"]{stroke:var(--xv-accent)!important;stroke-width:0.2!important}
        /* keyboard focus ring (mouse taps never match :focus-visible) */
        .rm:focus-visible{outline:none;stroke:var(--xv-accent)!important;stroke-width:0.2!important}
        .dots{position:absolute;left:0;right:0;bottom:84px;z-index:6;display:flex;gap:7px;justify-content:center;pointer-events:none}
        .dots button{pointer-events:auto;padding:8px 3px;margin:-8px 0;border:0;background:none;cursor:pointer;display:flex;align-items:center}
        .dots i{width:6px;height:6px;border-radius:50%;background:color-mix(in srgb,var(--xv-ink) 25%,transparent);transition:.25s}
        .dots i.on{background:var(--xv-accent);width:18px;border-radius:3px}
        .dots button:focus-visible{outline:2px solid var(--xv-accent);outline-offset:3px;border-radius:6px}
        /* transient pill: fan/water level feedback (uniform tray has no inline labels) */
        .toast{position:absolute;left:50%;bottom:108px;z-index:6;transform:translateX(-50%) translateY(4px);
          background:#2b2f36;color:#fff;font-size:12px;font-weight:600;padding:7px 13px;border-radius:11px;
          opacity:0;transition:opacity .18s,transform .18s;pointer-events:none;white-space:nowrap;box-shadow:0 0 0 1px rgba(255,255,255,.22),0 6px 18px rgba(0,0,0,.25)}
        .toast.show{opacity:.96;transform:translateX(-50%) translateY(-2px)}
        .roomtag{position:absolute;left:50%;bottom:108px;z-index:6;transform:translateX(-50%);
          background:var(--xv-accent);color:#fff;font-size:13px;font-weight:600;padding:10px 16px;border-radius:12px;
          box-shadow:0 6px 18px rgba(0,0,0,.25);opacity:0;transition:opacity .18s,transform .18s;
          pointer-events:none;white-space:nowrap;cursor:pointer;border:0}
        .roomtag.show{opacity:1;transform:translateX(-50%) translateY(-5px);pointer-events:auto}
        /* consumable-status panel: a collapsible sheet above the tray, toggled by
           the .act-consumables button — same frosted-glass treatment as .tray */
        .consum-panel{position:absolute;left:14px;right:14px;bottom:74px;z-index:8;
          background:color-mix(in srgb,var(--xv-card) 88%,transparent);
          backdrop-filter:blur(22px) saturate(180%);-webkit-backdrop-filter:blur(22px) saturate(180%);
          border:.5px solid color-mix(in srgb,var(--xv-ink) 8%,transparent);border-radius:16px;
          box-shadow:0 8px 30px rgba(0,0,0,.18);padding:0 14px;max-height:0;overflow:hidden;
          opacity:0;transform:translateY(6px);pointer-events:none;transition:opacity .18s,transform .18s,max-height .22s,padding .22s}
        .consum-panel.show{opacity:1;transform:translateY(0);pointer-events:auto;max-height:280px;overflow:auto;padding:8px 14px}
        .consum-row{display:flex;align-items:center;gap:10px;padding:7px 0}
        .consum-row+.consum-row{border-top:1px solid color-mix(in srgb,var(--xv-ink) 8%,transparent)}
        .consum-row ha-icon{--mdc-icon-size:20px;color:var(--xv-muted);flex:0 0 auto}
        .consum-row .cn{flex:1 1 auto;font-size:13px;color:var(--xv-ink);font-weight:500}
        .consum-row .cbar{width:56px;height:5px;border-radius:3px;
          background:color-mix(in srgb,var(--xv-ink) 10%,transparent);overflow:hidden;flex:0 0 auto}
        .consum-row .cbar i{display:block;height:100%;border-radius:3px}
        .consum-row .cpct{width:34px;text-align:right;font-size:12px;font-weight:600;color:var(--xv-muted);flex:0 0 auto}
        .act-consumables.on{background:var(--xv-accent);color:#fff}
        /* uniform segmented control (cf. the native climate card): every button
           equal width, the active action filled with the state accent */
        .tray{position:absolute;left:14px;right:14px;bottom:14px;z-index:7;
          background:color-mix(in srgb,var(--xv-card) 70%,transparent);
          backdrop-filter:blur(22px) saturate(180%);-webkit-backdrop-filter:blur(22px) saturate(180%);
          border:.5px solid color-mix(in srgb,var(--xv-ink) 8%,transparent);border-radius:18px;
          box-shadow:0 8px 30px rgba(0,0,0,.12);display:flex;align-items:stretch;gap:6px;padding:6px}
        .b{flex:1 1 0;min-width:0;height:48px;border-radius:12px;border:0;cursor:pointer;
          background:color-mix(in srgb,var(--xv-ink) 7%,transparent);color:var(--xv-ink);display:grid;place-items:center;
          transition:transform .08s ease,background .2s,color .2s,box-shadow .2s}
        .b:hover{background:color-mix(in srgb,var(--xv-ink) 13%,transparent)}
        .b:active{transform:scale(.94)}
        .b ha-icon{--mdc-icon-size:24px}
        .b.on{background:var(--xv-accent);color:#fff;
          box-shadow:0 4px 14px color-mix(in srgb,var(--xv-accent) 42%,transparent)}
        .b.on:hover{background:var(--xv-accent)}
        .b:focus-visible{outline:2px solid var(--xv-accent);outline-offset:2px}
        /* narrow cards: shrink uniformly, then drop water before things spill */
        @container (max-width:340px){ .tray{gap:5px;padding:5px} .b{height:44px} .b ha-icon{--mdc-icon-size:22px} }
        @container (max-width:240px){ .cyc-water{display:none} .act-consumables{display:none} }
        @media (prefers-reduced-motion:reduce){.track.anim{transition:none}.dot,.b{transition:none}
          .b:active{transform:none}}
      </style>
      <div class="vp" tabindex="0" role="group" aria-label="Vacuum and map — use left and right arrow keys to switch"><div class="track"></div></div>
      <div class="topbar">
        <div class="status"><span class="dot"></span><span class="stxt" aria-live="polite">—</span></div>
        <div class="batt"><span class="btxt">—</span><span class="bicon"></span></div>
      </div>
      <button class="zone-btn" title="Draw a cleaning zone" aria-label="Draw a cleaning zone" aria-pressed="false" style="display:none"><ha-icon icon="${MDI.zone}"></ha-icon></button>
      <button class="zoom-reset" title="Reset zoom" aria-label="Reset zoom" style="display:none"><ha-icon icon="${MDI.zoomReset}"></ha-icon></button>
      <div class="dots"></div>
      <div class="toast"></div>
      <button class="roomtag"></button>
      <button class="zonetag"></button>
      <div class="consum-panel"></div>
      <div class="tray">
        <button class="b act-start" title="Start / pause" aria-label="Start or pause"><ha-icon icon="${MDI.play}"></ha-icon></button>
        <button class="b act-dock" title="Return to dock" aria-label="Return to dock"><ha-icon icon="${MDI.dock}"></ha-icon></button>
        <button class="b act-locate" title="Locate" aria-label="Locate vacuum"><ha-icon icon="${MDI.locate}"></ha-icon></button>
        <button class="b cyc-fan" title="Suction" aria-label="Cycle suction level"><ha-icon icon="${MDI.fan}"></ha-icon></button>
        <button class="b cyc-water" title="Water level" aria-label="Cycle water level"><ha-icon icon="${MDI.water}"></ha-icon></button>
        <button class="b cyc-map" title="Active map" aria-label="Cycle active map"><ha-icon icon="${MDI.map}"></ha-icon></button>
        <button class="b act-consumables" title="Consumables" aria-label="Show consumable status"><ha-icon icon="${MDI.tools}"></ha-icon></button>
      </div>`;
    this.appendChild(this._root);

    const q = (s) => this._root.querySelector(s);
    q(".act-start").onclick = () => {
      const st = this._st(this._config.vacuum);
      const cleaning = st && st.state === "cleaning";
      this._setPending(cleaning ? "paused" : "cleaning");
      if (!cleaning && this._sel.size) return this._cleanSelected();
      this._svc("vacuum", cleaning ? "pause" : "start", { entity_id: this._config.vacuum });
    };
    q(".act-dock").onclick = () => {
      this._setPending("returning");
      this._svc("vacuum", "return_to_base", { entity_id: this._config.vacuum });
    };
    q(".act-locate").onclick = () => this._svc("vacuum", "locate", { entity_id: this._config.vacuum });
    q(".cyc-fan").onclick = () => this._cycleFan();
    q(".cyc-water").onclick = () => this._cycleSelect(this._waterEid());
    q(".cyc-map").onclick = () => this._cycleSelect(this._activeMapEid());
    q(".zone-btn").onclick = () => this._toggleZone();
    q(".zoom-reset").onclick = () => this._resetZoom();
    q(".zonetag").onclick = () => this._confirmZone();
    q(".roomtag").onclick = () => this._cleanSelected();
    q(".act-consumables").onclick = () => {
      q(".consum-panel").classList.toggle("show");
      q(".act-consumables").classList.toggle("on", q(".consum-panel").classList.contains("show"));
    };

    this._setupSwipe();
    this._buildPages();
  }

  /* ---------------- pages / carousel ---------------- */
  _maps() {
    // active map first, then any other floors the device reported
    return (this._mapsData || [])
      .filter((m) => m && m.rooms)
      .sort((a, b) => (b.active ? 1 : 0) - (a.active ? 1 : 0));
  }
  _buildPages(keep) {
    const vac = this._st(this._config.vacuum);
    const name = (vac && vac.attributes.friendly_name) || "Vacuum";
    const model = vac && vac.attributes.model;
    const imgPage = this._enabled("show_vacuum_page")
      ?
      `<div class="slide pg-img"><div class="stage"><div class="lottie-wrap">${vacuumFallbackSvg()}</div></div>` +
      `<div class="nm">${esc(name)}</div><div class="sub">${esc(model || "")}</div></div>`
      : "";
    const mapOffset = this._mapOffset();
    const mapPages = this._enabled("show_map")
      ? this._maps().map((m, i) =>
          `<div class="slide pg-map" data-mi="${i + mapOffset}">` +
          (m.active ? `<div class="map-badge">Active</div>` : "") +
          `${this._mapSVG(m)}</div>`)
      : [];
    this._pages = [...(imgPage ? [imgPage] : []), ...mapPages];

    const track = this._root.querySelector(".track");
    const N = this._pages.length;
    // on a live rebuild (map poll) keep the user on the page they were viewing
    const want = keep ? Math.min(Math.max(this._real | 0, 0), N - 1) : 0;
    if (N > 1) {
      // clone last+first onto the ends so the carousel loops seamlessly
      track.innerHTML = this._pages[N - 1] + this._pages.join("") + this._pages[0];
      this._pos = want + 1;
    } else {
      track.innerHTML = this._pages[0] || "";
      this._pos = 0;
    }
    this._real = N > 1 ? this._pos - 1 : 0;
    this._wirePage();
    this._renderDots();
    requestAnimationFrame(() => { this._w = this._root.querySelector(".vp").clientWidth; this._setX(false); });
  }
  _renderDots() {
    const dots = this._root.querySelector(".dots");
    const N = this._pages.length;
    dots.innerHTML = N > 1
      ? this._pages.map((_, i) =>
          `<button data-i="${i}" aria-label="${i === 0 ? "Vacuum" : "Map " + i}"${i === this._real ? ' aria-current="true"' : ""}><i class="${i === this._real ? "on" : ""}"></i></button>`).join("")
      : "";
    dots.querySelectorAll("button").forEach((b) => { b.onclick = () => this._goTo(Number(b.dataset.i)); });
  }
  // Jump straight to a real page (dots / future buttons). Ignored mid-flight so a
  // tap during the snap can't strand the track on a clone.
  _goTo(i) {
    const N = this._pages.length;
    if (N <= 1 || i === this._real) return;
    const track = this._root.querySelector(".track");
    if (track.classList.contains("anim") || this._down) return;
    this._pos = i + 1;
    this._setX(true);
  }
  _wirePage() {
    this._root.querySelectorAll(".rm").forEach((r) => {
      const toggle = () => {
        if (this._blockClick || this._zoneMode || !this._enabled("allow_room_cleaning")) return;
        const id = Number(r.dataset.id);
        this._sel.has(id) ? this._sel.delete(id) : this._sel.add(id);
        this._syncRooms();
      };
      r.onclick = toggle;
      r.onkeydown = (e) => {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); }
      };
    });
    this._root.querySelectorAll(".pg-map").forEach((pg) => {
      const svg = pg.querySelector("svg");
      if (svg) {
        this._wireZoneDraw(pg, svg);
        this._setupZoomDraw(pg, svg);
      }
      pg.classList.toggle("zoning", !!this._zoneMode);
      pg.classList.toggle("zoomable", this._enabled("show_zoom"));
    });
    this._syncZoneBtn();
    this._syncZoomBtn();
    // a live-data rebuild replaces every .pg-map/svg node from scratch —
    // reapply whatever zoom/pan the user had set before the rebuild wiped it
    if (this._zoomState) this._zoomState.forEach((_, mi) => this._applyZoomToPageIndex(mi, false));
  }
  _setX(anim) {
    const track = this._root.querySelector(".track");
    if (!anim && track.classList.contains("anim")) this._settle();   // a resize interrupting a slide still settles it
    track.classList.toggle("anim", !!anim);
    if (anim) void track.offsetWidth;        // commit the class so the transition runs
    track.style.transform = `translateX(${-this._pos * this._w}px)`;
    clearTimeout(this._settleT);
    if (anim) this._settleT = setTimeout(() => { if (track.classList.contains("anim")) this._settle(); }, 500);
  }
  // Ends a slide: clears .anim, wraps clones to a real slot, updates _real and the dots.
  _settle() {
    clearTimeout(this._settleT);
    const track = this._root.querySelector(".track");
    const n = this._pages.length;
    if (this._pos <= 0) { track.classList.remove("anim"); this._pos = n; track.style.transform = `translateX(${-this._pos * this._w}px)`; }
    else if (this._pos >= n + 1) { track.classList.remove("anim"); this._pos = 1; track.style.transform = `translateX(${-this._pos * this._w}px)`; }
    else track.classList.remove("anim");
    this._real = ((this._pos - 1) % n + n) % n;
    this._sel.clear(); this._syncRooms(); this._renderDots();
    this._syncZoneBtn();
    this._syncZoomBtn();
    // a map refresh that arrived mid-gesture was deferred — apply it now
    if (this._pendingRebuild && !this._down) {
      this._pendingRebuild = false;
      setTimeout(() => this._buildPages(true), 0);
    }
  }
  _setupSwipe() {
    const vp = this._root.querySelector(".vp");
    const track = this._root.querySelector(".track");
    // Pointer Events (one stream for mouse + touch + pen) with pointer capture —
    // no global window listeners, and a drag can begin mid-animation.
    let down = false, sx = 0, sy = 0, base = 0, moved = false, vert = false, t0 = 0, pid = null;
    const TH = SWIPE_TH, COMMIT = SWIPE_COMMIT, VEL = SWIPE_VEL;
    const N = () => this._pages.length;
    const realPos = () => { const n = N(); return ((this._pos - 1) % n + n) % n + 1; };

    const onDown = (e) => {
      if (N() <= 1) return;
      if (e.pointerType === "mouse" && e.button !== 0) return;
      // Normally never reached for a zoomable map page — _setupZoomDraw
      // claims every pointer on it outright. Only relevant if show_zoom is
      // off (or state is stale from before it was turned off): don't let a
      // still-zoomed page swipe out from under the user.
      const zst = this._zoomState && this._zoomState.get(String(this._real));
      if (zst && zst.scale > 1.001) return;
      // Grabbing during the snap settles the in-flight swipe to a real slot first,
      // so we never start a drag from a clone (which would expose blank space).
      if (track.classList.contains("anim")) { track.classList.remove("anim"); this._pos = realPos(); }
      else if (this._pos === 0 || this._pos === N() + 1) this._pos = realPos();
      down = true; this._down = true; moved = false; vert = false; sx = e.clientX; sy = e.clientY; t0 = Date.now();
      base = -this._pos * this._w;
      track.style.transform = `translateX(${base}px)`;
      // Capture is DEFERRED until the gesture actually moves (see onMove). Capturing
      // on every press retargets the subsequent click to .vp, so a stationary tap
      // never reached the room path underneath and room selection silently failed.
      pid = e.pointerId;
    };
    const onMove = (e) => {
      if (!down) return;
      const dx = e.clientX - sx, dy = e.clientY - sy;
      if (!moved && !vert) {
        if (Math.abs(dy) > Math.abs(dx) && Math.abs(dy) > TH) { vert = true; down = false; this._down = false; return; }
        if (Math.abs(dx) > TH) { moved = true; try { vp.setPointerCapture(pid); } catch (_) {} }
      }
      if (moved) { if (e.cancelable) e.preventDefault(); track.style.transform = `translateX(${base + dx}px)`; }
    };
    const onUp = (e) => {
      if (!down) return; down = false; this._down = false;
      if (pid != null) { try { vp.releasePointerCapture(pid); } catch (_) {} pid = null; }
      if (!moved) return;
      const dx = e.clientX - sx, dt = Date.now() - t0, v = Math.abs(dx) / Math.max(dt, 1);
      this._blockClick = true; clearTimeout(this._bcT); this._bcT = setTimeout(() => (this._blockClick = false), 300);
      if (Math.abs(dx) > this._w * COMMIT || v > VEL) this._pos += dx < 0 ? 1 : -1;
      this._setX(true);
    };
    vp.addEventListener("pointerdown", onDown);
    vp.addEventListener("pointermove", onMove);
    vp.addEventListener("pointerup", onUp);
    vp.addEventListener("pointercancel", onUp);
    // Keyboard paging — only when the viewport itself holds focus, so arrowing
    // through a focused room polygon isn't hijacked.
    vp.addEventListener("keydown", (e) => {
      if (N() <= 1 || e.target !== vp) return;
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      const track = this._root.querySelector(".track");
      if (track.classList.contains("anim") || down) return;
      e.preventDefault();
      this._pos += e.key === "ArrowRight" ? 1 : -1;
      this._setX(true);
    });

    track.addEventListener("transitionend", (e) => {
      // 'transitionend' bubbles — a descendant's OWN transform transition
      // (e.g. the zoom layer's svg snapping back via .zoom-anim) must not be
      // mistaken for the carousel track settling.
      if (e.target !== track) return;
      if (e.propertyName && e.propertyName !== "transform") return;
      this._settle();
    });
    window.addEventListener("resize", () => { this._w = vp.clientWidth; if (!down) this._setX(false); });
    // window 'resize' misses layout changes that don't resize the window —
    // sections/masonry settling, sidebar toggle, the card's own width settling
    // after mount. Any of those leaves this._w stale, so the track under/over-
    // shifts and pages sit off-centre. Track the viewport's real width instead.
    if (this._ro) this._ro.disconnect();
    if ("ResizeObserver" in window) {
      this._ro = new ResizeObserver(() => {
        const w = vp.clientWidth;
        if (!w || w === this._w) return;     // ignore no-ops and hidden (0) states
        this._w = w;
        if (!down) this._setX(false);        // re-snap to the current page at the new width
      });
      this._ro.observe(vp);
    }
  }

  /* ---------------- room fill raster (the segment layer) ----------------
   * Rooms are painted as a pixel image from the labelled grid — exactly what
   * Valetudo does. One canvas pixel per grid cell, nearest-neighbour scaled, no
   * outline, no holes. A raster has no polygon, so it can't ever produce the
   * stray diagonal chords / pinch artefacts that vector tracing did. Selected
   * rooms paint in their saturated tint. Returns SVG <image> placement in metre
   * space, or null if the grid is unavailable (then _mapSVG falls back to vector
   * fills). */
  _roomRaster(m) {
    const g = m.grid_rle, sz = m.size, b = m.bounds, res = m.resolution || 0.05;
    if (!g || !sz || !b || typeof document === "undefined") return null;
    const W = sz.x, H = sz.y;
    if (!W || !H) return null;
    const grid = new Uint8Array(W * H);
    let pos = 0;
    for (let i = 0; i + 1 < g.length; i += 2) {
      const v = g[i], n = g[i + 1];
      grid.fill(v, pos, Math.min(pos + n, grid.length));
      pos += n;
    }
    const rooms = m.rooms || [];
    const idIndex = roomIndexById(rooms);
    const cv = document.createElement("canvas");
    cv.width = W; cv.height = H;
    const ctx = cv.getContext("2d");
    const img = ctx.createImageData(W, H), d = img.data;
    for (let row = 0; row < H; row++) {
      for (let col = 0; col < W; col++) {
        const v = grid[row * W + col];
        let lab = null;
        if (v >= 10 && v <= 59) lab = v;
        else if (v >= 60 && v <= 109) lab = v - 50;  // selected-room cell value
        if (lab == null) continue;
        const t = ROOM_TINTS[(idIndex[lab] ?? 0) % ROOM_TINTS.length];
        const [r, gg, bb, a] = parseRGBA(this._sel.has(lab) ? t[1] : t[0]);
        // grid row increases north (up); image row 0 is the top, so flip
        const o = ((H - 1 - row) * W + col) * 4;
        d[o] = r; d[o + 1] = gg; d[o + 2] = bb; d[o + 3] = Math.round(a * 255);
      }
    }
    ctx.putImageData(img, 0, 0);
    const Wm = W * res, Hm = H * res;
    return { href: cv.toDataURL(), x: b.minX, y: -(b.minY + Hm), w: Wm, h: Hm };
  }
  // Re-paint the active map's fill raster after a selection change (cheap; only
  // the visible page's <image> href is swapped).
  _refreshFill() {
    const m = this._maps()[this._real - this._mapOffset()];
    if (!m) return;
    const r = this._roomRaster(m);
    if (!r) return;
    this._root.querySelectorAll(`.pg-map[data-mi="${this._real}"] image.rmfill`)
      .forEach((im) => im.setAttribute("href", r.href));
  }

  /* ---------------- map svg (metre space, north up) ---------------- */
  _mapSVG(m) {
    const res = m.resolution || 0.05, b = m.bounds || { minX: 0, minY: 0 };
    const cell = (c) => [b.minX + c[0] * res, b.minY + c[1] * res]; // grid cell -> metre
    const chains = m.room_chains || [];
    const rooms = m.rooms || [];
    const idIndex = roomIndexById(rooms);
    // collect extents. Each room is one or more rings (exact grid-cell outlines,
    // in grid coords); a bbox rectangle is the fallback when there are no chains.
    let xs = [], ys = [];
    const polys = chains.length
      ? chains.map((ch) => ({ id: ch.id, rings: ch.rings.map((r) => r.map(cell)) }))
      : rooms.map((r) => ({ id: r.id, rings: [[[r.bbox[0], r.bbox[1]], [r.bbox[2], r.bbox[1]], [r.bbox[2], r.bbox[3]], [r.bbox[0], r.bbox[3]]]] }));
    polys.forEach((p) => p.rings.forEach((ring) => ring.forEach(([x, y]) => { xs.push(x); ys.push(y); })));
    if (m.charger) { xs.push(m.charger.x); ys.push(m.charger.y); }
    if (!xs.length) return "";
    const minx = Math.min(...xs), maxx = Math.max(...xs), miny = Math.min(...ys), maxy = Math.max(...ys);
    const PAD = 0.7;
    const vbx = minx - PAD, vby = -(maxy + PAD), vw = (maxx - minx) + 2 * PAD, vh = (maxy - miny) + 2 * PAD;
    const tx = (x) => x.toFixed(3), ty = (y) => (-y).toFixed(3);
    const ring = (pts) => "M" + pts.map(([x, y]) => `${tx(x)},${ty(y)}`).join("L") + "Z";
    const dpath = (rings) => rings.map(ring).join("");  // multi-ring → even-odd fill

    let s = `<svg viewBox="${vbx} ${vby} ${vw} ${vh}" preserveAspectRatio="xMidYMid meet">`;
    // Room fills: prefer the pixel raster (the segment layer). The traced paths
    // then carry no visible paint — they're just transparent tap/focus targets,
    // so any imperfect ring geometry never shows.
    const raster = this._roomRaster(m);
    if (raster) {
      s += `<image class="rmfill" href="${raster.href}" x="${raster.x}" y="${raster.y}" width="${raster.w}" height="${raster.h}" preserveAspectRatio="none" style="image-rendering:crisp-edges;image-rendering:pixelated"/>`;
    }
    polys.forEach((p) => {
      const t = ROOM_TINTS[(idIndex[p.id] ?? 0) % ROOM_TINTS.length];
      const nm = (rooms[idIndex[p.id]] && rooms[idIndex[p.id]].name) || `Room ${p.id}`;
      // raster present → transparent hit target; no raster → solid vector fill
      const fill = raster ? "transparent" : t[0];
      s += `<path class="rm" data-id="${p.id}" role="button" tabindex="0" aria-pressed="false" aria-label="Clean ${esc(nm)}" d="${dpath(p.rings)}" fill="${fill}" stroke="none"/>`;
    });
    // virtual walls — a user-drawn no-cross line, not real geometry, so render it
    // as a faint dashed hint rather than a solid bar that fights the rooms.
    // pointer-events:none throughout below: these are annotations drawn OVER
    // the room polygons, never meant to be individually tappable — without
    // it, a dense enough overlay (e.g. many overlapping travelled-path
    // segments in a small, thoroughly-cleaned room) visually AND hit-test
    // covers the room underneath, so taps there silently stop selecting it.
    (m.walls || []).forEach((w) => {
      s += `<line x1="${tx(w[0])}" y1="${ty(w[1])}" x2="${tx(w[2])}" y2="${ty(w[3])}" stroke="var(--xv-muted)" stroke-width="0.05" stroke-linecap="round" stroke-dasharray="0.16 0.13" opacity=".35" pointer-events="none"/>`;
    });
    if (Array.isArray(m.path_segments)) {
      m.path_segments.forEach((segment) => {
        if (Array.isArray(segment) && segment.length > 1) {
          s += `<polyline points="${segment.map(([x, y]) => `${tx(x)},${ty(y)}`).join(" ")}" fill="none" stroke="var(--xv-accent)" stroke-width="0.07" stroke-linecap="round" stroke-linejoin="round" opacity=".9" pointer-events="none"/>`;
        }
      });
    } else if (Array.isArray(m.path) && m.path.length > 1) {
      s += `<polyline points="${m.path.map(([x, y]) => `${tx(x)},${ty(y)}`).join(" ")}" fill="none" stroke="var(--xv-accent)" stroke-width="0.07" stroke-linecap="round" stroke-linejoin="round" opacity=".9" pointer-events="none"/>`;
    }
    (m.carpets || []).forEach((carpet) => {
      if (!Array.isArray(carpet) || carpet.length !== 8) return;
      const points = [[carpet[0], carpet[1]], [carpet[2], carpet[3]],
        [carpet[4], carpet[5]], [carpet[6], carpet[7]]];
      s += `<path d="${ring(points)}" fill="#d2aa5a" fill-opacity="0.28" stroke="#d2aa5a" stroke-opacity="0.55" stroke-width="0.03" pointer-events="none"/>`;
    });
    // no-go / no-mop zones — same quadrilateral shape as carpets, styled as a
    // hazard area (red hatch-ish fill + dashed border) so it reads distinctly
    // from both carpets (tan, solid border) and virtual walls (a plain line).
    // pointer-events:none: this is an annotation drawn over room polygons,
    // never meant to be individually tappable — otherwise a zone covering
    // most of a room would intercept taps meant to select that room.
    (m.no_go || []).forEach((zone) => {
      if (!Array.isArray(zone) || zone.length !== 8) return;
      const points = [[zone[0], zone[1]], [zone[2], zone[3]],
        [zone[4], zone[5]], [zone[6], zone[7]]];
      s += `<path d="${ring(points)}" fill="#e2483d" fill-opacity="0.18" stroke="#e2483d" stroke-opacity="0.75" stroke-width="0.04" stroke-dasharray="0.12 0.1" pointer-events="none"/>`;
    });
    (m.no_mop || []).forEach((zone) => {
      if (!Array.isArray(zone) || zone.length !== 8) return;
      const points = [[zone[0], zone[1]], [zone[2], zone[3]],
        [zone[4], zone[5]], [zone[6], zone[7]]];
      s += `<path d="${ring(points)}" fill="#4696e8" fill-opacity="0.16" stroke="#4696e8" stroke-opacity="0.65" stroke-width="0.04" stroke-dasharray="0.1 0.08" pointer-events="none"/>`;
    });
    if (this._enabled("show_room_labels")) rooms.forEach((r) => {
      if (r.cx == null || !r.name) return;
      // Full name, uppercased. Let it overflow the room rather than truncate —
      // text-anchor=middle keeps it centred so it spills evenly past the walls.
      const label = r.name.toUpperCase();
      s += `<text x="${tx(r.cx)}" y="${ty(r.cy)}" font-size="0.42" fill="var(--xv-ink)" font-weight="600" text-anchor="middle" dominant-baseline="middle" style="pointer-events:none">${esc(label)}</text>`;
    });
    if (m.charger) {
      s += `<g transform="translate(${tx(m.charger.x)},${ty(m.charger.y)})"><circle r="0.32" fill="var(--xv-card)" stroke="#30b65a" stroke-width="0.07"/><path d="M-0.15,0.04 L0,-0.13 L0.15,0.04 M-0.09,0.02 L-0.09,0.15 L0.09,0.15 L0.09,0.02" fill="none" stroke="#30b65a" stroke-width="0.05" stroke-linejoin="round"/></g>`;
    }
    if (m.vacuum) {
      // Heading tick: `a` is CCW-from-east in the vacuum's y-up frame; the SVG
      // space mirrors y, so the tick rotates by -a. Omitted when the frame
      // carries no angle.
      const rot = Number.isFinite(m.vacuum.a) ? ` rotate(${(-m.vacuum.a).toFixed(1)})` : "";
      s += `<g transform="translate(${tx(m.vacuum.x)},${ty(m.vacuum.y)})${rot}"><circle r="0.44" fill="var(--xv-accent)" opacity=".16"/><circle r="0.25" fill="var(--xv-accent)" stroke="var(--xv-card)" stroke-width="0.06"/><path d="M0.25,0 L0.46,0" stroke="var(--xv-card)" stroke-width="0.08" stroke-linecap="round"/></g>`;
    }
    return s + "</svg>";
  }

  /* ---------------- controls ---------------- */
  _cycleFan() { this._cycleSelect(this._fanEid()); }
  _cycleSelect(eid) {
    const e = this._st(eid); if (!e) return;
    const opts = e.attributes.options || []; if (!opts.length) return;
    const cur = this._pendSel[eid] != null ? this._pendSel[eid] : e.state;
    const next = opts[(opts.indexOf(cur) + 1) % opts.length];
    this._pendSel[eid] = next;
    clearTimeout(this._pendSelT[eid]);
    this._pendSelT[eid] = setTimeout(() => { delete this._pendSel[eid]; }, 6000);
    this._toast(cap(next));
    this._svc("select", "select_option", { entity_id: eid, option: next });
  }
  // brief pill of feedback for the icon-only cyclers (fan / water level)
  _toast(text) {
    const t = this._root && this._root.querySelector(".toast"); if (!t) return;
    t.textContent = text; t.classList.add("show");
    clearTimeout(this._toastT);
    this._toastT = setTimeout(() => t.classList.remove("show"), 1300);
  }
  _cleanSelected() {
    if (!this._sel.size || !this._enabled("allow_room_cleaning")) return;
    // `_sel` holds display/card ids (what the pixel grid and room colouring
    // use) — the device's own room-clean action wants its OWN id for that
    // room, which for viomi can differ from the display id (see map.py's
    // native_id). Translate at the boundary, right before the service call,
    // so selection/highlighting code elsewhere never has to care.
    const m = this._maps()[this._real - this._mapOffset()];
    const idIndex = roomIndexById((m && m.rooms) || []);
    const segments = [...this._sel].map((id) => {
      const r = (m && m.rooms || [])[idIndex[id]];
      return r && r.native_id != null ? r.native_id : id;
    });
    this._svc("xiaomi_vac", "clean_segment", { entity_id: this._config.vacuum, segments });
    this._sel.clear(); this._syncRooms();
  }

  _syncZoneBtn() {
    const btn = this._root && this._root.querySelector(".zone-btn");
    if (!btn) return;
    const onMap = this._real >= this._mapOffset() && this._real < this._pages.length;
    const vacuum = this._st(this._config.vacuum);
    const supported = ZONE_CLEAN_MODELS.has(vacuum && vacuum.attributes.model);
    const show = supported && this._enabled("allow_zone_cleaning") &&
      this._enabled("show_map") && this._maps().length > 0 && onMap;
    btn.style.display = show ? "" : "none";
    if (!show && this._zoneMode) this._toggleZone();
  }
  _toggleZone() {
    this._zoneMode = !this._zoneMode;
    const btn = this._root.querySelector(".zone-btn");
    if (btn) {
      btn.classList.toggle("on", this._zoneMode);
      btn.setAttribute("aria-pressed", this._zoneMode ? "true" : "false");
    }
    if (!this._zoneMode) { this._zoneRect = null; this._clearZoneRects(); }
    this._root.querySelectorAll(".pg-map").forEach((pg) => pg.classList.toggle("zoning", this._zoneMode));
    this._updateZoneTag();
  }
  _clearZoneRects() {
    this._root.querySelectorAll(".zone-rect").forEach((el) => el.remove());
  }
  _svgToMetres(svg, e) {
    if (!svg.getScreenCTM) return null;
    const m = svg.getScreenCTM();
    if (!m) return null;
    const pt = svg.createSVGPoint();
    pt.x = e.clientX; pt.y = e.clientY;
    const p = pt.matrixTransform(m.inverse());
    return { x: p.x, y: -p.y };
  }
  _rectFrom(a, b) {
    return {
      x0: Math.min(a.x, b.x), y0: Math.min(a.y, b.y),
      x1: Math.max(a.x, b.x), y1: Math.max(a.y, b.y),
    };
  }
  _paintZoneRect(svg, r) {
    let el = svg.querySelector(".zone-rect");
    if (!el) {
      el = document.createElementNS("http://www.w3.org/2000/svg", "rect");
      el.setAttribute("class", "zone-rect");
      svg.appendChild(el);
    }
    el.setAttribute("x", r.x0.toFixed(3));
    el.setAttribute("y", (-r.y1).toFixed(3));
    el.setAttribute("width", (r.x1 - r.x0).toFixed(3));
    el.setAttribute("height", (r.y1 - r.y0).toFixed(3));
  }
  _wireZoneDraw(pg, svg) {
    let drawing = false, start = null;
    const onDown = (e) => {
      if (!this._zoneMode || !this._enabled("allow_zone_cleaning")) return;
      if (e.pointerType === "mouse" && e.button !== 0) return;
      e.stopPropagation();
      start = this._svgToMetres(svg, e);
      if (!start) return;
      drawing = true;
      this._zoneRect = null;
      this._clearZoneRects();
      this._updateZoneTag();
      try { svg.setPointerCapture(e.pointerId); } catch (_) {}
    };
    const onMove = (e) => {
      if (!drawing || !start) return;
      e.stopPropagation();
      if (e.cancelable) e.preventDefault();
      const cur = this._svgToMetres(svg, e);
      if (cur) this._paintZoneRect(svg, this._rectFrom(start, cur));
    };
    const onUp = (e) => {
      if (!drawing) return;
      drawing = false;
      e.stopPropagation();
      const cur = this._svgToMetres(svg, e);
      const r = cur && start ? this._rectFrom(start, cur) : null;
      start = null;
      if (r && r.x1 > r.x0 && r.y1 > r.y0) {
        this._zoneRect = r;
        this._paintZoneRect(svg, r);
      } else {
        this._clearZoneRects();
      }
      this._updateZoneTag();
    };
    svg.addEventListener("pointerdown", onDown);
    svg.addEventListener("pointermove", onMove);
    svg.addEventListener("pointerup", onUp);
    svg.addEventListener("pointercancel", onUp);
  }

  /* ---------------- map zoom/pan ----------------
   * Scale/pan live as a plain CSS transform on the page's own <svg> — the
   * SVG's viewBox (computed in _mapSVG, auto-fit to content) stays untouched
   * and IS "100%"/reset. State is kept per page (keyed by the same data-mi
   * every .pg-map instance — including its carousel clone — already carries)
   * in `this._zoomState`, a Map that survives `_buildPages()` rebuilds (which
   * replace every .pg-map/svg node wholesale on each live poll) so a user's
   * zoom/pan isn't wiped out from under them by the next map refresh.
   */
  _maxZoom() {
    const v = Number(this._config.max_zoom);
    return v > 1 ? v : 6;
  }
  _zoomStateFor(mi) {
    if (!this._zoomState) this._zoomState = new Map();
    let st = this._zoomState.get(mi);
    if (!st) { st = { scale: 1, panX: 0, panY: 0 }; this._zoomState.set(mi, st); }
    return st;
  }
  // Clamp pan so the scaled content always still covers the viewport — svg's
  // own clientWidth/height is its LAYOUT size, unaffected by the transform
  // applied to it, i.e. exactly the "w/h at scale 1" this math wants.
  _clampPan(st, svg) {
    const w = svg.clientWidth, h = svg.clientHeight;
    if (!w || !h) return;
    const minX = Math.min(0, w - w * st.scale), minY = Math.min(0, h - h * st.scale);
    st.panX = Math.max(minX, Math.min(0, st.panX));
    st.panY = Math.max(minY, Math.min(0, st.panY));
  }
  // `data-mi` is shared by a page and its carousel loop-clone (both need the
  // same transform so the illusion holds up mid-swipe) — update every match.
  _applyZoomToPageIndex(mi, animate) {
    const st = this._zoomStateFor(mi);
    this._root.querySelectorAll(`.pg-map[data-mi="${mi}"]`).forEach((pg) => {
      pg.classList.toggle("zoomed", st.scale > 1);
      const svg = pg.querySelector("svg");
      if (!svg) return;
      svg.classList.toggle("zoom-anim", !!animate);
      svg.style.transform = `translate(${st.panX}px,${st.panY}px) scale(${st.scale})`;
    });
    this._syncZoomBtn();
  }
  _syncZoomBtn() {
    const btn = this._root && this._root.querySelector(".zoom-reset");
    if (!btn) return;
    const onMap = this._real >= this._mapOffset() && this._real < this._pages.length;
    const st = onMap && this._zoomState && this._zoomState.get(String(this._real));
    const show = this._enabled("show_zoom") && onMap && st && st.scale > 1.02;
    btn.style.display = show ? "" : "none";
  }
  _resetZoom() {
    const mi = String(this._real);
    const st = this._zoomStateFor(mi);
    st.scale = 1; st.panX = 0; st.panY = 0;
    this._applyZoomToPageIndex(mi, true);
  }
  // Owns EVERY pointer gesture on a zoomable map page outright, from the very
  // first finger — pinch zoom, pan-once-zoomed, AND (replicated here rather
  // than handed off to _setupSwipe's separate .vp listener) the single-
  // finger swipe-to-next-page at 100% zoom. A page and _setupSwipe's own
  // listener both reacting to the SAME first finger (one deciding "maybe a
  // swipe", the other "maybe a pinch") is exactly the kind of two-listener
  // race that was intermittently eating pinches before this was unified.
  _setupZoomDraw(pg, svg) {
    const mi = pg.dataset.mi;
    const pts = new Map(); // pointerId -> last {x,y}
    let pinchDist = 0, pinchScale0 = 1;
    let panStart = null; // {x,y,panX0,panY0} — panning once already zoomed in
    let drag = null;     // {x,y,t0,base,moved,vert} — swipe-to-page replica

    const dist = () => {
      const [a, b] = [...pts.values()];
      return Math.hypot(a.x - b.x, a.y - b.y);
    };
    const mid = () => {
      const [a, b] = [...pts.values()];
      return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
    };

    const onDown = (e) => {
      if (!this._enabled("show_zoom") || this._zoneMode) return;
      if (e.pointerType === "mouse" && e.button !== 0) return;
      const st = this._zoomStateFor(mi);
      pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
      e.stopPropagation();
      this._zoomDown = true;
      // Capture is DEFERRED until the gesture actually moves (see onMove) —
      // capturing on every press retargets the subsequent click to svg, so a
      // stationary tap never reaches the room path underneath and room
      // selection silently fails (same fix as _setupSwipe's own onDown).
      if (pts.size === 2) {
        // two fingers down is unambiguously a pinch, not a tap — capture both
        pts.forEach((_, id) => { try { svg.setPointerCapture(id); } catch (_) {} });
        pinchDist = dist();
        pinchScale0 = st.scale;
        panStart = null; drag = null;
      } else if (pts.size === 1) {
        if (st.scale > 1.001) {
          panStart = { x: e.clientX, y: e.clientY, panX0: st.panX, panY0: st.panY, moved: false, pid: e.pointerId };
        } else {
          const track = this._root.querySelector(".track");
          // Grabbing during the snap settles to a real slot first, same as
          // _setupSwipe's own onDown — never start a drag from a clone.
          if (track.classList.contains("anim")) { track.classList.remove("anim"); this._pos = this._realPos(); }
          drag = { x: e.clientX, y: e.clientY, t0: Date.now(), base: -this._pos * this._w, moved: false, vert: false, pid: e.pointerId };
        }
      }
    };
    const onMove = (e) => {
      if (!pts.has(e.pointerId)) return;
      pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
      const st = this._zoomStateFor(mi);
      if (pts.size === 2) {
        if (e.cancelable) e.preventDefault();
        const prect = pg.getBoundingClientRect();
        const m = mid();
        const mx = m.x - prect.left, my = m.y - prect.top;
        const s0 = st.scale;
        const s1 = pinchDist > 0
          ? Math.min(this._maxZoom(), Math.max(1, pinchScale0 * (dist() / pinchDist)))
          : s0;
        // keep the midpoint under the fingers fixed as scale steps s0 -> s1
        st.panX = mx + (s1 / s0) * (st.panX - mx);
        st.panY = my + (s1 / s0) * (st.panY - my);
        st.scale = s1;
        this._clampPan(st, svg);
        this._applyZoomToPageIndex(mi, false);
      } else if (panStart) {
        const dx = e.clientX - panStart.x, dy = e.clientY - panStart.y;
        if (!panStart.moved) {
          if (Math.hypot(dx, dy) < SWIPE_TH) return;
          panStart.moved = true;
          try { svg.setPointerCapture(panStart.pid); } catch (_) {}
        }
        if (e.cancelable) e.preventDefault();
        st.panX = panStart.panX0 + dx;
        st.panY = panStart.panY0 + dy;
        this._clampPan(st, svg);
        this._applyZoomToPageIndex(mi, false);
      } else if (drag) {
        const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
        if (!drag.moved && !drag.vert) {
          if (Math.abs(dy) > Math.abs(dx) && Math.abs(dy) > SWIPE_TH) { drag.vert = true; return; }
          if (Math.abs(dx) > SWIPE_TH) { drag.moved = true; try { svg.setPointerCapture(drag.pid); } catch (_) {} }
        }
        if (drag.moved) {
          if (e.cancelable) e.preventDefault();
          this._root.querySelector(".track").style.transform = `translateX(${drag.base + dx}px)`;
        }
      }
    };
    const onUp = (e) => {
      pts.delete(e.pointerId);
      try { svg.releasePointerCapture(e.pointerId); } catch (_) {}
      const st = this._zoomStateFor(mi);
      if (pts.size < 2) pinchDist = 0;
      if (pts.size === 1) {
        // one finger lifted mid-pinch — let the remaining finger keep
        // panning instead of going dead until it lifts too; already mid-
        // gesture, so (unlike a fresh onDown) capture it immediately
        const [[pid, p]] = pts;
        try { svg.setPointerCapture(pid); } catch (_) {}
        panStart = { x: p.x, y: p.y, panX0: st.panX, panY0: st.panY, moved: true, pid };
        drag = null;
      } else if (pts.size === 0) {
        if (drag && drag.moved) {
          const dx = e.clientX - drag.x, dt = Date.now() - drag.t0, v = Math.abs(dx) / Math.max(dt, 1);
          this._blockClick = true; clearTimeout(this._bcT); this._bcT = setTimeout(() => (this._blockClick = false), 300);
          if (Math.abs(dx) > this._w * SWIPE_COMMIT || v > SWIPE_VEL) this._pos += dx < 0 ? 1 : -1;
          this._setX(true);
        }
        panStart = null; drag = null;
        this._zoomDown = false;
        // Only snap-reset (and thus touch the svg's transform/transition) when
        // this gesture actually left scale/pan off their rest values — a plain
        // click never touched them, so re-applying "scale(1) translate(0,0)"
        // here was a no-op VALUE-wise most of the time, but the very first
        // time it ran (transform going from unset to an explicit value) it
        // was a real change, starting a transition whose transitionend then
        // bubbled up into the carousel's own track handler and wrongly wiped
        // room selection (see the track's transitionend listener).
        if (st.scale <= 1.001 && (st.scale !== 1 || st.panX !== 0 || st.panY !== 0)) {
          st.scale = 1; st.panX = 0; st.panY = 0; this._applyZoomToPageIndex(mi, true);
        }
        this._syncZoomBtn();
        // a map refresh that arrived mid-gesture was deferred (see _rebuild) —
        // apply it now that the fingers are up, same as _setupSwipe's own
        // transitionend flush. Deferred one more tick, past the native
        // 'click' this same pointerup is about to synthesize — rebuilding
        // synchronously here would yank the just-tapped .rm out from under
        // that click (room selection would silently double-toggle: the
        // stale node's click still fires, then whatever's newly in its place
        // if the browser re-targets to the live DOM).
        if (this._pendingRebuild && !this._down) {
          this._pendingRebuild = false;
          setTimeout(() => this._buildPages(true), 0);
        }
      }
    };

    svg.addEventListener("pointerdown", onDown);
    svg.addEventListener("pointermove", onMove);
    svg.addEventListener("pointerup", onUp);
    svg.addEventListener("pointercancel", onUp);

    svg.addEventListener("wheel", (e) => {
      if (!this._enabled("show_zoom") || this._zoneMode) return;
      const st = this._zoomStateFor(mi);
      const s0 = st.scale;
      const s1 = Math.min(this._maxZoom(), Math.max(1, s0 * Math.exp(-e.deltaY * 0.0018)));
      // Only swallow the wheel when it actually changes the zoom. At scale 1
      // scrolling down (or at max zoom scrolling up) the page keeps scrolling.
      if (s1 === s0) return;
      e.preventDefault();
      const prect = pg.getBoundingClientRect();
      const cx = e.clientX - prect.left, cy = e.clientY - prect.top;
      st.panX = cx + (s1 / s0) * (st.panX - cx);
      st.panY = cy + (s1 / s0) * (st.panY - cy);
      st.scale = s1;
      this._clampPan(st, svg);
      this._applyZoomToPageIndex(mi, false);
    }, { passive: false });
  }
  _updateZoneTag() {
    const tag = this._root && this._root.querySelector(".zonetag");
    if (!tag) return;
    if (this._zoneRect) {
      tag.textContent = "Clean this area";
      tag.classList.add("show", "ready");
    } else if (this._zoneMode) {
      tag.textContent = "Drag on the map to draw a zone";
      tag.classList.add("show");
      tag.classList.remove("ready");
    } else {
      tag.classList.remove("show", "ready");
    }
  }
  _confirmZone() {
    const r = this._zoneRect;
    if (!r || !this._enabled("allow_zone_cleaning")) return;
    this._svc("xiaomi_vac", "clean_zone", {
      entity_id: this._config.vacuum,
      zone: [r.x0, r.y0, r.x1, r.y1],
    });
    this._toast("Cleaning the selected area");
    this._zoneRect = null;
    if (this._zoneMode) this._toggleZone();
  }

  /* ---------------- live update ---------------- */
  async _updateAnim(state, model) {
    const wrap = this._root && this._root.querySelector(".lottie-wrap");
    if (!wrap) return;
    const src = lottieSrc(model, state);
    if (this._animWrap === wrap && this._animSrc === src) return;
    if (this._anim) { this._anim.destroy(); this._anim = null; }
    this._animWrap = wrap;
    this._animSrc = src;
    wrap.innerHTML = vacuumFallbackSvg();
    const [L, data] = await Promise.all([loadLottie(), fetchLottie(src)]);
    if (!L || !data) return;
    if (!this._root || this._root.querySelector(".lottie-wrap") !== wrap) return;
    wrap.innerHTML = "";
    this._anim = L.loadAnimation({ container: wrap, renderer: "svg", loop: true, autoplay: true, animationData: data });
  }
  _syncRooms() {
    // Selection is shown by repainting the fill raster (selected rooms in their
    // saturated tint); the .rm paths stay transparent hit targets.
    this._root.querySelectorAll(".rm").forEach((r) => {
      r.setAttribute("aria-pressed", this._sel.has(Number(r.dataset.id)) ? "true" : "false");
    });
    this._refreshFill();
    const tag = this._root.querySelector(".roomtag");
    const n = this._sel.size;
    if (n) { tag.textContent = `Clean ${n} room${n > 1 ? "s" : ""}`; tag.classList.add("show"); }
    else tag.classList.remove("show");
  }
  // Optimistic feedback: a tap shows the intended state immediately, then the
  // real device state (after the MIoT round-trip + refresh) takes back over.
  _setPending(state) {
    this._pend = { state, expire: Date.now() + 5000 };
    clearTimeout(this._pendT);
    this._pendT = setTimeout(() => { try { this._update(); } catch (e) {} }, 5050);
    this._update();
  }
  _effState(vac) {
    const real = (vac && vac.state) || "unknown";
    if (this._pend) {
      if (real === this._pend.state || Date.now() > this._pend.expire) this._pend = null;
      else return this._pend.state;
    }
    return real;
  }
  _update() {
    const q = (s) => this._root.querySelector(s);
    const vac = this._st(this._config.vacuum);
    const state = this._effState(vac);
    this._root.style.setProperty("--xv-accent", ACCENT[state] || ACCENT.unknown);

    const battEnt = this._st(this._batteryEid());
    const batt = battEnt ? Number(battEnt.state) : (vac && vac.attributes.battery_level);
    const hasBatt = batt != null && !Number.isNaN(batt);
    // No charging flag from the device — docked-and-not-full is the charging tell.
    const charging = state === "docked" && hasBatt && batt < 100;
    q(".btxt").textContent = hasBatt ? `${batt}%` : "—";
    q(".bicon").innerHTML = batteryIcon(hasBatt ? batt : 0, charging);

    // On error, surface the fault code the device reported (0/none = no detail).
    const fault = vac && vac.attributes && vac.attributes.fault;
    q(".stxt").textContent =
      state === "error" && fault ? `Error · fault ${fault}` : cap(state);

    const cleaning = state === "cleaning";
    const startBtn = q(".act-start");
    startBtn.querySelector("ha-icon").setAttribute("icon", cleaning ? MDI.pause : MDI.play);
    startBtn.classList.toggle("on", cleaning);   // accent-fill the active action (cf. AC card)
    q(".tray").style.display = this._enabled("show_controls") ? "" : "none";
    q(".cyc-fan").style.display = this._enabled("show_fan") ? "" : "none";
    q(".cyc-water").style.display = this._enabled("show_water") ? "" : "none";
    q(".cyc-map").style.display =
      this._enabled("show_active_map") && this._st(this._activeMapEid()) ? "" : "none";
    // keep image-page name fresh if it was a placeholder
    const nm = q(".pg-img .nm");
    if (nm && vac) nm.textContent = vac.attributes.friendly_name || "Vacuum";

    const rows = this._enabled("show_consumables") ? this._consumableRows() : [];
    q(".act-consumables").style.display = rows.length ? "" : "none";
    if (rows.length) {
      q(".consum-panel").innerHTML = rows.map(({ icon, label, pct }) => {
        const color = pct == null ? "var(--xv-muted)" : pct < 20 ? "#e05252" : pct < 50 ? "#e0a952" : "#4caf7d";
        return `<div class="consum-row"><ha-icon icon="${icon}"></ha-icon><span class="cn">${esc(label)}</span>` +
          `<span class="cbar"><i style="width:${pct ?? 0}%;background:${color}"></i></span>` +
          `<span class="cpct" style="color:${pct == null ? "" : color}">${pct == null ? "—" : pct + "%"}</span></div>`;
      }).join("");
    } else {
      q(".consum-panel").classList.remove("show");
      q(".act-consumables").classList.remove("on");
    }

    this._syncZoneBtn();
    this._updateAnim(state, vac && vac.attributes.model);
  }
}
if (!customElements.get("xiaomi-vac-card"))
  customElements.define("xiaomi-vac-card", XiaomiVacCard);

class XiaomiVacCardEditor extends HTMLElement {
  setConfig(config) { this._config = config; this._render(); }
  set hass(hass) { this._hass = hass; this._render(); }
  _render() {
    if (!this._hass || !this._config) return;
    if (!this._form) {
      this._form = document.createElement("ha-form");
      this._form.computeLabel = (s) =>
        ({
          vacuum: "Vacuum",
          map: "Map camera",
          battery: "Battery sensor entity",
          fan: "Fan speed select entity",
          water: "Water level select entity",
          activeMap: "Active map select entity",
          show_vacuum_page: "Show vacuum page",
          show_map: "Show map",
          show_controls: "Show controls",
          show_fan: "Show suction control",
          show_water: "Show water control",
          show_active_map: "Show active map control",
          show_room_labels: "Show room labels",
          allow_room_cleaning: "Allow room cleaning",
          allow_zone_cleaning: "Allow zone (area) cleaning",
          show_consumables: "Show consumable status button",
          show_zoom: "Allow pinch/wheel zoom on the map",
          max_zoom: "Maximum zoom level",
        }[s.name] || s.name);
      this._form.addEventListener("value-changed", (e) =>
        this.dispatchEvent(new CustomEvent("config-changed", { detail: { config: e.detail.value }, bubbles: true, composed: true })));
      this.appendChild(this._form);
    }
    this._form.hass = this._hass;
    this._form.data = { ...TOGGLE_DEFAULTS, ...this._config };
    this._form.schema = [
      { name: "vacuum", required: true, selector: { entity: { domain: "vacuum" } } },
      { name: "map", selector: { entity: { domain: "camera" } } },
      { name: "battery", selector: { entity: { domain: "sensor" } } },
      { name: "fan", selector: { entity: { domain: "select" } } },
      { name: "water", selector: { entity: { domain: "select" } } },
      { name: "activeMap", selector: { entity: { domain: "select" } } },
      { name: "show_vacuum_page", selector: { boolean: {} } },
      { name: "show_map", selector: { boolean: {} } },
      { name: "show_controls", selector: { boolean: {} } },
      { name: "show_fan", selector: { boolean: {} } },
      { name: "show_water", selector: { boolean: {} } },
      { name: "show_active_map", selector: { boolean: {} } },
      { name: "show_room_labels", selector: { boolean: {} } },
      { name: "allow_room_cleaning", selector: { boolean: {} } },
      { name: "allow_zone_cleaning", selector: { boolean: {} } },
      { name: "show_consumables", selector: { boolean: {} } },
      { name: "show_zoom", selector: { boolean: {} } },
      { name: "max_zoom", selector: { number: { mode: "box", min: 1.5, max: 20, step: 0.5 } } },
    ];
  }
}
if (!customElements.get("xiaomi-vac-card-editor"))
  customElements.define("xiaomi-vac-card-editor", XiaomiVacCardEditor);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "xiaomi-vac-card",
  name: "Xiaomi Vac Card",
  description: "Rich map based vacuum card - swipe between vacuum and map, tap-to-clean rooms.",
  preview: true,
});
