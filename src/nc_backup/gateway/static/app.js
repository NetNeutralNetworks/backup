/* nc-backup web UI prototype — vanilla JS SPA, hash-routed.
 * Talks to the backup API through the local proxy (server.py), which holds
 * the mTLS client certificates and the auth session. The proxy fronts several
 * backup servers; the SPA carries the selected server id and routes every
 * data call through `/s/{server}/...`. */

"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const main = $("#main");

/* The backend the UI is currently pointed at, and the servers available to the
 * signed-in user. `currentServer` is threaded into every per-server data URL.
 * `scope` is the view scope: "__all__" (cross-server, served from the gateway
 * fleet cache) or a specific server id. In all-scope, `currentServer` still
 * holds the active real server for per-server views, streams and permissions. */
const ALL = "__all__";
let currentServer = localStorage.getItem("nc-server") || null;
let scope = localStorage.getItem("nc-scope") || null;
let clusterView = localStorage.getItem("nc-cluster-view") || "simple";  // simple | advanced
let vmView = localStorage.getItem("nc-vm-view") || "simple";  // simple | advanced
let availableServers = [];
let authMode = "none";
let authRole = null;  // the gateway session's role (gates the Sign-in audit tab)

/* Data-plane origin for the selected server (api() paths are relative to this). */
function serverBase() {
  return `/s/${encodeURIComponent(currentServer)}`;
}

/* The {id, label, url} of the currently selected backup server. */
function currentServerInfo() {
  return availableServers.find((s) => s.id === currentServer) || null;
}

/* Cross-server ("all servers") view scope. */
function isAllScope() {
  return scope === ALL;
}

function serverLabel(id) {
  return availableServers.find((s) => s.id === id)?.label || id;
}

/* Compact relative-age text for freshness badges (e.g. "12s", "4m", "2h"). */
function agoText(iso) {
  if (!iso) return "never";
  const secs = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (secs < 60) return `${Math.round(secs)}s ago`;
  if (secs < 3600) return `${Math.round(secs / 60)}m ago`;
  if (secs < 86400) return `${Math.round(secs / 3600)}h ago`;
  return `${Math.round(secs / 86400)}d ago`;
}

/* A small connected/cached server chip (dot + label). */
function srvChip(id) {
  return `<span class="srv-chip"><span class="dot dot-ok"></span>${esc(serverLabel(id))}</span>`;
}

/* The per-page scope/freshness line. In all-scope it reports the aggregation
 * cache freshness (from a payload's `as_of` map); otherwise the active server. */
function scopeContextHtml(asOf) {
  if (isAllScope()) {
    const times = Object.values(asOf || {}).filter(Boolean).sort();
    const freshest = times.length ? times[times.length - 1] : null;
    const badge = freshest
      ? `<span class="cache-badge" title="Cross-server views are served from the UI gateway's local cache, reconciled from each server and topped up by live event-stream deltas.">◴ aggregated from UI cache · reconciled ${esc(agoText(freshest))}</span>`
      : `<span class="cache-badge warn">◴ cache warming…</span>`;
    return `<div class="ctx-line">Showing <span class="srv-tag">all backup servers</span> ${badge}</div>`;
  }
  return serverCtxHtml();
}

/* Context line for cross-server views polled live from each server (clusters,
 * repositories — not held in the fleet cache). */
function fanoutCtxHtml() {
  return `<div class="ctx-line">Showing <span class="srv-tag">all backup servers</span>
    <span class="cache-badge ok" title="Polled live from each server (not the aggregation cache)">● all servers · live</span></div>`;
}

/* Per-server context line (the active server + a live indicator). Used where a
 * view is inherently single-server even under all-scope (e.g. config). */
function serverCtxHtml() {
  return `<div class="ctx-line">Backup server: <span class="srv-tag">${esc(serverLabel(currentServer))}</span>
    <span class="cache-badge ok" title="Live via this server's event stream">● live</span></div>`;
}

/* Substitute {fqdn} in a hypervisor URI — the actual connection string the
 * backup server uses to reach that host. */
function resolveUri(hv) {
  return (hv.uri || "").replace("{fqdn}", hv.fqdn || "");
}

/* FQDN / connection-URI / NBD cells for a hypervisor row — shared by every
 * hypervisor table so they read identically. */
function hvCells(hv) {
  return `<td class="mono small">${esc(hv.fqdn || "")}</td>
    <td class="mono small" title="${esc(hv.uri)}">${esc(resolveUri(hv))}</td>
    <td class="small">${esc(hv.nbd_ip || hv.fqdn || "")}${hv.nbd_tls ? " · tls" : ""}</td>`;
}

/* Best-effort client-side mirror of the server's Hypervisor.uri validation
 * (config.py _validate_uri) — catches the common mistakes before submit. The
 * server's 422 stays authoritative and renders inline if anything slips past. */
const HV_URI_SCHEMES = ["qemu", "qemu+ssh", "qemu+tls"];
function hypervisorUriError(uri, fqdn) {
  if (!uri) return "libvirt URI is required";
  if (uri.includes("?")) return "query parameters are not allowed in the URI";
  if (uri.includes("#")) return "a URI fragment is not allowed";
  const scheme = uri.split("://", 1)[0].toLowerCase();
  if (!HV_URI_SCHEMES.includes(scheme)) {
    return `transport '${scheme}' is not allowed (use ${HV_URI_SCHEMES.join(", ")})`;
  }
  const resolved = uri.replace("{fqdn}", fqdn || "");
  if (/\s/.test(resolved)) return "the URI must not contain whitespace";
  // A host/user beginning with '-' would be read by ssh as an option.
  const authority = (resolved.split("://")[1] || "").split("/")[0];
  const host = authority.includes("@") ? authority.split("@").pop() : authority;
  const user = authority.includes("@") ? authority.split("@")[0] : "";
  if (host.startsWith("-")) return `invalid host '${host}'`;
  if (user.startsWith("-")) return `invalid username '${user}'`;
  return null;
}

/* ---------------- helpers ---------------- */

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function fmtBytes(n) {
  if (n == null) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  let v = Number(n);
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(v >= 100 || i === 0 ? 0 : 1)} ${units[i]}`;
}

function fmtRate(bps) {
  if (bps == null) return "—";
  return `${fmtBytes(bps)}/s`;
}

/* Storage-pressure coloring shared by every usage bar/tile. */
function usageClass(pct) { return pct > 90 ? "err" : pct > 75 ? "warn" : ""; }

/* Sum total/used/free bytes across repositories; `get` maps a row to the object
 * carrying the *_bytes fields (e.g. r.latest for fleet snapshots). */
function sumRepoBytes(repos, get = (r) => r) {
  return (repos || []).reduce((a, r) => {
    const l = get(r) || {};
    a.total += l.total_bytes || 0; a.used += l.used_bytes || 0; a.free += l.free_bytes || 0;
    return a;
  }, { total: 0, used: 0, free: 0 });
}

/* Chart series colors — the single source for every hardcoded series color. */
const C_BLUE = "#4a90d9", C_TERRA = "#e2725b", C_GREEN = "#5cb85c", C_GOLD = "#c9a227";
const C_RED = "#e05a4e";  // matches --err (dark)
const _CHART_PALETTE = [C_BLUE, C_TERRA, C_GREEN, C_GOLD];

/* Hex (#rgb / #rrggbb) → rgba() string at alpha `a`. */
function _alpha(hex, a) {
  let h = String(hex).replace("#", "");
  if (h.length === 3) h = h.split("").map((c) => c + c).join("");
  const n = parseInt(h, 16);
  if (!Number.isFinite(n) || h.length !== 6) return hex;
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
}

/* Split fleet-metrics samples (each carrying `server_id`) into one chart series
 * per server, mapping each row to a {x,y} point via `pt`. */
function bySrvSeries(samples, pt) {
  const groups = {};
  for (const s of samples || []) (groups[s.server_id] ||= []).push(s);
  return Object.keys(groups).sort().map((sid) => ({
    key: sid,
    label: serverLabel(sid),
    points: groups[sid].map(pt).filter((p) => p.y != null).sort((a, b) => a.x - b.x),
  }));
}

/* Vertical area gradient (strong at the line, fading to transparent) — the
 * polished fill used under line charts, matching the design mockup. */
function _areaGradient(color) {
  return {
    type: "linear", x: 0, y: 0, x2: 0, y2: 1,
    colorStops: [
      { offset: 0, color: _alpha(color, 0.28) },
      { offset: 1, color: _alpha(color, 0.02) },
    ],
  };
}

/* Gap threshold: the data's own median inter-sample spacing × maxGapRatio. */
function gapThreshold(p, opts = {}) {
  const gaps = [];
  for (let i = 1; i < p.length; i++) gaps.push(p[i].x - p[i - 1].x);
  const median = [...gaps].sort((a, b) => a - b)[Math.floor(gaps.length / 2)] || 0;
  return Math.max(median * (opts.maxGapRatio || 4), 1);
}

/* For rate/throughput series a gap means "no activity", so fill it with zeros
 * instead of breaking or interpolating: drop to 0 right after the last sample,
 * stay 0 across the gap, rise at the next. Gaps are detected from the data's own
 * median spacing × maxGapRatio. With a fixed domain the leading/trailing edges
 * are anchored at 0 too, so quiet periods — including "now" — read as a flat 0. */
function zeroFillGaps(points, opts = {}) {
  const p = points || [];
  if (!p.length) return p;
  const max = gapThreshold(p, opts);
  const out = [];
  if (opts.domainMin != null && p[0].x - opts.domainMin > max) out.push({ x: opts.domainMin, y: 0 }, { x: p[0].x, y: 0 });
  for (let i = 0; i < p.length; i++) {
    if (i > 0 && p[i].x - p[i - 1].x > max) out.push({ x: p[i - 1].x, y: 0 }, { x: p[i].x, y: 0 });
    out.push(p[i]);
  }
  if (opts.domainMax != null && opts.domainMax - p[p.length - 1].x > max) out.push({ x: p[p.length - 1].x, y: 0 }, { x: opts.domainMax, y: 0 });
  return out;
}

// Independent per-chart time ranges (seconds; null = all time).
const RANGE_OPTS = [
  ["5m", 300], ["15m", 900], ["30m", 1800], ["1h", 3600], ["6h", 21600],
  ["24h", 86400], ["7d", 604800], ["30d", 2592000], ["90d", 7776000],
  ["1y", 31536000], ["all", null],
];

function sinceQ(since, joiner = "?") { return since ? `${joiner}since=${encodeURIComponent(since)}` : ""; }
function fmtPct(v) { return `${Math.round(v)}%`; }
function fmtCores(v) { return `${v.toFixed(2)} cores`; }

/* Trailing-edge debounce (coalesces live-event refresh bursts). */
function debounce(fn, ms) {
  let t;
  return () => { clearTimeout(t); t = setTimeout(fn, ms); };
}

/* ============================================================================
 * ECharts charts. `ncChart` wraps an ECharts instance in a `.metric` card with
 * its own range selector, registers with `liveCharts` for SSE-driven live
 * redraw, and is tracked in `activeCharts` for disposal + theme re-render. Data
 * preprocessing (gap-break, zero-fill) stays in JS — ECharts has no adaptive
 * gap detection.
 * ==========================================================================*/

// Every live ECharts instance: {inst, el, ro, lastOption}. disposeCharts()
// tears down those whose card left the DOM (route change / login).
const activeCharts = new Set();

/* Resolve the *effective* theme for ECharts. In "system" mode (no data-theme
 * attribute) fall back to the OS preference so charts match the CSS, which is
 * driven by prefers-color-scheme. */
function echartsThemeName() {
  const explicit = document.documentElement.dataset.theme;
  if (explicit === "light") return "nc-light";
  if (explicit === "dark") return "nc-dark";
  const prefersLight = window.matchMedia
    && window.matchMedia("(prefers-color-scheme: light)").matches;
  return prefersLight ? "nc-light" : "nc-dark";
}

/* Build ECharts themes from the live CSS custom properties so charts match the
 * app's palette in both modes. Called once at boot (themes are registered
 * globally on the echarts singleton). */
function registerEchartsThemes() {
  if (typeof echarts === "undefined") return;
  const root = document.documentElement;
  const prev = root.dataset.theme;
  for (const mode of ["dark", "light"]) {
    root.dataset.theme = mode;
    const cs = getComputedStyle(root);
    const v = (name, fallback) => (cs.getPropertyValue(name).trim() || fallback);
    const text = v("--text", "#d6dde6");
    const dim = v("--text-dim", "#8494a7");
    const border = v("--border", "#2a3441");
    const panel = v("--bg-panel", "#171d24");
    echarts.registerTheme(`nc-${mode}`, {
      color: _CHART_PALETTE,
      backgroundColor: "transparent",
      textStyle: { color: dim, fontFamily: "inherit" },
      title: { textStyle: { color: text } },
      legend: { textStyle: { color: dim }, inactiveColor: border },
      categoryAxis: {
        axisLine: { lineStyle: { color: border } },
        axisTick: { lineStyle: { color: border } },
        axisLabel: { color: dim },
        splitLine: { show: false },
      },
      valueAxis: {
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { color: dim },
        splitLine: { lineStyle: { color: border, opacity: 0.5 } },
      },
      timeAxis: {
        axisLine: { lineStyle: { color: border } },
        axisTick: { lineStyle: { color: border } },
        axisLabel: { color: dim },
        splitLine: { show: false },
      },
      tooltip: {
        backgroundColor: panel,
        borderColor: border,
        textStyle: { color: text },
      },
      dataZoom: [{
        textStyle: { color: dim },
        borderColor: border,
        dataBackground: { lineStyle: { color: border }, areaStyle: { color: border } },
        fillerColor: "rgba(74,144,217,0.12)",
        handleStyle: { color: dim },
        moveHandleStyle: { color: dim },
      }],
    });
  }
  if (prev) root.dataset.theme = prev; else delete root.dataset.theme;
}

/* Dispose ECharts instances whose card left the DOM (or all, when force). Called
 * on route change + login — ECharts instances hold canvases/listeners that an
 * innerHTML wipe alone would leak. */
function disposeCharts(force = false) {
  for (const rec of [...activeCharts]) {
    if (force || !rec.el.isConnected) {
      try { rec.ro?.disconnect(); } catch { /* ignore */ }
      try { echarts.dispose(rec.inst); } catch { /* ignore */ }
      activeCharts.delete(rec);
    }
  }
}

/* Re-render every live chart under the new theme (ECharts has no live setTheme:
 * dispose + re-init + replay the cached option, no data re-fetch). */
function rethemeCharts() {
  if (typeof echarts === "undefined") return;
  const name = echartsThemeName();
  for (const rec of activeCharts) {
    const opt = rec.lastOption;
    try { echarts.dispose(rec.inst); } catch { /* ignore */ }
    rec.inst = echarts.init(rec.el, name);
    if (opt) rec.inst.setOption(opt);
  }
}

/* Duration formatter (y-axis + tooltip). Seconds → s / m / h. */
function fmtSecs(v) {
  if (v == null) return "—";
  if (v < 90) return `${Math.round(v)}s`;
  if (v < 5400) return `${(v / 60).toFixed(1)}m`;
  return `${(v / 3600).toFixed(1)}h`;
}

/* Break the line on data gaps: detect a gap as the median inter-sample spacing
 * × ratio, and insert a null point after each so ECharts breaks the
 * line there (connectNulls stays false). Persisting quantities skip this. */
function gapsToNulls(points, opts = {}) {
  const p = points || [];
  if (opts.connectGaps || p.length < 2) return p.map((q) => [q.x, q.y]);
  const max = gapThreshold(p, opts);
  const out = [];
  for (let i = 0; i < p.length; i++) {
    if (i > 0 && p[i].x - p[i - 1].x > max) out.push([p[i - 1].x + 1, null]);
    out.push([p[i].x, p[i].y]);
  }
  return out;
}

/* Preprocess one time-series' points into ECharts [x,y] pairs by metric type:
 *   zeroFill  -> rate: quiet gaps drop to 0, empty -> a flat 0 line over the
 *                domain (so "no activity" reads as 0, never "no data").
 *   connectGaps -> persisting quantity: straight through.
 *   default   -> break the line on real gaps. */
function preparePoints(points, opts, domainMin, domainMax) {
  const p = points || [];
  if (opts.zeroFill) {
    if (!p.length) {
      const a = domainMin != null ? domainMin : Date.now() - 86400000;
      const b = domainMax != null ? domainMax : Date.now();
      return [[a, 0], [b, 0]];
    }
    return zeroFillGaps(p, { ...opts, domainMin, domainMax }).map((q) => [q.x, q.y]);
  }
  return gapsToNulls(p, opts);
}

const _NUMFMT = (fmt) => (fmt || ((v) => (v == null ? "—" : String(v))));

/* Build the ECharts option for a line / stacked-area chart. */
function buildTimeOption(series, opts, domainMin, domainMax) {
  const fy = _NUMFMT(opts.fmtY);
  const live = (series || []).filter((s) => (s.points && s.points.length) || opts.zeroFill);
  const src = live.length ? live : (series || []);
  const ecSeries = src.map((s, i) => {
    const color = s.color || _CHART_PALETTE[i % _CHART_PALETTE.length];
    const base = {
      name: s.label || s.key || `s${i}`,
      type: "line",
      showSymbol: false,
      smooth: false,
      connectNulls: false,
      // No `sampling`: LTTB would drop the zero/null markers zeroFillGaps and
      // gapsToNulls insert, turning quiet gaps into long interpolated ramps.
      lineStyle: { width: 2, color },
      itemStyle: { color },
      emphasis: { focus: "series" },
      // One treatment for every chart, line or stacked-area: a 2px line over a
      // gradient fill fading to transparent (matches the design mockup).
      areaStyle: { color: _areaGradient(color) },
      data: preparePoints(s.points, opts, domainMin, domainMax),
    };
    if (opts.type === "stacked") base.stack = "total";
    if (s.key) base.id = s.key;
    return base;
  });
  const labeled = src.filter((s) => s.label).length;
  return {
    animation: false,
    grid: { left: 8, right: 12, top: labeled > 1 ? 30 : 10, bottom: 44, containLabel: true },
    legend: labeled > 1
      ? { show: true, top: 0, itemWidth: 10, itemHeight: 10, data: src.filter((s) => s.label).map((s) => s.label) }
      : { show: false },
    tooltip: {
      trigger: "axis",
      confine: true,
      valueFormatter: (v) => fy(v),
    },
    xAxis: {
      type: "time",
      min: domainMin != null ? domainMin : "dataMin",
      max: domainMax != null ? domainMax : "dataMax",
      axisLabel: { hideOverlap: true },
    },
    yAxis: {
      type: "value",
      min: (opts.zeroFill || opts.type === "stacked") ? 0 : null,
      axisLabel: { formatter: (v) => fy(v) },
      splitNumber: 3,
    },
    dataZoom: [
      { type: "inside", xAxisIndex: 0 },
      { type: "slider", xAxisIndex: 0, height: 16, bottom: 6, showDetail: false, brushSelect: false },
    ],
    series: ecSeries,
  };
}

/* Build the ECharts option for a category bar / grouped-bar chart.
 * data = {categories:[{label,sub?}], series:[{label?,color?,data:[num|null]}]} */
function buildBarOption(data, opts) {
  const fy = _NUMFMT(opts.fmtY);
  const cats = (data.categories || []).map((c) => c.label);
  const many = cats.length > 40;
  const ecSeries = (data.series || []).map((s, i) => {
    const color = s.color || _CHART_PALETTE[i % _CHART_PALETTE.length];
    return {
      name: s.label || `s${i}`,
      type: "bar",
      barMaxWidth: 26,
      itemStyle: { color, borderRadius: [3, 3, 0, 0] },
      emphasis: { focus: "series" },
      data: s.data,
    };
  });
  const labeled = (data.series || []).filter((s) => s.label).length;
  return {
    animation: false,
    grid: { left: 8, right: 12, top: labeled > 1 ? 30 : 10, bottom: 44, containLabel: true },
    legend: labeled > 1
      ? { show: true, top: 0, itemWidth: 10, itemHeight: 10 }
      : { show: false },
    tooltip: {
      trigger: "axis", axisPointer: { type: "shadow" }, confine: true,
      valueFormatter: (v) => fy(v)
    },
    xAxis: { type: "category", data: cats, axisLabel: { hideOverlap: true, interval: "auto" } },
    yAxis: { type: "value", min: 0, axisLabel: { formatter: (v) => fy(v) }, splitNumber: 3 },
    dataZoom: [
      { type: "inside", xAxisIndex: 0, startValue: many ? cats.length - 40 : 0 },
      {
        type: "slider", xAxisIndex: 0, height: 16, bottom: 6, showDetail: false,
        brushSelect: false, startValue: many ? cats.length - 40 : 0
      },
    ],
    series: ecSeries,
  };
}

/* Short-TTL GET memo: callers hitting the same endpoint+window in one redraw
 * tick (the `since` URL is quantized to the second, see ncChart.draw) share a
 * single in-flight request instead of each fetching independently. Caches the
 * promise, so synchronous callers in a tick get the same one; only for
 * idempotent reads (never mutations). */
function memoized(fetcher, defaultTtl) {
  const cache = new Map();  // path -> {at, promise}
  return (path, ttl = defaultTtl) => {
    const now = Date.now();
    const hit = cache.get(path);
    if (hit && now - hit.at < ttl) return hit.promise;
    const promise = fetcher(path);
    cache.set(path, { at: now, promise });
    if (cache.size > 128) {  // opportunistic eviction of stale entries
      for (const [k, v] of cache) if (now - v.at >= ttl) cache.delete(k);
    }
    return promise;
  };
}
const cachedApi = memoized((path) => api(path), 1500);
/* Same memo for gateway /fleet/* GETs, so a redraw burst across all-scope
 * charts sharing one `since` collapses into one upstream fan-out. Separate
 * cache: fleet paths aren't server-scoped. */
const fleetCached = memoized((path) => fleet(path), 2500);

/* Mount an ECharts chart with its own range selector into `parent`.
 *   loader(sinceISO|null) -> Promise<series[]>            (time charts)
 *                          | Promise<{categories, series}> (bar charts)
 *   opts: {title, type, defaultRange, ranges, noRange, domain, fmtY,
 *          connectGaps, zeroFill, live, kind, height, onInit}
 * Registers with liveCharts (live redraw) + activeCharts (dispose/retheme). */
function ncChart(parent, loader, opts = {}) {
  const def = opts.defaultRange === undefined ? 86400 : opts.defaultRange;
  const rangeOpts = opts.ranges || RANGE_OPTS;
  const card = document.createElement("div");
  card.className = "metric";
  card.innerHTML = `
    <div class="metric-head">
      <h3>${opts.title || ""}</h3>
      ${opts.noRange ? "" : `<select class="slim metric-range">${rangeOpts.map(([l, s]) =>
    `<option value="${s == null ? "" : s}"${s === def ? " selected" : ""}>${l}</option>`).join("")}</select>`}
    </div>
    <div class="metric-body"><div class="echart" style="height:${opts.height || 200}px"></div></div>`;
  parent.appendChild(card);
  const sel = card.querySelector(".metric-range");
  const el = card.querySelector(".echart");
  const inst = echarts.init(el, echartsThemeName());
  const ro = new ResizeObserver(() => inst.resize());
  ro.observe(el);
  const rec = { inst, el, ro, lastOption: null };
  activeCharts.add(rec);

  let seq = 0;
  let hadData = false;
  async function draw(rangeChanged = false) {
    const my = ++seq;
    let since = null, domainMin = null, domainMax = null;
    if (opts.noRange && opts.domain) {
      [domainMin, domainMax] = opts.domain();
    } else if (sel) {
      const secs = sel.value ? Number(sel.value) : null;
      // Quantize to the second so charts sharing an endpoint+window in one
      // redraw tick produce the same `since` URL and collapse to one fetch
      // (see cachedApi). Sub-second axis drift is invisible.
      const now = Math.floor(Date.now() / 1000) * 1000;
      since = secs ? new Date(now - secs * 1000).toISOString() : null;
      domainMin = secs ? now - secs * 1000 : null;
      domainMax = secs ? now : null;
    }
    let result;
    try { result = await loader(since); } catch { result = null; }
    if (my !== seq || !card.isConnected) return;

    const isBar = opts.type === "bar" || opts.type === "groupedBar";
    let empty, option;
    if (isBar) {
      const d = result || { categories: [], series: [] };
      empty = !(d.categories && d.categories.length);
      option = empty ? null : buildBarOption(d, opts);
    } else {
      const series = result || [];
      const hasPts = series.some((s) => s.points && s.points.length);
      // Rate charts render a flat-0 line even with no data; others show a note.
      empty = !hasPts && !opts.zeroFill;
      option = empty ? null : buildTimeOption(series, opts, domainMin, domainMax);
    }
    const body = card.querySelector(".metric-body");
    if (empty) {
      if (el.isConnected) { body.innerHTML = `<div class="empty">no data yet</div>`; }
      rec.el = body.querySelector(".echart") || rec.el;
      hadData = false;
      return;
    }
    if (!body.querySelector(".echart")) {
      // Re-create the canvas host after an empty-note render.
      body.innerHTML = `<div class="echart" style="height:${opts.height || 200}px"></div>`;
      rec.el = body.querySelector(".echart");
      rec.inst = echarts.init(rec.el, echartsThemeName());
      ro.observe(rec.el);
    }
    rec.lastOption = option;
    const notMerge = !hadData || rangeChanged;
    rec.inst.setOption(option, notMerge ? { notMerge: true } : { replaceMerge: ["series"] });
    if (rangeChanged) {
      rec.inst.dispatchAction({ type: "dataZoom", start: 0, end: 100 });
    }
    hadData = true;
    if (opts.onInit) opts.onInit(rec.inst, rec);
  }
  if (sel) sel.addEventListener("change", () => draw(true));
  liveCharts.push({ draw: () => draw(false), live: !!opts.live, kind: opts.kind });
  draw();
  return draw;
}

/* A donut gauge showing 0–100%. `center` overrides the middle label. */
function svgGauge(percent, opts = {}) {
  const p = Math.max(0, Math.min(100, percent || 0));
  const r = 42, circ = 2 * Math.PI * r, off = circ * (1 - p / 100);
  const color = opts.color || (p > 90 ? C_RED : p > 75 ? C_GOLD : C_BLUE);
  return `<svg viewBox="0 0 100 100" class="gauge">
    <circle cx="50" cy="50" r="${r}" class="gauge-track" fill="none" stroke-width="9"/>
    <circle cx="50" cy="50" r="${r}" fill="none" stroke="${color}" stroke-width="9"
      stroke-dasharray="${circ.toFixed(1)}" stroke-dashoffset="${off.toFixed(1)}"
      stroke-linecap="round" transform="rotate(-90 50 50)"/>
    <text x="50" y="50" class="gauge-text">${esc(opts.center != null ? opts.center : Math.round(p) + "%")}</text>
  </svg>`;
}

/* Cumulative-counter samples → per-interval rate points (for /proc series). */
function ratePoints(samples, field) {
  const pts = [];
  for (let i = 1; i < samples.length; i++) {
    const dt = (Date.parse(samples[i].ts) - Date.parse(samples[i - 1].ts)) / 1000;
    if (dt > 0) {
      const d = (samples[i][field] || 0) - (samples[i - 1][field] || 0);
      pts.push({ x: Date.parse(samples[i].ts), y: Math.max(0, d) / dt });
    }
  }
  return pts;
}

// Inverse of fmtBytes: "1MB"/"2.3GiB"/"500K"/"1024" → bytes. The API is
// bytes-only, so forms convert before sending. Returns null for empty input
// (field unset) and NaN for anything unparseable (caller shows an error).
function parseSize(str) {
  if (str == null) return null;
  const s = String(str).trim();
  if (!s) return null;
  const m = s.match(/^([0-9]*\.?[0-9]+)\s*([a-zA-Z]*)$/);
  if (!m) return NaN;
  const units = {
    "": 1, b: 1, k: 1e3, kb: 1e3, kib: 1024, m: 1e6, mb: 1e6, mib: 1024 ** 2,
    g: 1e9, gb: 1e9, gib: 1024 ** 3, t: 1e12, tb: 1e12, tib: 1024 ** 4,
  };
  const unit = m[2].toLowerCase();
  if (!(unit in units)) return NaN;
  return Math.round(parseFloat(m[1]) * units[unit]);
}

function fmtTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return esc(iso);
  return d.toLocaleString(undefined, {
    month: "short", day: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  });
}

// Options for a restore-point <select>, shared by the mount and restore dialogs
// so both read identically: a "whole chain" default, then each point as
// `point <i> · <date> · <token>` (date dropped when unknown; the last point is
// flagged as equivalent to the whole chain). `times` maps a token -> ISO.
function restorePointOptions(points, times) {
  times = times || {};
  return (
    `<option value="" selected>Latest (whole chain)</option>` +
    points
      .map(
        (p, i) =>
          `<option value="${esc(p)}">point ${i}${times[p] ? ` · ${fmtTime(times[p])}` : ""} · ${esc(p)}${i === points.length - 1 ? " (= whole chain)" : ""}</option>`,
      )
      .join("")
  );
}

function fmtDuration(startIso, endIso) {
  if (!startIso) return "—";
  const start = new Date(startIso).getTime();
  const end = endIso ? new Date(endIso).getTime() : Date.now();
  const s = Math.max(0, Math.round((end - start) / 1000));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

/* Duration text wrapped so a still-running job (no end) carries a
   data-elapsed-start marker; the global ticker advances it once a second. */
function elapsedHtml(startIso, endIso) {
  if (!startIso) return "—";
  const attr = endIso ? "" : ` data-elapsed-start="${esc(startIso)}"`;
  return `<span${attr}>${fmtDuration(startIso, endIso)}</span>`;
}

// Hypervisor reachability badge (reuses the job-pill palette): up=green,
// down=red, unverified=amber, checking/unknown=neutral.
function hvStatusPill(status) {
  const cls = { up: "pill-succeeded", down: "pill-failed", unverified: "pill-cancelling" }[status]
    || "pill-neutral";
  const label = status === "checking" ? "checking…" : (status || "unknown");
  return `<span class="pill ${cls}">${esc(label)}</span>`;
}

function pill(status) {
  const known = ["succeeded", "failed", "running", "queued", "cancelling", "cancelled", "interrupted", "skipped"];
  // Mount lifecycle statuses reuse the closest job-pill styling (label unchanged):
  // mapping ≈ in-progress, ready ≈ done-ok, closed ≈ neutral/finished.
  const alias = {
    mapping: "running", ready: "succeeded", closed: "neutral",
    // one-off scheduled-backup statuses, styled by their closest job pill:
    pending: "queued", firing: "running", fired: "succeeded", missed: "failed",
  };
  const key = alias[status] || status;
  const cls = known.includes(key) ? `pill-${key}` : "pill-neutral";
  return `<span class="pill ${cls}">${esc(status)}</span>`;
}

function toast(message, kind = "info") {
  const node = document.createElement("div");
  node.className = `toast ${kind}`;
  node.textContent = message;
  $("#toasts").appendChild(node);
  setTimeout(() => node.remove(), 5000);
}

/* Gateway-local fleet endpoint (cross-server, served from the aggregation
 * cache): GET /fleet/{path}. Not proxied to any single backend. */
async function fleet(path) {
  return handleResponse(await fetch(`/fleet${path}`));
}

/* Make `id` the active server (per-server views/streams/permissions target it)
 * without changing the view scope — used when drilling into a specific server's
 * detail from a cross-server list. */
function focusServer(id) {
  if (!id || id === currentServer) return;
  currentServer = id;
  localStorage.setItem("nc-server", id);
  CALLER_PERMS = {};  // permissions are per server
  refreshServerBindings();
}

/* Re-point everything that hangs off the active server: nav gating, footer
 * version, and the event + metrics streams. */
function refreshServerBindings() {
  updateAuditNav();
  loadFooterVersion();
  connectEvents();
  connectMetricsStream();
}

async function api(path, options = {}) {
  return apiOn(currentServer, path, options);
}

/* Like `api`, but against a specific server (not necessarily the active one) —
 * used to schedule/cancel a one-off on the backend the user picked in all-scope.
 * Same JSON-body handling, 401 handling and detailed error decoding as `api`. */
async function apiOn(serverId, path, options = {}) {
  const opts = { ...options };
  if (opts.body !== undefined && typeof opts.body !== "string") {
    opts.body = JSON.stringify(opts.body);
    opts.headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  }
  return handleResponse(await fetch(`/s/${encodeURIComponent(serverId)}/api/v1${path}`, opts));
}

/* Shared response handling for every gateway fetch: 401 → login screen; error
 * bodies decoded to a detailed message (incl. pydantic 422 arrays). */
async function handleResponse(response) {
  if (response.status === 401) {
    // Session expired / not logged in — drop to the login screen.
    renderLogin();
    throw new Error("authentication required");
  }
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    try {
      const data = await response.json();
      const d = data.detail ?? data;
      if (typeof d === "string") detail = d;
      else if (Array.isArray(d)) {
        // pydantic 422: [{loc, msg, ...}, ...] → one line per error
        detail = d.map((e) => `${(e.loc || []).join(".")}: ${e.msg || JSON.stringify(e)}`).join("\n");
      } else detail = d.message || JSON.stringify(d);
    } catch { /* non-JSON error body */ }
    throw new Error(detail);
  }
  if (response.status === 204) return null;
  const type = response.headers.get("content-type") || "";
  return type.includes("json") ? response.json() : response.text();
}

/* ---------------- cron editor ----------------
 * Client-side interpreter for the 5-field cron strings the service uses
 * (schedule = when backups run, rotation = when a new period/chain starts).
 * Classic cron day-of-week numbering (0/7 = Sunday); numeric weekdays get a
 * warning because APScheduler counts 0 = Monday — names are unambiguous. */

const CRON_MONTHS = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const CRON_DOWS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const CRON_MONTH_NAMES = Object.fromEntries(CRON_MONTHS.map((n, i) => [n.toLowerCase(), i]).slice(1));
const CRON_DOW_NAMES = Object.fromEntries(CRON_DOWS.map((n, i) => [n.toLowerCase(), i]));

function parseCron(expr) {
  const fields = expr.trim().split(/\s+/);
  if (fields.length !== 5) {
    throw new Error("needs 5 fields: minute hour day-of-month month day-of-week");
  }
  const parseField = (field, min, max, names, label) => {
    const out = new Set();
    for (const part of field.split(",")) {
      const [rangePart, stepPart, junk] = part.split("/");
      if (junk !== undefined || part === "") throw new Error(`${label}: bad item '${part}'`);
      const step = stepPart === undefined ? 1 : Number(stepPart);
      if (!Number.isInteger(step) || step < 1) throw new Error(`${label}: bad step '${part}'`);
      let lo = min, hi = max;
      if (rangePart !== "*") {
        const [a, b, extra] = rangePart.split("-");
        if (extra !== undefined) throw new Error(`${label}: bad range '${rangePart}'`);
        const norm = (s) => {
          const named = names?.[String(s).toLowerCase()];
          const v = named !== undefined ? named : Number(s);
          if (s === "" || s === undefined || !Number.isInteger(v)) throw new Error(`${label}: bad value '${s}'`);
          return v;
        };
        lo = norm(a);
        hi = b === undefined ? lo : norm(b);
      }
      if (lo < min || hi > max || lo > hi) throw new Error(`${label}: '${part}' out of range ${min}-${max}`);
      for (let v = lo; v <= hi; v += step) out.add(v);
    }
    return out;
  };
  const dow = parseField(fields[4], 0, 7, CRON_DOW_NAMES, "day-of-week");
  if (dow.delete(7)) dow.add(0); // 7 = Sunday, as in classic cron
  return {
    minute: parseField(fields[0], 0, 59, null, "minute"),
    hour: parseField(fields[1], 0, 23, null, "hour"),
    dom: parseField(fields[2], 1, 31, null, "day-of-month"),
    month: parseField(fields[3], 1, 12, CRON_MONTH_NAMES, "month"),
    dow,
    minuteStar: fields[0] === "*",
    hourStar: fields[1] === "*",
    domStar: fields[2] === "*",
    monthStar: fields[3] === "*",
    dowStar: fields[4] === "*",
    dowNumeric: fields[4] !== "*" && /\d/.test(fields[4]),
  };
}

function cronDayMatches(c, day) {
  if (!c.month.has(day.getUTCMonth() + 1)) return false;
  const domOk = c.dom.has(day.getUTCDate());
  const dowOk = c.dow.has(day.getUTCDay());
  // classic cron: both dom and dow restricted → OR (the validator rejects
  // that case anyway); otherwise a * field is a wildcard → AND
  return !c.domStar && !c.dowStar ? domOk || dowOk : domOk && dowOk;
}

/* Next `count` fire times strictly after `from` (scans up to two years). */
function cronNextFires(c, count = 3, from = new Date()) {
  const fires = [];
  const hours = [...c.hour].sort((a, b) => a - b);
  const minutes = [...c.minute].sort((a, b) => a - b);
  const day0 = Date.UTC(from.getUTCFullYear(), from.getUTCMonth(), from.getUTCDate());
  for (let d = 0; d <= 731 && fires.length < count; d++) {
    const day = new Date(day0 + d * 86400000);
    if (!cronDayMatches(c, day)) continue;
    for (const h of hours) {
      for (const m of minutes) {
        const t = new Date(day.getTime() + (h * 60 + m) * 60000);
        if (t > from) {
          fires.push(t);
          if (fires.length >= count) return fires;
        }
      }
    }
  }
  return fires;
}

/* Most recent fire time at or before `from` (for "current period since …"). */
function cronPrevFire(c, from = new Date()) {
  const hours = [...c.hour].sort((a, b) => b - a);
  const minutes = [...c.minute].sort((a, b) => b - a);
  const day0 = Date.UTC(from.getUTCFullYear(), from.getUTCMonth(), from.getUTCDate());
  for (let d = 0; d <= 731; d++) {
    const day = new Date(day0 - d * 86400000);
    if (!cronDayMatches(c, day)) continue;
    for (const h of hours) {
      for (const m of minutes) {
        const t = new Date(day.getTime() + (h * 60 + m) * 60000);
        if (t <= from) return t;
      }
    }
  }
  return null;
}

function describeCron(c) {
  const sorted = (set) => [...set].sort((a, b) => a - b);
  const pad = (n) => String(n).padStart(2, "0");
  const hours = sorted(c.hour);
  const minutes = sorted(c.minute);
  let time;
  if (c.minuteStar && c.hourStar) time = "every minute";
  else if (c.minuteStar) time = `every minute during ${hours.map((h) => `${pad(h)}:xx`).join(", ")} UTC`;
  else if (c.hourStar) time = `at minute ${minutes.join(", ")} of every hour`;
  else if (hours.length * minutes.length <= 4) {
    time = `at ${hours.flatMap((h) => minutes.map((m) => `${pad(h)}:${pad(m)}`)).join(", ")} UTC`;
  } else time = `at minutes ${minutes.join(",")} past hours ${hours.join(",")} UTC`;
  const days = [];
  if (!c.domStar) days.push(`on day ${sorted(c.dom).join(", ")} of the month`);
  if (!c.dowStar) days.push(`on ${sorted(c.dow).map((d) => CRON_DOWS[d]).join(", ")}`);
  if (!c.monthStar) days.push(`in ${sorted(c.month).map((m) => CRON_MONTHS[m]).join(", ")}`);
  return `${time}, ${days.length ? days.join(", ") : "every day"}`;
}

function ordinal(n) {
  const s = ["th", "st", "nd", "rd"], v = n % 100;
  return n + (s[(v - 20) % 10] || s[v] || s[0]);
}
function cap(s) { return s.charAt(0).toUpperCase() + s.slice(1).toLowerCase(); }

/* Short, human, best-effort cron label for the simple cluster view; falls back
 * to the raw expression for anything it can't summarize. e.g. "daily",
 * "every Mon, Fri", "every 4th Mon", "monthly (1st)". */
function cronShort(expr) {
  if (!expr) return "manual";
  const fields = expr.trim().split(/\s+/);
  if (fields.length === 5) {
    // nth-weekday extension (mon#4 / 1#4) — parseCron can't, so match it here.
    const m = fields[4].match(/^([a-z]{3}|[0-7])#([1-5])$/i);
    if (m && fields[2] === "*") {
      const dow = /^\d$/.test(m[1]) ? CRON_DOWS[+m[1] % 7] : cap(m[1]);
      return `every ${ordinal(+m[2])} ${dow}`;
    }
  }
  let c;
  try { c = parseCron(expr); } catch { return expr; }
  const dows = [...c.dow].sort((a, b) => a - b);
  const doms = [...c.dom].sort((a, b) => a - b);
  const months = () => [...c.month].sort((a, b) => a - b).map((mo) => CRON_MONTHS[mo]).join(", ");
  if (!c.domStar && c.dowStar) {  // day-of-month → monthly
    const which = doms.map(ordinal).join(", ");
    return c.monthStar ? `monthly (${which})` : `${which} of ${months()}`;
  }
  if (c.domStar && !c.dowStar) {  // day-of-week → weekly
    const set = new Set(dows);
    if (dows.length === 7) return "daily";
    if (dows.length === 5 && [1, 2, 3, 4, 5].every((d) => set.has(d))) return "weekdays";
    if (dows.length === 2 && set.has(0) && set.has(6)) return "weekends";
    return `every ${dows.map((d) => CRON_DOWS[d]).join(", ")}`;
  }
  if (c.domStar && c.dowStar) return c.monthStar ? "daily" : `daily in ${months()}`;
  return expr;
}

function fmtFire(t) {
  const opts = { weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false };
  const utc = t.toLocaleString(undefined, { ...opts, timeZone: "UTC" });
  const local = t.toLocaleString(undefined, opts);
  return `${utc} UTC (${local} local)`;
}

function cronPreviewHtml(expr, mode) {
  if (!expr) {
    return mode === "rotation"
      ? `<span class="cp-err">rotation is required</span>`
      : `<span class="cp-desc">no schedule — manual backups only</span>`;
  }
  let c;
  try { c = parseCron(expr); }
  catch (err) { return `<span class="cp-err">${esc(err.message)}</span>`; }
  const warnings = [];
  if (!c.domStar && !c.dowStar) {
    warnings.push("restricts both day-of-month and day-of-week — the server rejects this; restrict only one");
  }
  if (c.dowNumeric) {
    warnings.push("numeric weekdays are ambiguous (cron: 0=Sun, APScheduler: 0=Mon) — use names sun…sat");
  }
  const lines = [];
  if (mode === "rotation") {
    lines.push(`<span class="cp-desc">New rotation period (fresh chain folder) starts ${esc(describeCron(c))}.</span>`);
    const prev = cronPrevFire(c);
    if (prev) lines.push(`Current period since ${esc(fmtFire(prev))}.`);
    const next = cronNextFires(c, 2);
    if (next.length) lines.push(`Next period${next.length > 1 ? "s" : ""}: ${next.map((t) => esc(fmtFire(t))).join(" · ")}`);
  } else {
    lines.push(`<span class="cp-desc">Backup runs ${esc(describeCron(c))}.</span>`);
    const next = cronNextFires(c, 3);
    if (next.length) lines.push(`Next: ${next.map((t) => esc(fmtFire(t))).join(" · ")}`);
    else lines.push(`<span class="cp-warn">never fires in the next two years</span>`);
  }
  for (const w of warnings) lines.push(`<span class="cp-warn">⚠ ${esc(w)}</span>`);
  return lines.join("<br>");
}

function cronFieldHtml(id, label, value, placeholder, helpHtml, mode) {
  const days = CRON_DOWS.map((d, i) =>
    `<label class="cb-day"><input type="checkbox" value="${i}">${d}</label>`).join("");
  const doms = Array.from({ length: 31 }, (_, i) =>
    `<label class="cb-day"><input type="checkbox" value="${i + 1}">${i + 1}</label>`).join("");
  // Only a schedule can be "manual" (no runs); a rotation is always required.
  const manualOpt = mode === "schedule" ? `<option value="manual">manual</option>` : "";
  return `
    <label class="field"><span>${esc(label)}
      <button type="button" class="help" data-help="${esc(id)}" aria-expanded="false" title="field help">?</button></span>
      <input type="text" id="${esc(id)}" class="mono" value="${esc(value)}" placeholder="${esc(placeholder)}"
             autocomplete="off" spellcheck="false"></label>
    <div class="cron-builder" id="${esc(id)}-builder">
      <span class="cb-inline">Type
        <select id="${esc(id)}-freq"><option value="day">day</option><option value="week">week</option><option value="month">month</option>${manualOpt}<option value="custom">custom</option></select>
      </span>
      <span class="cb-inline" id="${esc(id)}-time-wrap">at <input type="time" id="${esc(id)}-time" value="02:00"></span>
      <span class="cb-inline cb-multi" id="${esc(id)}-days-wrap" hidden>on ${days}</span>
      <span class="cb-inline cb-multi" id="${esc(id)}-doms-wrap" hidden>on day ${doms}</span>
    </div>
    <div class="cron-note" id="${esc(id)}-note" hidden>Custom cron — the picker can’t represent this schedule; edit the cron field directly.</div>
    <div class="help-pop" id="${esc(id)}-help" hidden>${helpHtml}</div>
    <div class="cron-preview" id="${esc(id)}-preview"></div>`;
}

function wireCronField(backdrop, id, mode) {
  const q = (sel) => $(sel, backdrop);
  const pad = (n) => String(n).padStart(2, "0");
  const input = q(`#${id}`);
  const preview = q(`#${id}-preview`);
  const note = q(`#${id}-note`);

  // The picker and the raw cron box are shown together and kept in sync: the picker
  // writes into the text input (the single source of truth read on submit), and
  // editing the raw cron reloads the picker when the schedule is representable.
  const freq = q(`#${id}-freq`);
  const time = q(`#${id}-time`);
  const timeWrap = q(`#${id}-time-wrap`);
  const daysWrap = q(`#${id}-days-wrap`);
  const domsWrap = q(`#${id}-doms-wrap`);
  const hasManual = mode === "schedule";

  // The shape the simple picker can represent: a single fire time, month = *,
  // and only one of day-of-month / day-of-week constrained.
  const pickerShape = (c) =>
    c.hour.size === 1 && c.minute.size === 1 && !c.hourStar && !c.minuteStar
    && c.monthStar && (c.domStar || c.dowStar);
  // True when the raw cron maps onto the picker, or when an empty schedule can
  // mean "manual".
  const isRepresentable = (raw) => {
    raw = (raw || "").trim();
    if (!raw) return hasManual;
    let c; try { c = parseCron(raw); } catch { return false; }
    return pickerShape(c);
  };
  // Flag custom cron so it's obvious the boxes above don't drive the schedule.
  const refreshNote = () => {
    note.hidden = !input.value.trim() || isRepresentable(input.value);
  };
  const update = () => {
    preview.innerHTML = cronPreviewHtml(input.value.trim(), mode);
    refreshNote();
  };
  // User edited the raw cron: reload the picker when representable (no-op otherwise),
  // then refresh preview + note.
  input.addEventListener("input", () => { loadBuilder(); update(); });

  const syncRows = () => {
    const f = freq.value;
    // manual = no schedule; custom = raw cron only — neither uses the boxes.
    timeWrap.hidden = f === "manual" || f === "custom";
    daysWrap.hidden = f !== "week";     // weekly → pick weekdays
    domsWrap.hidden = f !== "month";    // monthly → pick days of the month
  };
  const checked = (wrap) => [...wrap.querySelectorAll("input:checked")].map((c) => c.value);
  const buildCron = () => {
    if (freq.value === "custom") return input.value; // raw cron is the editor
    if (freq.value === "manual") return "";
    const [h, m] = (time.value || "02:00").split(":");
    const hh = +h || 0, mm = +m || 0;
    if (freq.value === "week") {
      const days = checked(daysWrap).map((v) => CRON_DOWS[+v].toLowerCase());
      return `${mm} ${hh} * * ${days.length ? days.join(",") : "*"}`;
    }
    if (freq.value === "month") {
      const dom = checked(domsWrap);
      return `${mm} ${hh} ${dom.length ? dom.join(",") : "1"} * *`;
    }
    return `${mm} ${hh} * * *`;
  };
  const fromBuilder = () => { input.value = buildCron(); update(); };

  // Load the current cron into the builder. A schedule the picker can't
  // faithfully represent selects "custom": the boxes hide and the raw cron
  // field is the editor (never silently rewritten).
  const toCustom = () => { freq.value = "custom"; syncRows(); return false; };
  const loadBuilder = () => {
    const raw = input.value.trim();
    if (!raw) { if (hasManual) { freq.value = "manual"; syncRows(); return true; } return false; }
    let c; try { c = parseCron(raw); } catch { return toCustom(); }
    if (!pickerShape(c)) return toCustom();
    time.value = `${pad([...c.hour][0])}:${pad([...c.minute][0])}`;
    if (!c.domStar) {
      freq.value = "month";
      domsWrap.querySelectorAll("input").forEach((cb) => { cb.checked = c.dom.has(+cb.value); });
    } else if (!c.dowStar) {
      freq.value = "week";
      daysWrap.querySelectorAll("input").forEach((cb) => { cb.checked = c.dow.has(+cb.value); });
    } else {
      freq.value = "day";
    }
    syncRows();
    return true;
  };

  freq.addEventListener("change", () => { syncRows(); fromBuilder(); });
  time.addEventListener("input", fromBuilder);
  daysWrap.addEventListener("change", fromBuilder);
  domsWrap.addEventListener("change", fromBuilder);

  // Populate the picker from the current cron ("custom" if not representable),
  // then render the preview + custom-cron note.
  loadBuilder();
  update();

  const help = q(`[data-help="${id}"]`);
  const pop = q(`#${id}-help`);
  help.addEventListener("click", () => {
    pop.hidden = !pop.hidden;
    help.setAttribute("aria-expanded", String(!pop.hidden));
  });
}

const CRON_FIELDS_HELP = `
  <code>minute hour day-of-month month day-of-week</code> — five cron fields, evaluated in <b>UTC</b>.<br>
  <code>*</code> any · <code>a-b</code> range · <code>a,b</code> list · <code>*/n</code> every n ·
  names ok for month (<code>jan</code>…) and weekday (<code>sun</code>…).`;

const SCHEDULE_HELP = `${CRON_FIELDS_HELP}<br><br>
  When the automatic backup fires. All fields must match (AND). Examples:
  <code>0 2 * * *</code> daily 02:00 · <code>30 1 * * sun</code> Sundays 01:30 ·
  <code>0 */6 * * *</code> every 6 h.<br><br>
  Restrict day-of-month <i>or</i> day-of-week, never both (server rejects it). Prefer weekday
  <i>names</i>: numeric weekdays mean different days in cron (0=Sun) and APScheduler (0=Mon).
  Empty = manual backups only.`;

const ROTATION_HELP = `${CRON_FIELDS_HELP}<br><br>
  Not a job trigger: it defines <b>period boundaries</b> for organizing backups. The first backup
  after a boundary starts a new rotation folder with a fresh full-backup chain; retention with
  unit <code>rotations</code> keeps the newest N periods. Example: <code>0 0 1 * *</code> =
  monthly periods.`;

/* Simple modal; returns the backdrop node. `render` fills the .modal div. */
function openModal(title, bodyHtml) {
  const backdrop = document.createElement("div");
  backdrop.className = "modal-backdrop";
  backdrop.innerHTML = `<div class="modal"><h3>${esc(title)}</h3><div class="modal-body">${bodyHtml}</div></div>`;
  backdrop.addEventListener("click", (e) => { if (e.target === backdrop) backdrop.remove(); });
  $("#modal-root").appendChild(backdrop);
  return backdrop;
}

/* Standard modal-form wiring: [data-cancel] closes; [data-go] runs `go`, and a
 * thrown error lands in the modal's last .form-error (the submit slot) — or a
 * toast when the modal has none. Validation inside `go` should throw. */
function wireForm(backdrop, go) {
  const cancel = $("[data-cancel]", backdrop);
  if (cancel) cancel.onclick = () => backdrop.remove();
  const btn = $("[data-go]", backdrop);
  if (btn && go) btn.onclick = async () => {
    const errs = backdrop.querySelectorAll(".form-error");
    const err = errs.length ? errs[errs.length - 1] : null;
    if (err) err.textContent = "";
    try { await go(); }
    catch (e) { if (err) err.textContent = e.message; else toast(e.message, "error"); }
  };
  return backdrop;
}

/* Enable [data-go] only once the typed confirmation matches `expected`. */
function wireTypedConfirm(backdrop, inputSel, expected) {
  const input = $(inputSel, backdrop);
  const go = $("[data-go]", backdrop);
  input.addEventListener("input", () => { go.disabled = input.value.trim() !== expected; });
}

/* Auto-scrolling log panel (job + mount views). `appendLine` adds a line,
 * sticking to the bottom when already there. `showProgress` renders tqdm-style
 * bars that redraw in place — one persistent line per bar, keyed by the text
 * before the percentage (so a 2-disk backup gets one line per disk, and the
 * varying whitespace before "  3%" vs "100%" doesn't spawn new lines). */
function logView(node) {
  const nearBottom = () => node.scrollTop + node.clientHeight >= node.scrollHeight - 30;
  const progressNodes = new Map();
  return {
    appendLine(text, cls = "") {
      const atBottom = nearBottom();
      const div = document.createElement("div");
      if (cls) div.className = cls;
      div.textContent = text;
      node.appendChild(div);
      if (atBottom) node.scrollTop = node.scrollHeight;
    },
    showProgress(text) {
      const atBottom = nearBottom();
      const label = text.replace(/\s*\d{1,3}%.*$/, "");
      let line = progressNodes.get(label);
      if (!line) {
        line = document.createElement("div");
        line.className = "progress-line";
        node.appendChild(line);
        progressNodes.set(label, line);
      }
      line.textContent = text;
      if (atBottom) node.scrollTop = node.scrollHeight;
    },
  };
}

/* ---------------- global live events (SSE) ---------------- */

const liveListeners = new Set(); // callbacks fed every /events message
let recentEvents = [];           // last 50, for the dashboard feed
let eventSource = null;          // the current server's global stream
// Charts currently mounted on the page, each {draw, live}. `live` charts redraw
// on a short timer (activity views); all charts redraw on any live event.
// Reset on navigation (see route()); charts register via ncChart().
const liveCharts = [];

function connectEvents() {
  disconnectEvents();
  const source = new EventSource(`${serverBase()}/api/v1/jobs/stream`);
  eventSource = source;
  source.onopen = () => setConn(true);
  source.onerror = () => setConn(false); // EventSource auto-reconnects
  source.onmessage = (msg) => {
    let event;
    try { event = JSON.parse(msg.data); } catch { return; }
    recentEvents.unshift({ at: new Date(), ...event });
    recentEvents.length = Math.min(recentEvents.length, 50);
    for (const cb of liveListeners) cb(event);
  };
}

/* Tear down the current stream + its buffer (on logout / server switch). */
function disconnectEvents() {
  if (eventSource) { eventSource.close(); eventSource = null; }
  recentEvents = [];
}

function setConn(ok) {
  $("#conn-dot").className = `dot ${ok ? "dot-ok" : "dot-err"}`;
  $("#conn-text").textContent = ok ? "event stream live" : "disconnected";
}

/* Live metrics push (SSE /metrics/stream): live charts redraw when a fresh
 * sample actually lands, at the server's own sampling cadence, instead of a
 * blind poll. Events carry a type (host / host_detail / resource); a chart
 * registered with a matching `kind` redraws on just that type, an unkinded
 * live chart on any. A burst coalesces into one redraw. While the stream is
 * down (metrics disabled, old server), a slow fallback timer takes over. */
let metricsSource = null;
let metricsStreamUp = false;
const pendingRedraws = new Set();
let redrawTimer = null;

function scheduleLiveRedraw(kind) {
  pendingRedraws.add(kind);
  if (redrawTimer) return;
  redrawTimer = setTimeout(() => {
    redrawTimer = null;
    const kinds = new Set(pendingRedraws);
    pendingRedraws.clear();
    for (const c of liveCharts) {
      if (!c.live || (c.kind && !kinds.has(c.kind))) continue;
      try { c.draw(); } catch { /* ignore */ }
    }
  }, 250);
}

function connectMetricsStream() {
  disconnectMetricsStream();
  const source = new EventSource(`${serverBase()}/api/v1/metrics/stream`);
  metricsSource = source;
  source.onopen = () => { metricsStreamUp = true; };
  source.onerror = () => { metricsStreamUp = false; }; // auto-reconnects
  source.onmessage = (msg) => {
    let event;
    try { event = JSON.parse(msg.data); } catch { return; }
    metricsStreamUp = true;
    scheduleLiveRedraw(event.type);
  };
}

function disconnectMetricsStream() {
  if (metricsSource) { metricsSource.close(); metricsSource = null; }
  metricsStreamUp = false;
}

/* ---------------- aggregate fleet events (SSE) ----------------
 * In all-scope, the cross-server Jobs/Audit pages update live from every server
 * via the gateway's broker-fed /fleet/{jobs,audit}/stream. Opened per page (see
 * renderJobs/renderAudit) and closed on navigation via onCleanup. Each frame is
 * {server_id, job|row}. */
function openFleetStream(path, onEvent) {
  const src = new EventSource(`/fleet${path}`);
  src.onmessage = (msg) => {
    let ev;
    try { ev = JSON.parse(msg.data); } catch { return; }
    onEvent(ev);
  };
  return () => { try { src.close(); } catch { /* ignore */ } };
}

// Fallback poll, active only while the metrics stream is down; every chart
// also redraws on any job lifecycle event (a backup finishing changes usage).
setInterval(() => {
  if (metricsStreamUp) return;
  for (const c of liveCharts) if (c.live) { try { c.draw(); } catch { /* ignore */ } }
}, 15000);
liveListeners.add(() => {
  for (const c of liveCharts) { try { c.draw(); } catch { /* ignore */ } }
});

// Advance running-job elapsed times once a second. SSE already pushes status
// changes; this only re-renders the duration text of rows/records still running
// (marked with data-elapsed-start), so a running job's timer ticks live. A no-op
// when none are on screen; the marker is dropped on the finish re-render.
setInterval(() => {
  for (const el of document.querySelectorAll("[data-elapsed-start]")) {
    el.textContent = fmtDuration(el.dataset.elapsedStart, null);
  }
}, 1000);

/* ---------------- routing ---------------- */

let viewCleanups = [];
function onCleanup(fn) { viewCleanups.push(fn); }

const routes = {
  dashboard: renderDashboard,
  servers: renderServers,
  clusters: renderClusters,
  vms: renderVms,
  repositories: renderRepositories,
  jobs: renderJobs,
  schedules: renderSchedules,
  metrics: renderMetrics,
  config: renderConfig,
  audit: renderAudit,
};

/* Sidebar nav, grouped. Each item maps to a route above; `route()` toggles the
 * active state by `data-view`. The Audit item is hidden per-server when the
 * caller lacks audit.read (updateAuditNav). */
const NAV = [
  { group: "Home", items: [{ id: "dashboard", icon: "◧", label: "Dashboard" }] },
  { group: "Infrastructure", items: [
    { id: "servers", icon: "▤", label: "Backup servers" },
    { id: "repositories", icon: "◔", label: "Repositories" },
    { id: "metrics", icon: "◠", label: "Metrics" },
  ] },
  { group: "Inventory", items: [
    { id: "clusters", icon: "⬡", label: "Clusters" },
    { id: "vms", icon: "▣", label: "VMs" },
  ] },
  { group: "Jobs", items: [
    { id: "jobs", icon: "≡", label: "Jobs" },
    { id: "schedules", icon: "◷", label: "Scheduled" },
  ] },
  { group: "Audit", items: [{ id: "audit", icon: "☰", label: "Audit" }] },
];

function renderNav() {
  const active = location.hash.replace(/^#\//, "").split("/")[0] || "dashboard";
  $("#nav").innerHTML = NAV.map((g) => {
    const items = g.items.map((it) =>
      `<a href="#/${it.id}" class="nav-item ${it.id === active ? "active" : ""}" data-view="${it.id}">
        <span class="nav-icon">${it.icon}</span> ${esc(it.label)}</a>`).join("");
    return `<div class="nav-group"><div class="nav-group-label">${esc(g.group)}</div>${items}</div>`;
  }).join("");
  updateAuditNav();
}

/* GET from a specific backup server (not necessarily the selected one) — used
 * by the Servers overview and cross-server fan-out. */
function apiServer(serverId, path) {
  return apiOn(serverId, path);
}

async function route() {
  for (const fn of viewCleanups.splice(0)) { try { fn(); } catch { /* ignore */ } }
  liveCharts.length = 0;  // drop the previous page's chart handles
  disposeCharts(true);    // tear down ECharts instances before wiping #main
  const [view = "dashboard", arg, arg2] = location.hash.replace(/^#\//, "").split("/");
  document.querySelectorAll(".nav-item").forEach((n) =>
    n.classList.toggle("active", n.dataset.view === view));
  main.innerHTML = `<p class="muted">Loading…</p>`;
  try {
    if (view === "vms" && arg) await renderVmDetail(decodeURIComponent(arg));
    else if (view === "servers" && arg) await renderServerDetail(decodeURIComponent(arg));
    else if (view === "repositories" && arg) await renderRepositoryDetail(decodeURIComponent(arg));
    else if (view === "jobs" && arg) await renderJobDetail(decodeURIComponent(arg));
    else if (view === "mounts" && arg && arg2) {
      // A mount is a job now: keep the old deep link working by redirecting to
      // the job page (the mount id is the job id).
      location.hash = `#/jobs/${encodeURIComponent(arg2)}`;
      return;
    } else await (routes[view] || renderDashboard)();
  } catch (err) {
    main.innerHTML = `<h1>Error</h1><div class="panel">${esc(err.message)}</div>`;
  }
}

window.addEventListener("hashchange", route);

/* ---------------- shared data ---------------- */

async function fetchAllVms() {
  const clusters = (await api("/clusters")).clusters || [];
  const vms = [];
  for (const cluster of clusters) {
    for (const vm of cluster.vms || []) vms.push({ cluster: cluster.name, ...vm });
  }
  indexVmNames(vms);
  return { clusters, vms };
}

/* Best-effort uuid -> current VM name, for labelling the jobs list (jobs carry
 * only the uuid). Populated whenever VMs are fetched; a renamed/removed VM's
 * label lags until the next fetch, which is fine for a display hint. */
let vmNames = {};
function indexVmNames(vms) {
  for (const vm of vms || []) if (vm.name) vmNames[vm.uuid] = vm.name;
}
/* Seed vmNames from the fleet cache (uuid→name across all servers) so
 * cross-server views resolve names instead of raw UUIDs. Best-effort. */
async function loadFleetVmNames() {
  try {
    const data = await fleet("/vms");
    for (const v of data.vms || []) if (v.uuid && v.name) vmNames[v.uuid] = v.name;
  } catch { /* names are best-effort */ }
}

/* Open a job's detail on its owning server (from an all-servers list): repoint
 * the active server (scope stays "__all__") so the per-server job-detail view
 * fetches the right backend, then navigate. */
window.openJob = (server, id) => {
  focusServer(server);
  location.hash = `#/jobs/${encodeURIComponent(id)}`;
};

async function loadVmNames() {
  try { await fetchAllVms(); } catch { /* keep last-known names on error */ }
  // Also seed from the repository read-model: it unions configured VMs and
  // orphans (names from meta.json) across every repository, so historical jobs,
  // mounts, and orphaned backups resolve a name instead of a raw uuid. A null
  // orphan name never overwrites a good config name (indexVmNames skips nulls).
  try {
    const buckets = (await api("/repositories?vms=true")).repositories || [];
    for (const b of buckets || []) indexVmNames(b.vms || []);
  } catch { /* keep last-known names on error */ }
}

/* The standard VM identity cell used across every table: the name over the
 * uuid, or just the uuid when the name isn't known (e.g. an orphan). Keeps a
 * single consistent format everywhere a VM is shown. */
function vmCell(name, uuid) {
  const u = `<span class="mono small muted">${esc(uuid || "")}</span>`;
  return name ? `${esc(name)}<br>${u}` : `<span class="mono small">${esc(uuid || "—")}</span>`;
}

/* ---------------- dashboard ---------------- */

async function renderDashboard() {
  if (isAllScope()) return renderDashboardAll();
  const [status, repos, jobs] = await Promise.all([
    api("/status"),
    api("/repositories").then((d) => d.repositories || []).catch(() => null),
    api("/jobs?limit=10").then((d) => d.jobs || []).catch(() => []),
    loadVmNames(),  // so the recent-jobs table can label VMs by name
  ]);

  const nextRuns = Object.entries(status.scheduler?.next_runs || {});
  // Aggregate volume usage across every repository (each reports its volume).
  const storage = repos?.length ? sumRepoBytes(repos) : null;
  const usedPct = storage && storage.total ? Math.round((storage.used / storage.total) * 100) : null;
  const barClass = usageClass(usedPct);

  main.innerHTML = `
    <div class="pagehead"><h1>Dashboard</h1><div class="sub">Health of the selected backup server</div></div>
    ${serverCtxHtml()}
    <div class="cards">
      <div class="card">
        <div class="card-label">Service</div>
        <div class="card-value">${esc(status.service)} <span class="muted small">v${esc(status.version)}</span></div>
        <div class="card-sub mono">${esc(status.config_file || "no config file")}</div>
      </div>
      <div class="card">
        <div class="card-label">Scheduler</div>
        <div class="card-value">${status.scheduler?.running ? "running" : "stopped"}</div>
        <div class="card-sub">${nextRuns.length} scheduled VM${nextRuns.length === 1 ? "" : "s"}</div>
      </div>
      <div class="card">
        <div class="card-label">CPU</div>
        <div class="gauge-wrap" id="g-cpu">${svgGauge(0)}</div>
      </div>
      <div class="card">
        <div class="card-label">Memory</div>
        <div class="gauge-wrap" id="g-mem">${svgGauge(0)}</div>
      </div>
      <div class="card">
        <div class="card-label">Repository</div>
        <div class="card-value" id="repo-pct">${usedPct != null ? `${usedPct}% used` : "—"}</div>
        <div class="bar" style="width:180px"><div class="bar-fill ${barClass}" id="repo-bar" style="width:${usedPct || 0}%"></div></div>
        <div class="card-sub" id="repo-free">${storage ? `${fmtBytes(storage.free)} free of ${fmtBytes(storage.total)}` : "backup dir not configured"}</div>
        <div class="card-sub muted small">across all repositories</div>
      </div>
      <div class="card">
        <div class="card-label">Backup success</div>
        <div class="card-value" id="dash-success">—</div>
        <div class="card-sub" id="dash-success-sub">recent runs per VM</div>
      </div>
      <div class="card">
        <div class="card-label">Days until full</div>
        <div class="card-value" id="dash-days-full">—</div>
        <div class="card-sub" id="dash-growth">from the recent growth trend</div>
      </div>
      <div class="card">
        <div class="card-label">Notifications</div>
        <div class="card-value">${status.notifications?.enabled ? "enabled" : "off"}</div>
        <div class="card-sub">alerts on failed backups</div>
      </div>
    </div>

    <div class="panel">
      <div class="metric-head"><h3>Trends</h3></div>
      <div class="chart-grid" id="dash-metrics"></div>
    </div>

    <div class="dash-grid">
      <div class="panel">
        <h3>Recent jobs</h3><div class="panel-sub">latest 10</div>
        <div class="table-wrap" id="recent-jobs">${jobsTable(jobs.slice(0, 10))}</div>
      </div>
      <div class="panel">
        <h3>Next scheduled runs</h3><div class="panel-sub">top 10</div>
        <div class="table-wrap">${nextRuns.length ? `<table><thead><tr><th>VM</th><th>Next run</th></tr></thead><tbody>${nextRuns.slice(0, 10).map(([uuid, at]) => `<tr class="clickable" onclick="location.hash='#/vms/${esc(uuid)}'">
            <td>${vmCell(vmNames[uuid], uuid)}</td><td class="small">${fmtTime(at)}</td></tr>`).join("")
      }</tbody></table>` : `<div class="empty">no scheduled VMs</div>`}</div>
      </div>
      <div class="panel">
        <h3>Live events</h3>
        <div class="feed" id="event-feed">${recentEvents.slice(0, 10).map(feedItem).join("") || `<div class="empty">waiting for events…</div>`}</div>
      </div>
    </div>`;

  const listener = () => {
    const feed = $("#event-feed");
    if (feed) feed.innerHTML = recentEvents.slice(0, 10).map(feedItem).join("");
    refreshRecentJobs();
  };
  liveListeners.add(listener);
  onCleanup(() => liveListeners.delete(listener));

  loadDashboardTrends(repos);

  // CPU/memory gauges + repository totals refresh every fast interval.
  loadDashboardStats();
  liveCharts.push({ draw: loadDashboardStats, live: true, kind: "host" });
  loadDashboardHealth(repos);

  async function refreshRecentJobs() {
    const fresh = await api("/jobs?limit=10").then((d) => d.jobs || []).catch(() => null);
    const panel = $("#recent-jobs");
    if (fresh && panel) panel.innerHTML = jobsTable(fresh.slice(0, 10));
    loadDashboardHealth(repos);  // a finished job moves the success tile
  }
}

/* Soonest upcoming run across a schedules payload: min of recurring `next_run`
 * and pending one-off `run_at`. Returns an ISO string or null. */
function soonestScheduledRun(sched) {
  const times = [
    ...(sched.recurring || []).map((r) => r.next_run),
    ...(sched.oneoff || []).filter((o) => o.status !== "cancelled").map((o) => o.run_at),
  ].filter(Boolean).filter((t) => Date.parse(t) >= Date.now());
  return times.length ? times.sort()[0] : null;
}

/* All-servers Dashboard: a fleet-wide health overview from the gateway's
 * /fleet/* cache. Per-server host gauges / service / notifications cards have no
 * meaningful fleet scalar, so they're replaced by fleet KPIs (server liveness,
 * VM protection). Recent jobs + live events collapse into one live-updating
 * activity list. */
async function renderDashboardAll() {
  const RECENT = 12;
  const monthAgo = new Date(Date.now() - 2592000 * 1000).toISOString();
  const [servers, vms, sched, jobsData, success, fleetRepos] = await Promise.all([
    fleet("/servers").then((d) => d.servers || []).catch(() => []),
    fleet("/vms").catch(() => ({ vms: [], as_of: {} })),
    fleet("/schedules").catch(() => ({ recurring: [], oneoff: [], as_of: {} })),
    fleet(`/jobs?limit=${RECENT}`).catch(() => ({ jobs: [], as_of: {} })),
    fleet(`/metrics/success?since=${encodeURIComponent(monthAgo)}`).then((d) => d.samples || []).catch(() => []),
    fleet(`/metrics/repositories?since=${encodeURIComponent(monthAgo)}`).then((d) => d.repos || []).catch(() => []),
    loadFleetVmNames(),  // resolve cross-server VM names for job/schedule rows
  ]);

  // --- Servers card: reachable vs stale/unreachable ---
  const total = servers.length;
  // A server is "stale" if ingest never reconciled it, or its last reconcile
  // errored — the same signal the connected/cached badge uses.
  const stale = servers.filter((s) => !s.reconciled_at || s.reconcile_ok === false).length;
  const up = total - stale;
  const srvClass = stale ? (up === 0 ? "status-err" : "status-warn") : "";

  // --- VMs protected vs at-risk ---
  const vmRows = vms.vms || [];
  const atRisk = vmRows.filter((v) =>
    !v.last_backup_at || v.last_backup_status === "failed" || v.last_backup_status === "interrupted").length;
  const protectedN = vmRows.length - atRisk;
  const riskClass = atRisk ? "status-warn" : "";

  // --- Fleet storage + days-until-full (from the per-server repo snapshots) ---
  const stor = sumRepoBytes(fleetRepos, (r) => r.latest);
  const storPct = stor.total ? Math.round((100 * stor.used) / stor.total) : null;
  const daysList = fleetRepos.map((r) => r.days_until_full).filter((d) => d != null);
  const soonestFull = daysList.length ? Math.round(Math.min(...daysList)) : null;
  const fullClass = soonestFull != null ? (soonestFull < 30 ? "status-err" : soonestFull < 90 ? "status-warn" : "") : "";

  // --- Fleet backup success over the recent window ---
  const okSum = success.reduce((a, s) => a + (s.succeeded || 0), 0);
  const totSum = success.reduce((a, s) => a + (s.total || 0), 0);
  const successPct = totSum ? Math.round((100 * okSum) / totSum) : null;
  const successClass = totSum && okSum < totSum ? (okSum / totSum < 0.9 ? "status-err" : "status-warn") : "";

  // --- Scheduled VMs + soonest run ---
  const scheduledN = (sched.recurring || []).length;
  const soonestRun = soonestScheduledRun(sched);

  main.innerHTML = `
    <div class="pagehead"><h1>Dashboard</h1><div class="sub">Health across all backup servers</div></div>
    ${scopeContextHtml(jobsData.as_of || vms.as_of)}
    <div class="cards">
      <div class="card">
        <div class="card-label">Servers</div>
        <div class="card-value ${srvClass}">${up}<span class="muted small"> / ${total}</span></div>
        <div class="card-sub">${stale ? `${stale} stale or unreachable` : "all reconciling"}</div>
      </div>
      <div class="card">
        <div class="card-label">VMs protected</div>
        <div class="card-value ${riskClass}">${protectedN}<span class="muted small"> / ${vmRows.length}</span></div>
        <div class="card-sub">${atRisk ? `${atRisk} at risk` : "all have a recent backup"}</div>
      </div>
      <div class="card">
        <div class="card-label">Fleet storage</div>
        <div class="card-value">${storPct != null ? `${storPct}% used` : "—"}</div>
        <div class="bar" style="width:180px"><div class="bar-fill ${usageClass(storPct)}" style="width:${storPct || 0}%"></div></div>
        <div class="card-sub">${stor.total ? `${fmtBytes(stor.free)} free of ${fmtBytes(stor.total)}` : "no repositories reporting"}</div>
      </div>
      <div class="card">
        <div class="card-label">Days until full</div>
        <div class="card-value ${fullClass}">${soonestFull != null ? soonestFull : "∞"}</div>
        <div class="card-sub">soonest across the fleet</div>
      </div>
      <div class="card">
        <div class="card-label">Backup success</div>
        <div class="card-value ${successClass}">${successPct != null ? `${successPct}%` : "—"}</div>
        <div class="card-sub">${totSum ? `${okSum}/${totSum} recent backups` : "no backups recorded yet"}</div>
      </div>
      <div class="card">
        <div class="card-label">Scheduled</div>
        <div class="card-value">${scheduledN}<span class="muted small"> VM${scheduledN === 1 ? "" : "s"}</span></div>
        <div class="card-sub">${soonestRun ? `next run ${fmtTime(soonestRun)}` : "no upcoming runs"}</div>
      </div>
    </div>

    <div class="panel">
      <div class="metric-head"><h3>Trends</h3></div>
      <div class="chart-grid" id="dash-metrics"></div>
    </div>

    <div class="dash-grid">
      <div class="panel">
        <h3>Recent activity</h3><div class="panel-sub">latest ${RECENT} jobs across all servers · live</div>
        <div class="table-wrap" id="recent-jobs"></div>
      </div>
      <div class="panel">
        <h3>Next scheduled runs</h3><div class="panel-sub">soonest 10 across all servers</div>
        <div class="table-wrap" id="next-runs"></div>
      </div>
    </div>`;

  // Trends: per-server success-rate + backup-duration overlays (all-scope
  // branch of the shared loader), kept live by the fleet metrics relay.
  loadDashboardTrends();
  onCleanup(connectFleetMetricsStream());

  // Next scheduled runs: recurring next_run + pending one-off run_at, soonest 10.
  const upcoming = [
    ...(sched.recurring || []).map((r) => ({ server_id: r.server_id, uuid: r.uuid, at: r.next_run })),
    ...(sched.oneoff || []).filter((o) => o.status !== "cancelled")
      .map((o) => ({ server_id: o.server_id, uuid: o.uuid, at: o.run_at })),
  ].filter((r) => r.at && Date.parse(r.at) >= Date.now()).sort((a, b) => a.at.localeCompare(b.at)).slice(0, 10);
  const nextEl = $("#next-runs");
  if (nextEl) {
    nextEl.innerHTML = upcoming.length
      ? `<table><thead><tr><th>Server</th><th>VM</th><th>Next run</th></tr></thead><tbody>${upcoming.map((r) => `
          <tr class="clickable" onclick="openVm('${esc(r.server_id)}','${esc(r.uuid)}')">
            <td class="small">${srvChip(r.server_id)}</td>
            <td>${vmCell(vmNames[r.uuid], r.uuid)}</td>
            <td class="small">${fmtTime(r.at)}</td></tr>`).join("")}</tbody></table>`
      : `<div class="empty">no upcoming runs</div>`;
  }

  // Recent activity: one live-updating list fed by the fleet job stream —
  // deltas upsert in place by (server, id), newest-first, trimmed to RECENT.
  let rows = jobsData.jobs || [];
  const paintRows = () => {
    const panel = $("#recent-jobs");
    if (panel) panel.innerHTML = jobsTable(rows, { showServer: true });
  };
  const drawRows = debounce(paintRows, 200);
  paintRows();
  onCleanup(openFleetStream("/jobs/stream", (ev) => {
    if (!ev.job?.id) return;
    if (ev.job.uuid && ev.job.name) vmNames[ev.job.uuid] = ev.job.name;
    const j = { ...ev.job, server_id: ev.server_id };
    const i = rows.findIndex((r) => r.server_id === j.server_id && r.id === j.id);
    if (i >= 0) rows[i] = { ...rows[i], ...j };
    else {
      rows.unshift(j);
      rows.sort((a, b) => (b.created_at || "").localeCompare(a.created_at || ""));
      if (rows.length > RECENT) rows.length = RECENT;
    }
    drawRows();
  }));
}

/* Backup-success + capacity-forecast tiles (silent when metrics are off). */
async function loadDashboardHealth(repos) {
  const successEl = document.getElementById("dash-success");
  if (!successEl) return;
  try {
    const { rates, counts } = await api("/metrics/success");
    const total = (rates || []).reduce((a, r) => a + (r.total || 0), 0);
    const ok = (rates || []).reduce((a, r) => a + (r.succeeded || 0), 0);
    successEl.textContent = total ? `${Math.round((100 * ok) / total)}%` : "—";
    successEl.className = `card-value ${total && ok < total ? (ok / total < 0.9 ? "status-err" : "status-warn") : ""}`;
    const failed = (counts || [])
      .filter((c) => c.kind === "backup" && (c.status === "failed" || c.status === "interrupted"))
      .reduce((a, c) => a + c.count, 0);
    const sub = document.getElementById("dash-success-sub");
    if (sub) sub.textContent = total
      ? `${ok}/${total} recent runs · ${failed} failed all-time`
      : "no backups recorded yet";
  } catch { /* metrics disabled */ }
  try {
    const fcs = ((await cachedApi("/metrics/repositories/forecast").catch(() => null))?.forecasts) || [];
    const days = fcs.filter((f) => f && f.days_until_full != null).map((f) => f.days_until_full);
    const el = document.getElementById("dash-days-full");
    if (el) {
      el.textContent = days.length ? `${Math.round(Math.min(...days))} days` : "∞";
      el.className = `card-value ${days.length && Math.min(...days) < 30 ? "status-err" : days.length && Math.min(...days) < 90 ? "status-warn" : ""}`;
    }
    const growth = fcs.filter(Boolean).reduce((a, f) => a + (f.growth_bytes_per_day || 0), 0);
    const growthEl = document.getElementById("dash-growth");
    if (growthEl && fcs.some((f) => f && f.growth_bytes_per_day != null)) {
      growthEl.textContent = `${fmtBytes(Math.max(0, growth))}/day growth`;
    }
  } catch { /* ignore */ }
}

function feedItem(event) {
  const job = event.job || {};
  return `<div class="feed-item">
    <span class="feed-time">${event.at ? event.at.toLocaleTimeString(undefined, { hour12: false }) : ""}</span>
    <span>${esc(event.type)} — ${esc(job.kind || "")} <a href="#/jobs/${esc(job.id)}" class="mono">${esc((job.id || "").slice(0, 8))}</a>
    ${pill(job.status || "?")} <span class="muted mono small">${esc(job.uuid || "")}</span></span>
  </div>`;
}

/* ---------------- metrics chart loaders ---------------- */
/* Each fills a placeholder after its page renders; a metrics failure (or metrics
 * disabled → 503) just leaves an empty note, never breaking the page. */

/* Compact category label for per-backup bars: "MM-DD HH:MM · level". */
function backupBarLabel(iso, level) {
  const d = new Date(iso);
  const p = (n) => String(n).padStart(2, "0");
  const when = `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  return level ? `${when} · ${level}` : when;
}

function loadVmCharts(uuid) {
  const el = document.getElementById("vm-metrics");
  if (!el) return;
  el.innerHTML = "";
  // backup summaries only (exclude verify rows) for the per-backup charts.
  const backupsUrl = (since) =>
    `/metrics/backups?uuid=${encodeURIComponent(uuid)}&kind=backup${sinceQ(since, "&")}`;

  // Time-series: storage + throughput.
  ncChart(el, async (since) => {
    const d = await cachedApi(`/metrics/repositories/vms?uuid=${encodeURIComponent(uuid)}${sinceQ(since, "&")}`);
    return [{ label: "used", points: (d.samples || []).map((s) => ({ x: Date.parse(s.ts), y: s.used_bytes })) }];
  }, {
    title: "Storage over time", defaultRange: 604800, fmtY: fmtBytes, connectGaps: true,
    live: true, kind: "repository"
  });
  ncChart(el, async (since) => {
    const d = await cachedApi(backupsUrl(since));
    return [{ label: "avg write", points: (d.samples || []).map((s) => ({ x: Date.parse(s.ts), y: s.avg_disk_write_bps || 0 })) }];
  }, {
    title: `Disk throughput <span class="muted small">(avg write / backup)</span>`,
    defaultRange: 604800, fmtY: fmtRate, zeroFill: true, live: true, kind: "summary"
  });
  ncChart(el, async (since) => {
    const d = await cachedApi(backupsUrl(since));
    return [{ label: "avg net", points: (d.samples || []).map((s) => ({ x: Date.parse(s.ts), y: s.avg_net_bps || 0 })) }];
  }, {
    title: `Network throughput <span class="muted small">(avg / backup)</span>`,
    defaultRange: 604800, fmtY: fmtRate, zeroFill: true, live: true, kind: "summary"
  });

  // Per-backup bars (one bar per backup, newest right).
  ncChart(el, async (since) => {
    const d = await cachedApi(`/metrics/repositories/vms?uuid=${encodeURIComponent(uuid)}${sinceQ(since, "&")}`);
    // Usage samples are recorded whenever used_bytes changes (several times
    // during one backup); keep a bar only when the charted counts change.
    const rows = [];
    for (const s of d.samples || []) {
      if (s.points == null && s.chains == null) continue;
      const prev = rows[rows.length - 1];
      if (prev && prev.points === s.points && prev.chains === s.chains) continue;
      rows.push(s);
    }
    return {
      categories: rows.map((s) => ({ label: backupBarLabel(s.ts) })),
      series: [
        { label: "restore points", data: rows.map((s) => s.points ?? null) },
        { label: "chains", color: C_TERRA, data: rows.map((s) => s.chains ?? null) },
      ],
    };
  }, {
    type: "groupedBar", title: "Restore points & chains", defaultRange: 2592000,
    fmtY: (v) => String(Math.round(v)), live: true, kind: "repository"
  });
  ncChart(el, async (since) => {
    const d = await cachedApi(backupsUrl(since));
    const rows = (d.samples || []).filter((s) => s.duration_seconds != null);
    return {
      categories: rows.map((s) => ({ label: backupBarLabel(s.ts, s.level) })),
      series: [{ label: "duration", data: rows.map((s) => s.duration_seconds) }],
    };
  }, {
    type: "bar", title: `Duration <span class="muted small">(per backup)</span>`,
    defaultRange: 2592000, fmtY: fmtSecs, live: true, kind: "summary"
  });
  ncChart(el, async (since) => {
    // All kinds: a backup's inline verify phase and standalone (manual) verify
    // jobs both carry verify_seconds; older verify rows fall back to duration.
    const d = await cachedApi(`/metrics/backups?uuid=${encodeURIComponent(uuid)}${sinceQ(since, "&")}`);
    const rows = (d.samples || [])
      .map((s) => ({ ...s, verify: s.verify_seconds ?? (s.kind === "verify" ? s.duration_seconds : null) }))
      .filter((s) => s.verify != null);
    return {
      categories: rows.map((s) => ({ label: backupBarLabel(s.ts, s.kind === "verify" ? "manual" : s.level) })),
      series: [{ label: "verify", color: C_GOLD, data: rows.map((s) => s.verify) }],
    };
  }, {
    type: "bar", title: `Verify duration <span class="muted small">(per run)</span>`,
    defaultRange: 2592000, fmtY: fmtSecs, live: true, kind: "summary"
  });
  ncChart(el, async (since) => {
    const d = await cachedApi(backupsUrl(since));
    const rows = (d.samples || []).filter((s) => s.compression_ratio != null);
    return {
      categories: rows.map((s) => ({ label: backupBarLabel(s.ts, s.level) })),
      series: [{ label: "compression", color: C_GREEN, data: rows.map((s) => s.compression_ratio) }],
    };
  }, {
    type: "bar", title: `Compression <span class="muted small">(per backup)</span>`,
    defaultRange: 2592000, fmtY: (v) => `${v.toFixed(2)}×`, live: true, kind: "summary"
  });
}

/* Age-based coloring for "last backup/verify" values: stale = attention. */
function ageClass(iso) {
  if (!iso) return "";
  const days = (Date.now() - Date.parse(iso)) / 86400000;
  return days > 2 ? "status-err" : days > 1 ? "status-warn" : "";
}

/* VM-page health header: last backup/verify, success rate, compression —
 * one read-model call, no filesystem walk. Silent when metrics are off. */
async function loadVmHealth(uuid) {
  const r = await cachedApi(`/metrics/vms?uuid=${encodeURIComponent(uuid)}`).catch(() => null);
  const d = r?.vms?.[0];
  if (!d) return;
  const s = d.state || {};
  const backupEl = document.getElementById("vm-last-backup");
  if (backupEl && s.last_backup_at) {
    backupEl.className = ageClass(s.last_backup_at);
    backupEl.innerHTML = `${pill(s.last_backup_status || "?")} ${fmtTime(s.last_backup_at)}
      <span class="muted small">${esc(s.last_backup_level || "")}</span>`;
  }
  const verifyEl = document.getElementById("vm-last-verify");
  if (verifyEl && s.last_verify_at) {
    verifyEl.className = "";
    verifyEl.innerHTML = `${pill(s.last_verify_status || "?")} ${fmtTime(s.last_verify_at)}`;
  }
  const successEl = document.getElementById("vm-success");
  if (successEl && d.success && d.success.total) {
    successEl.className = d.success.succeeded < d.success.total ? "status-warn" : "";
    successEl.textContent =
      `${Math.round((100 * d.success.succeeded) / d.success.total)}% (${d.success.succeeded}/${d.success.total} recent)`;
  }
  const compEl = document.getElementById("vm-compression");
  const roll = (d.chains || [])[0];
  if (compEl && roll?.compression_ratio) {
    compEl.className = "";
    compEl.textContent = `${roll.compression_ratio.toFixed(2)}× `
      + `(${fmtBytes(roll.logical_bytes)} → ${fmtBytes(roll.stored_bytes)})`;
  }
}

// The repository usage (stacked) ECharts instance, so a table-row hover can
// highlight the matching VM band via dispatchAction (see highlightRepoSeries).
let repoUsageInst = null;

/* Repository charts: usage over time (stacked per VM) + per-device throughput
 * and IOPS for the disk backing the repository. */
function loadRepoChart(name, vms) {
  const el = document.getElementById("repo-metrics");
  if (!el) return;
  el.innerHTML = "";
  repoUsageInst = null;
  const list = vms || [];
  ncChart(el, async (since) => {
    const s = sinceQ(since, "&");
    const results = await Promise.all(list.map((v) =>
      cachedApi(`/metrics/repositories/vms?uuid=${encodeURIComponent(v.uuid)}&repository=${encodeURIComponent(name)}${s}`)
        .catch(() => ({ samples: [] }))));
    // Samples are change-deduped: each row's value persists until the next
    // one. Resample every VM onto the union time grid with carry-forward so
    // the bands are continuous over the whole window and stack correctly
    // (ECharts stacks by data index, so all series need aligned x values).
    const perVm = list.map((_, i) => (results[i].samples || [])
      .map((p) => ({ x: Date.parse(p.ts), y: p.used_bytes }))
      .sort((a, b) => a.x - b.x));
    const grid = [...new Set(perVm.flat().map((p) => p.x))].sort((a, b) => a - b);
    grid.push(Date.now()); // trailing edge: the values still hold now
    return list
      .map((v, i) => {
        const pts = perVm[i];
        if (!pts.length) return null;
        let j = 0, last = 0;
        return {
          key: v.uuid,
          label: vmNames[v.uuid] || v.uuid.slice(0, 8),
          points: grid.map((x) => {
            while (j < pts.length && pts[j].x <= x) last = pts[j++].y;
            return { x, y: last }; // 0 before the VM's first sample
          }),
        };
      })
      .filter(Boolean);
  }, {
    title: "Usage over time (per VM)", defaultRange: 604800, fmtY: fmtBytes,
    type: "stacked", connectGaps: true, live: true, kind: "repository",
    onInit: (inst) => { repoUsageInst = inst; }
  });

  // Per-device throughput + IOPS (raw cumulative counters → client rates).
  // Hidden when the repository is on network storage (no local block device).
  const ioLoader = (fields) => async (since) => {
    const d = await cachedApi(`/metrics/repositories/io?repository=${encodeURIComponent(name)}${sinceQ(since, "&")}`)
      .catch(() => null);
    if (!d || !d.block_io || !(d.samples || []).length) return [];
    return fields.map((f) => ({ label: f.label, color: f.color, points: ratePoints(d.samples, f.field) }));
  };
  ncChart(el, ioLoader([
    { field: "read_bytes", label: "read" },
    { field: "write_bytes", label: "write", color: C_TERRA },
  ]), {
    title: "Repository throughput <span class='muted small'>(disk)</span>",
    defaultRange: 3600, fmtY: fmtRate, zeroFill: true, live: true, kind: "host_detail"
  });
  ncChart(el, ioLoader([
    { field: "reads", label: "read" },
    { field: "writes", label: "write", color: C_TERRA },
  ]), {
    title: "Repository IOPS <span class='muted small'>(disk)</span>",
    defaultRange: 3600, fmtY: (v) => `${Math.round(v)}/s`, zeroFill: true,
    live: true, kind: "host_detail"
  });
}

/* Emphasize one VM's band in the repository usage chart (null = clear). The
 * series carry the VM uuid as their id (see buildTimeOption). */
function highlightRepoSeries(uuid) {
  if (!repoUsageInst) return;
  if (uuid) repoUsageInst.dispatchAction({ type: "highlight", seriesId: uuid });
  else repoUsageInst.dispatchAction({ type: "downplay" });
}

// The job page's charts + tiles all read the same /metrics/jobs response;
// cachedApi collapses them to one request per redraw tick.
function fetchJobMetrics(jobId) {
  return cachedApi(`/metrics/jobs?job_id=${encodeURIComponent(jobId)}`).catch(() => null);
}

/* Per-job resource charts + summary tiles. Built once; the charts fix their X
 * domain to the run window and (for a live job) redraw as samples arrive. Short
 * runs still show the tiles and a flat-0 line over the run window. */
function loadJobCharts(job) {
  const el = document.getElementById("job-metrics");
  if (!el) return;
  const jobId = job.id;
  const isLive = ["queued", "running", "cancelling"].includes(job.status);
  const domain = () => {
    const start = job.started_at ? Date.parse(job.started_at) : Date.now() - 60000;
    const end = job.ended_at ? Date.parse(job.ended_at) : Date.now();
    return [start, end];
  };
  el.innerHTML = `<div class="cards" id="job-tiles" style="margin-bottom:12px"></div>
    <div class="chart-grid" id="job-charts"></div>`;
  const tilesEl = el.querySelector("#job-tiles");
  const chartsEl = el.querySelector("#job-charts");

  const tile = (label, value) => value == null ? "" :
    `<div class="card"><div class="card-label">${label}</div><div class="card-value">${value}</div></div>`;
  async function refreshTiles() {
    const data = await fetchJobMetrics(jobId);
    const sum = data?.summary;
    if (!tilesEl.isConnected) return;
    tilesEl.innerHTML = sum ? `
      ${tile("Written", sum.disk_write_bytes != null ? fmtBytes(sum.disk_write_bytes) : null)}
      ${tile("Avg write", sum.avg_disk_write_bps != null ? fmtRate(sum.avg_disk_write_bps) : null)}
      ${tile("Peak write", sum.peak_disk_write_bps != null ? fmtRate(sum.peak_disk_write_bps) : null)}
      ${tile("Network in", sum.net_in_bytes != null ? fmtBytes(sum.net_in_bytes) : null)}
      ${tile("Compression", sum.compression_ratio ? `${sum.compression_ratio.toFixed(2)}×` : null)}
      ${tile("Logical", sum.logical_bytes != null ? fmtBytes(sum.logical_bytes) : null)}`
      : `<div class="empty">${isLive ? "run in progress…" : "no summary for this run"}</div>`;
  }
  refreshTiles();
  if (isLive) liveCharts.push({ draw: refreshTiles, live: true, kind: "summary" });

  const opts = { noRange: true, domain, live: isLive, kind: "resource" };
  // A backup job's inline verify runs as a separate subprocess whose /proc
  // counters restart at 0, so it must be its own series — one shared line would
  // compute a negative rate across the phase boundary. Split by `kind`: backup
  // phase = blue/terracotta, verify phase = green/gold. A standalone verify job
  // has only verify samples → show them as the primary (blue) line.
  const split = (s) => {
    const vf = s.filter((x) => x.kind === "verify");
    const bk = s.filter((x) => x.kind !== "verify");
    return bk.length ? { primary: bk, verify: vf } : { primary: vf, verify: [] };
  };
  ncChart(chartsEl, async () => {
    const data = await fetchJobMetrics(jobId);
    const { primary, verify } = split(data?.samples || []);
    const disk = (s, sfx, cw, cr) => data && data.block_io
      ? [{ label: "write" + sfx, color: cw, points: ratePoints(s, "write_bytes") },
      { label: "read" + sfx, color: cr, points: ratePoints(s, "read_bytes") }]
      : [{ label: "write" + sfx, color: cw, points: ratePoints(s.map((x) => ({ ts: x.ts, w: x.wchar - x.sock_tx })), "w") },
      { label: "read" + sfx, color: cr, points: ratePoints(s.map((x) => ({ ts: x.ts, r: x.rchar - x.sock_rx })), "r") }];
    return [...disk(primary, "", C_BLUE, C_TERRA),
    ...(verify.length ? disk(verify, " (verify)", C_GREEN, C_GOLD) : [])];
  }, { ...opts, title: "Disk throughput", fmtY: fmtRate, zeroFill: true });
  ncChart(chartsEl, async () => {
    const { primary, verify } = split((await fetchJobMetrics(jobId))?.samples || []);
    const net = (s, sfx, ci, co) => [
      { label: "in" + sfx, color: ci, points: ratePoints(s, "sock_rx") },
      { label: "out" + sfx, color: co, points: ratePoints(s, "sock_tx") }];
    return [...net(primary, "", C_BLUE, C_TERRA),
    ...(verify.length ? net(verify, " (verify)", C_GREEN, C_GOLD) : [])];
  }, { ...opts, title: "Network throughput", fmtY: fmtRate, zeroFill: true });
  ncChart(chartsEl, async () => {
    const { primary, verify } = split((await fetchJobMetrics(jobId))?.samples || []);
    return [{ label: "cpu", color: C_BLUE, points: ratePoints(primary, "cpu_seconds") },
    ...(verify.length ? [{ label: "cpu (verify)", color: C_GREEN, points: ratePoints(verify, "cpu_seconds") }] : [])];
  }, { ...opts, title: "CPU", fmtY: fmtCores, zeroFill: true });
  ncChart(chartsEl, async () => {
    const { primary, verify } = split((await fetchJobMetrics(jobId))?.samples || []);
    const rss = (s) => s.filter((x) => x.rss_bytes != null).map((x) => ({ x: Date.parse(x.ts), y: x.rss_bytes }));
    return [{ label: "rss", color: C_BLUE, points: rss(primary) },
    ...(verify.length ? [{ label: "rss (verify)", color: C_GREEN, points: rss(verify) }] : [])];
  }, { ...opts, title: "Memory (RSS)", fmtY: fmtBytes });
}

/* Live host CPU/memory gauges + aggregate repository totals on the dashboard. */
async function loadDashboardStats() {
  if (!document.getElementById("g-cpu")) return;
  const since = new Date(Date.now() - 600000).toISOString();
  const [host, repos] = await Promise.all([
    cachedApi(`/metrics/host?since=${encodeURIComponent(since)}`).catch(() => ({ samples: [] })),
    api("/repositories").then((d) => d.repositories || []).catch(() => []),
  ]);
  const last = (host.samples || []).slice(-1)[0];
  const cpuEl = document.getElementById("g-cpu");
  const memEl = document.getElementById("g-mem");
  if (last && cpuEl && last.cpu_percent != null) cpuEl.innerHTML = svgGauge(last.cpu_percent);
  if (last && memEl && last.mem_total_bytes) {
    memEl.innerHTML = svgGauge(100 * last.mem_used_bytes / last.mem_total_bytes,
      { center: fmtBytes(last.mem_used_bytes) });
  }
  const agg = sumRepoBytes(repos);
  const pct = agg.total ? Math.round(100 * agg.used / agg.total) : null;
  const pctEl = document.getElementById("repo-pct");
  const barEl = document.getElementById("repo-bar");
  const freeEl = document.getElementById("repo-free");
  if (pctEl) pctEl.textContent = pct != null ? `${pct}% used` : "—";
  if (barEl) {
    barEl.style.width = `${pct || 0}%`;
    barEl.className = `bar-fill ${usageClass(pct)}`;
  }
  if (freeEl) freeEl.textContent = agg.total ? `${fmtBytes(agg.free)} free of ${fmtBytes(agg.total)}` : "backup dir not configured";
}

/* Bucket width for success-rate series: ~1 bucket per minute of window, ≥1h. */
function successBucket(since) {
  const secs = since ? Math.round((Date.now() - Date.parse(since)) / 1000) : null;
  return secs ? Math.max(3600, Math.round(secs / 60)) : 86400;
}

/* All-scope trend loaders (fleet cache), shared by the dashboard and the
 * Metrics page: one series per server. */
async function fleetSuccessLoader(since) {
  const d = await fleet(`/metrics/success?bucket=${successBucket(since)}${sinceQ(since, "&")}`);
  return bySrvSeries(d.samples, (s) => ({ x: Date.parse(s.ts), y: s.total ? Math.round((100 * s.succeeded) / s.total) : null }));
}
function fleetBackupsLoader(field, limit = 1000) {
  return async (since) => {
    const d = await fleet(`/metrics/backups?kind=backup&limit=${limit}${sinceQ(since, "&")}`);
    return bySrvSeries(d.samples, (s) => ({ x: Date.parse(s.ts), y: s[field] }));
  };
}

/* Dashboard trend charts: backup success rate, repository usage growth, and
 * backup duration — real trends over days, not the momentary throughput. */
function loadDashboardTrends(repos) {
  const el = document.getElementById("dash-metrics");
  if (!el) return;
  el.innerHTML = "";

  // All-scope: overlay one series per server from the fleet cache (host/repo
  // volume metrics aren't mirrored, so only backup-level trends aggregate).
  if (isAllScope()) {
    ncChart(el, fleetSuccessLoader, { title: "Backup success rate", defaultRange: 2592000, fmtY: fmtPct });
    ncChart(el, fleetBackupsLoader("duration_seconds", 500), { title: "Backup duration", defaultRange: 2592000, fmtY: fmtSecs });
    return;
  }

  // Backup success rate over time (bucketed server-side from jobs.db).
  ncChart(el, async (since) => {
    const q = `?bucket=${successBucket(since)}${sinceQ(since, "&")}`;
    const d = await cachedApi(`/metrics/success/series${q}`).catch(() => ({ samples: [] }));
    return [{
      label: "success rate",
      points: (d.samples || []).filter((s) => s.total)
        .map((s) => ({ x: Date.parse(s.ts), y: Math.round((100 * s.succeeded) / s.total) })),
    }];
  }, { title: "Backup success rate", defaultRange: 2592000, fmtY: fmtPct, live: true, kind: "summary" });

  // Repository usage growth — one stacked band per repository (one bulk call).
  const list = repos || [];
  ncChart(el, async (since) => {
    const d = await cachedApi(`/metrics/repositories/series${sinceQ(since)}`)
      .catch(() => ({ repositories: [] }));
    const byName = new Map((d.repositories || []).map((r) => [r.repository, r.samples || []]));
    return list.map((r) => ({
      key: r.name,
      label: r.name,
      points: (byName.get(r.name) || []).map((s) => ({ x: Date.parse(s.ts), y: s.used_bytes })),
    })).filter((s) => s.points.length);
  }, {
    title: "Repository usage", defaultRange: 2592000, fmtY: fmtBytes,
    type: "stacked", connectGaps: true, live: true, kind: "repository"
  });

  // Backup duration trend across all VMs.
  ncChart(el, async (since) => {
    const d = await cachedApi(`/metrics/backups?kind=backup&limit=200${sinceQ(since, "&")}`)
      .catch(() => ({ samples: [] }));
    const pts = (d.samples || []).filter((s) => s.duration_seconds != null)
      .map((s) => ({ x: Date.parse(s.ts), y: s.duration_seconds }))
      .sort((a, b) => a.x - b.x);
    return [{ label: "duration", points: pts }];
  }, { title: "Backup duration", defaultRange: 2592000, fmtY: fmtSecs, live: true, kind: "summary" });
}

/* ---------------- metrics / reports page ---------------- */

/* Cross-server metrics: only backup-level series are mirrored to the fleet
 * cache, so the all-scope page shows those (one line per server) and points at
 * a single server for host/device/repository metrics. */
/* Fleet capacity summary card row, from the per-server repo `latest` snapshots. */
function fleetRepoSummaryHtml(repos) {
  const tot = sumRepoBytes(repos, (r) => r.latest);
  const pct = tot.total ? Math.round((100 * tot.used) / tot.total) : null;
  const days = (repos || []).map((r) => r.days_until_full).filter((d) => d != null);
  const soonest = days.length ? Math.round(Math.min(...days)) : null;
  const barClass = usageClass(pct);
  return `<div class="cards">
    <div class="card">
      <div class="card-label">Fleet storage</div>
      <div class="card-value">${pct != null ? `${pct}% used` : "—"}</div>
      <div class="bar" style="width:180px"><div class="bar-fill ${barClass}" style="width:${pct || 0}%"></div></div>
      <div class="card-sub">${tot.total ? `${fmtBytes(tot.free)} free of ${fmtBytes(tot.total)}` : "no repositories reporting"}</div>
    </div>
    <div class="card">
      <div class="card-label">Days until full</div>
      <div class="card-value">${soonest != null ? soonest : "—"}</div>
      <div class="card-sub">soonest across all repositories</div>
    </div>
  </div>`;
}

/* Live SSE relay for the all-scope Metrics page: the gateway multiplexes each
 * backend's /metrics/stream. Each event {server_id, type, data} just triggers a
 * (throttled, per-type) redraw of the matching live charts, which re-read via
 * fleetCached — so a 3s host tick doesn't fan out on every sample. */
function connectFleetMetricsStream() {
  const src = new EventSource("/fleet/metrics/stream");
  const last = {};
  src.onmessage = (msg) => {
    let ev;
    try { ev = JSON.parse(msg.data); } catch { return; }
    const now = Date.now();
    if (now - (last[ev.type] || 0) < 8000) return;  // throttle re-fetch triggers
    last[ev.type] = now;
    scheduleLiveRedraw(ev.type);
  };
  return () => { try { src.close(); } catch { /* ignore */ } };
}

async function renderMetricsAll() {
  main.innerHTML = `
    <div class="pagehead"><h1>Metrics</h1><div class="sub">Across all backup servers.</div></div>
    ${fanoutCtxHtml()}
    <div class="callout">Per-device disk, network and filesystem metrics are per-server —
      <strong>open a server</strong> for those.</div>
    <div id="m-repo-summary"></div>
    <h2>Backup activity</h2>
    <div class="panel chart-grid" id="m-fleet"></div>
    <h2>Backup servers <span class="muted small">— host &amp; service, live per server</span></h2>
    <div class="panel chart-grid" id="m-host-all"></div>
    <h2>Repository usage over time</h2>
    <div class="panel chart-grid" id="m-repos-all"></div>`;

  // --- Backup activity (cache-backed) ---
  const el = $("#m-fleet");
  ncChart(el, fleetSuccessLoader, { title: "Backup success rate", defaultRange: 2592000, fmtY: fmtPct });
  ncChart(el, fleetBackupsLoader("duration_seconds"), { title: "Backup duration", defaultRange: 2592000, fmtY: fmtSecs });
  ncChart(el, fleetBackupsLoader("stored_bytes"), { title: "Stored data per backup", defaultRange: 2592000, fmtY: fmtBytes });

  // --- Host + service (live fan-out, per-server overlays) ---
  const hostEl = $("#m-host-all");
  const hostField = (field) => (since) =>
    fleetCached(`/metrics/host${sinceQ(since)}`).then((d) =>
      bySrvSeries(d.samples, (s) => ({ x: Date.parse(s.ts), y: s[field] })));
  const hostOpts = { defaultRange: 300, live: true, kind: "host" };
  ncChart(hostEl, hostField("cpu_percent"), { ...hostOpts, title: "Server CPU", fmtY: fmtPct });
  ncChart(hostEl, hostField("mem_used_bytes"), { ...hostOpts, title: "Memory used", fmtY: fmtBytes });
  ncChart(hostEl, hostField("load1"), { ...hostOpts, title: "Load (1m)", fmtY: (v) => v.toFixed(2) });
  ncChart(hostEl, hostField("swap_used_bytes"), { ...hostOpts, title: "Swap used", fmtY: fmtBytes });
  ncChart(hostEl, hostField("service_cpu_percent"), { ...hostOpts, title: "Service CPU", fmtY: fmtPct });
  ncChart(hostEl, hostField("service_rss_bytes"), { ...hostOpts, title: "Service memory (RSS)", fmtY: fmtBytes });

  // --- Repositories (live fan-out; one batched call per server) ---
  const repoEl = $("#m-repos-all");
  const loadRepos = (since) => fleetCached(`/metrics/repositories${sinceQ(since)}`, 4000).then((d) => d.repos || []);
  async function drawRepoSummary() {
    const box = $("#m-repo-summary");
    if (!box) return;
    try { box.innerHTML = fleetRepoSummaryHtml(await loadRepos(null)); } catch { /* best-effort */ }
  }
  const seed = await loadRepos(new Date(Date.now() - 604800 * 1000).toISOString()).catch(() => []);
  const names = [...new Set(seed.map((r) => r.repository))].sort();
  for (const name of names) {
    ncChart(repoEl, async (since) => {
      const repos = await loadRepos(since);
      return repos.filter((r) => r.repository === name).map((r) => ({
        key: r.server_id,
        label: serverLabel(r.server_id),
        points: (r.samples || []).map((s) => ({ x: Date.parse(s.ts), y: s.used_bytes })).sort((a, b) => a.x - b.x),
      }));
    }, { title: `Repository "${name}" — used`, defaultRange: 604800, live: true, kind: "repository", fmtY: fmtBytes });
  }
  if (!names.length) repoEl.innerHTML = `<div class="empty">no repositories reporting</div>`;
  drawRepoSummary();

  // Live via the relay + a local fallback so charts still refresh if it drops.
  onCleanup(connectFleetMetricsStream());
  const poll = setInterval(() => {
    scheduleLiveRedraw("host");
    scheduleLiveRedraw("repository");
    drawRepoSummary();
  }, 20000);
  onCleanup(() => clearInterval(poll));
}

async function renderMetrics() {
  if (isAllScope()) return renderMetricsAll();
  const [repos] = await Promise.all([
    api("/repositories").then((d) => d.repositories || []).catch(() => []),
    loadVmNames(),  // so the backup table can label VMs by name
  ]);

  main.innerHTML = `
    <div class="pagehead"><h1>Metrics</h1>
      <div class="sub">Each graph has its own time range and updates live.</div></div>
    ${serverCtxHtml()}

    <h2>Backup server</h2>
    <div class="panel chart-grid" id="m-host"></div>

    <h2>Backup service</h2>
    <div class="panel chart-grid" id="m-service"></div>

    <h2>Disks, network &amp; filesystems</h2>
    <div class="panel chart-grid" id="m-devices"></div>

    <h2>Backup throughput &amp; resources</h2>
    <div class="panel chart-grid" id="m-resources"></div>

    <h2>Repository usage over time</h2>
    <div class="panel chart-grid" id="m-repos"></div>

    <h2>Backup performance <span class="muted small">— last 20 backups</span></h2>
    <div class="panel" id="m-backups"><div class="empty">loading…</div></div>`;

  // Host scalars (backup server) — 5-minute default, live via the SSE stream.
  // Host scalars gap-break (a gap = server down), never zero-fill.
  const hostEl = $("#m-host");
  const hostLoader = (fields) => async (since) => {
    const d = await cachedApi(`/metrics/host${sinceQ(since)}`);
    return fields.map((f) => ({
      label: f.label,
      color: f.color,
      points: (d.samples || []).filter((s) => s[f.field] != null)
        .map((s) => ({ x: Date.parse(s.ts), y: s[f.field] })),
    }));
  };
  const hostOpts = { defaultRange: 300, live: true, kind: "host" };
  ncChart(hostEl, hostLoader([
    { field: "cpu_percent", label: "busy" },
    { field: "iowait_percent", label: "iowait", color: C_TERRA },
  ]), { ...hostOpts, title: "Server CPU", fmtY: fmtPct });
  ncChart(hostEl, hostLoader([
    { field: "mem_used_bytes", label: "used" },
    { field: "mem_cached_bytes", label: "cache", color: C_GOLD },
  ]), { ...hostOpts, title: "Server memory", fmtY: fmtBytes });
  ncChart(hostEl, hostLoader([
    { field: "load1", label: "1m" },
    { field: "load5", label: "5m", color: C_TERRA },
    { field: "load15", label: "15m", color: C_GREEN },
  ]), { ...hostOpts, title: "Load average", fmtY: (v) => v.toFixed(2) });
  ncChart(hostEl, hostLoader([{ field: "swap_used_bytes", label: "used" }]),
    { ...hostOpts, title: "Swap (used)", fmtY: fmtBytes });
  ncChart(hostEl, hostLoader([
    { field: "procs_running", label: "running" },
    { field: "procs_blocked", label: "blocked", color: C_TERRA },
  ]), { ...hostOpts, title: "Processes", fmtY: (v) => String(Math.round(v)) });
  ncChart(hostEl, hostLoader([{ field: "ctxt_per_second", label: "ctxt/s" }]),
    { ...hostOpts, title: "Context switches", fmtY: (v) => `${Math.round(v)}/s` });
  // Per-core CPU: one series per core from the decoded core_percents list.
  ncChart(hostEl, async (since) => {
    const d = await cachedApi(`/metrics/host?cores=true${sinceQ(since, "&")}`);
    const byCore = [];
    for (const s of d.samples || []) {
      const cores = s.core_percents;
      if (!Array.isArray(cores)) continue;
      cores.forEach((v, i) => {
        (byCore[i] ||= { label: `core ${i}`, points: [] }).points.push({ x: Date.parse(s.ts), y: v });
      });
    }
    return byCore.filter(Boolean);
  }, { ...hostOpts, title: "Per-core CPU", fmtY: fmtPct });

  // Backup service (this process) — from the same host samples.
  const svcEl = $("#m-service");
  const svcOpts = { defaultRange: 3600, live: true, kind: "host" };
  ncChart(svcEl, hostLoader([{ field: "service_cpu_percent", label: "cpu" }]),
    { ...svcOpts, title: "Service CPU", fmtY: fmtPct });
  ncChart(svcEl, hostLoader([{ field: "service_rss_bytes", label: "rss" }]),
    { ...svcOpts, title: "Service memory (RSS)", fmtY: fmtBytes });
  ncChart(svcEl, hostLoader([{ field: "service_fds", label: "fds" }]),
    { ...svcOpts, title: "Open file descriptors", fmtY: (v) => String(Math.round(v)) });

  // Per-device detail (recorded on a coarser cadence than the scalars).
  const devEl = $("#m-devices");
  const deviceLoader = (path, key, field, rate) => async (since) => {
    const d = await cachedApi(`/metrics/host/${path}${sinceQ(since)}`);
    const by = {};
    for (const s of d.samples || []) (by[s[key]] ||= []).push(s);
    return Object.entries(by).map(([name, arr]) => ({
      label: name,
      points: rate
        ? ratePoints(arr, field)
        : arr.filter((s) => s[field] != null)
          .map((s) => ({ x: Date.parse(s.ts), y: s[field] })),
    })).filter((s) => s.points.length);
  };
  const devOpts = { defaultRange: 3600, live: true, kind: "host_detail" };
  ncChart(devEl, deviceLoader("disks", "device", "write_bytes", true),
    { ...devOpts, title: "Disk write (per device)", fmtY: fmtRate });
  ncChart(devEl, deviceLoader("disks", "device", "read_bytes", true),
    { ...devOpts, title: "Disk read (per device)", fmtY: fmtRate });
  ncChart(devEl, deviceLoader("nets", "iface", "rx_bytes", true),
    { ...devOpts, title: "Network in (per interface)", fmtY: fmtRate });
  ncChart(devEl, deviceLoader("nets", "iface", "tx_bytes", true),
    { ...devOpts, title: "Network out (per interface)", fmtY: fmtRate });
  ncChart(devEl, deviceLoader("fs", "mount", "used_bytes", false),
    {
      ...devOpts, defaultRange: 604800, title: "Filesystem used (per mount)",
      fmtY: fmtBytes, connectGaps: true
    });

  // Per-job throughput + CPU + memory aggregated across jobs — 24-hour default,
  // live. All zero-fill: they read 0 whenever no backup is running.
  const resEl = $("#m-resources");
  const byJobIn = async (since) => {
    const d = await cachedApi(`/metrics/throughput${sinceQ(since)}`);
    const byJob = {};
    for (const s of d.samples || []) (byJob[s.job_id] ||= []).push(s);
    return Object.values(byJob);
  };
  ncChart(resEl, async (since) => {
    let write = [], net = [];
    for (const arr of await byJobIn(since)) {
      write = write.concat(ratePoints(arr, "wchar"));
      net = net.concat(ratePoints(arr.map((x) => ({ ts: x.ts, n: (x.sock_rx || 0) + (x.sock_tx || 0) })), "n"));
    }
    write.sort((a, b) => a.x - b.x); net.sort((a, b) => a.x - b.x);
    return [{ points: write, label: "disk write" }, { points: net, label: "network", color: C_TERRA }];
  }, { title: "Throughput", defaultRange: 86400, fmtY: fmtRate, live: true, zeroFill: true, kind: "resource" });
  ncChart(resEl, async (since) => {
    let cpu = [];
    for (const arr of await byJobIn(since)) cpu = cpu.concat(ratePoints(arr, "cpu_seconds"));
    cpu.sort((a, b) => a.x - b.x);
    return [{ points: cpu, label: "cpu" }];
  }, { title: "Backup CPU", defaultRange: 86400, fmtY: fmtCores, live: true, zeroFill: true, kind: "resource" });
  ncChart(resEl, async (since) => {
    const pts = [];
    for (const arr of await byJobIn(since))
      for (const s of arr) if (s.rss_bytes != null) pts.push({ x: Date.parse(s.ts), y: s.rss_bytes });
    pts.sort((a, b) => a.x - b.x);
    return [{ points: pts, label: "rss" }];
  }, { title: "Backup memory (RSS)", defaultRange: 86400, fmtY: fmtBytes, live: true, zeroFill: true, kind: "resource" });

  // Repository usage-over-time — 1-week default, one chart per repository.
  const reposEl = $("#m-repos");
  if (!repos.length) reposEl.innerHTML = `<div class="empty">no repositories configured</div>`;
  for (const r of repos) {
    ncChart(reposEl, async (since) => {
      const d = await cachedApi(`/metrics/repositories/series?repository=${encodeURIComponent(r.name)}${sinceQ(since, "&")}`);
      return [{ label: "used", points: ((d.repositories?.[0]?.samples) || []).map((s) => ({ x: Date.parse(s.ts), y: s.used_bytes })) }];
    }, {
      title: esc(r.name), defaultRange: 604800, fmtY: fmtBytes, connectGaps: true,
      live: true, kind: "repository"
    });
  }

  // Backup performance — the last 20 backups across all VMs.
  (async () => {
    const el = $("#m-backups");
    const { samples } = await api("/metrics/backups?limit=20").catch(() => ({ samples: [] }));
    if (!samples || !samples.length) { el.innerHTML = `<div class="empty">no backup metrics recorded yet</div>`; return; }
    el.innerHTML = `<table>
      <thead><tr><th>VM</th><th>When</th><th>Level</th><th>Written</th>
        <th>Duration</th><th>Avg write</th><th>Peak write</th><th>Avg net</th>
        <th>Compression</th></tr></thead>
      <tbody>${samples.map((s) => `
        <tr class="clickable" onclick="location.hash='#/vms/${esc(s.uuid)}'">
          <td>${vmCell(vmNames[s.uuid], s.uuid)}</td>
          <td class="small">${fmtTime(s.ts)}</td>
          <td>${esc(s.level || "—")}</td>
          <td>${fmtBytes(s.disk_write_bytes)}</td>
          <td>${s.duration_seconds != null ? Math.round(s.duration_seconds) + "s" : "—"}</td>
          <td>${fmtRate(s.avg_disk_write_bps)}</td>
          <td>${fmtRate(s.peak_disk_write_bps)}</td>
          <td>${fmtRate(s.avg_net_bps)}</td>
          <td>${s.compression_ratio ? s.compression_ratio.toFixed(2) + "\u00d7" : "\u2014"}</td>
        </tr>`).join("")}</tbody></table>`;
  })();
}

/* ---------------- servers ---------------- */

async function renderServers() {
  main.innerHTML = `<div class="pagehead"><h1>Backup servers</h1>
    <div class="sub">The backends this web UI manages. Open a server for its status and to edit its configuration.</div></div>
    <div class="panel table-wrap"><table id="servers-table">
      <thead><tr><th>Server</th><th>Connection</th><th>Version</th><th>Scheduler</th><th>Status</th><th></th></tr></thead>
      <tbody><tr><td colspan="6" class="muted">Loading…</td></tr></tbody></table></div>`;

  const statuses = await Promise.all(
    availableServers.map((s) => apiServer(s.id, "/status").catch((err) => ({ _error: err.message })))
  );

  $("#servers-table tbody").innerHTML = availableServers.map((s, i) => {
    const st = statuses[i];
    const reachable = st && !st._error;
    const nextRuns = reachable ? Object.keys(st.scheduler?.next_runs || {}).length : 0;
    const statusPill = s.id === currentServer
      ? `<span class="pill pill-running">active</span>`
      : `<span class="pill ${reachable ? "pill-succeeded" : "pill-failed"}">${reachable ? "reachable" : "unreachable"}</span>`;
    return `<tr class="clickable" data-open="${esc(s.id)}">
      <td><b>${esc(s.label)}</b></td>
      <td class="mono small muted">${esc(s.url)}</td>
      <td class="small">${reachable ? `v${esc(st.version)}` : "—"}</td>
      <td class="small">${reachable ? (st.scheduler?.running ? `running · ${nextRuns} VM${nextRuns === 1 ? "" : "s"}` : "stopped") : `<span style="color:var(--err)">${esc(st?._error || "unreachable")}</span>`}</td>
      <td>${statusPill}</td>
      <td class="row-actions"><div class="actions"><button class="slim" data-open="${esc(s.id)}">Open ›</button></div></td>
    </tr>`;
  }).join("");

  main.querySelectorAll("#servers-table [data-open]").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      location.hash = `#/servers/${encodeURIComponent(el.dataset.open)}`;
    });
  });
}

/* Per-server detail: Overview (from /status) + a Configuration tab that embeds
 * the schema-driven config editor, scoped to this server. Opening a server
 * makes it the active server (per-server data/permissions target it). */
async function renderServerDetail(id) {
  if (!availableServers.some((s) => s.id === id)) return renderServers();
  // Focus this server: it becomes the active server AND the view scope, so the
  // sidebar selector reflects it. Done without setScope() to avoid re-routing.
  if (currentServer !== id || scope !== id) {
    scope = id;
    localStorage.setItem("nc-scope", id);
    focusServer(id);         // no-op when already the active server
    populateServerPicker();  // reflect the new scope in the sidebar selector
  }
  main.innerHTML = `
    <a class="back-link" href="#/servers">‹ Backup servers</a>
    <div class="pagehead"><h1>${esc(serverLabel(id))} <span class="crumb">/ server</span></h1>
      <div class="sub">Status and configuration for this backup server — configuration is scoped here, not global.</div></div>
    <div class="tabs" id="sd-tabs">
      <button class="tab active" data-sd="overview">Overview</button>
      <button class="tab" data-sd="config">Configuration</button>
    </div>
    <div id="sd-body"><p class="muted">Loading…</p></div>`;

  async function showOverview() {
    const body = $("#sd-body");
    if (!body) return;
    let st;
    try { st = await api("/status"); }
    catch (err) { body.innerHTML = `<div class="panel empty">${esc(err.message)}</div>`; return; }
    const nextRuns = Object.keys(st.scheduler?.next_runs || {}).length;
    const certs = st.listeners?.client_identities;
    body.innerHTML = `<div class="panel"><dl class="kv">
      <dt>Server id</dt><dd class="mono">${esc(id)}</dd>
      <dt>Connection</dt><dd class="mono">${esc(currentServerInfo()?.url || "—")}</dd>
      <dt>Service</dt><dd>${esc(st.service)} <span class="muted small">v${esc(st.version)}</span></dd>
      <dt>Config file</dt><dd class="mono small">${esc(st.config_file || "—")}</dd>
      <dt>Backup dir</dt><dd class="mono small">${esc(st.backup_dir || "—")}</dd>
      <dt>Scheduler</dt><dd>${st.scheduler?.running ? "running" : "stopped"} · ${nextRuns} scheduled VM${nextRuns === 1 ? "" : "s"}</dd>
      <dt>Notifications</dt><dd>${st.notifications?.enabled ? "enabled" : "off"}</dd>
      <dt>mTLS listener</dt><dd class="mono small">${esc(st.listeners?.https?.host || "?")}:${esc(st.listeners?.https?.port || "?")}</dd>
      <dt>Client certs</dt><dd class="mono small">${certs ? Object.values(certs).map(esc).join(", ") : "—"}</dd>
    </dl></div>`;
  }

  function showTab(t) {
    main.querySelectorAll("#sd-tabs .tab").forEach((b) => b.classList.toggle("active", b.dataset.sd === t));
    const body = $("#sd-body");
    if (t === "overview") showOverview();
    else renderConfig(body, { embedded: true });  // scoped to currentServer (= id)
  }
  main.querySelectorAll("#sd-tabs [data-sd]").forEach((b) =>
    b.addEventListener("click", () => showTab(b.dataset.sd)));
  showTab("overview");
}

/* ---------------- clusters ---------------- */

/* A one-line "which backend am I looking at" banner for cluster/VM views. */

/* Pending SSH host keys: keys a scan collected that no one has confirmed yet.
 * Backups to those hosts fail until an admin confirms (or rejects) each
 * fingerprint, so surface them loudly on the clusters page. */
function pendingKeysBanner(pending) {
  if (!pending.length) return "";
  // Group by host so a host's keys can be confirmed/rejected together (or all
  // at once), independently of other hosts.
  const byHost = new Map();
  for (const k of pending) {
    if (!byHost.has(k.host)) byHost.set(k.host, []);
    byHost.get(k.host).push(k);
  }
  const anyChanged = pending.some((k) => k.status === "changed");
  const hostSection = (host, keys) => `
    <div class="hostkey-host">
      <div class="toolbar" style="margin-bottom:4px">
        <b class="mono">${esc(host)}</b>
        <span class="muted small">${keys.length} key${keys.length === 1 ? "" : "s"}</span>
        <span class="spacer"></span>
        <button class="slim" data-hk-host-confirm="${esc(host)}">Confirm host</button>
        <button class="slim danger" data-hk-host-reject="${esc(host)}">Reject host</button>
      </div>
      <table>
        <thead><tr><th>Type</th><th>Fingerprint</th><th></th></tr></thead>
        <tbody>${keys.map((k) => `<tr${k.status === "changed" ? ` class="hostkey-changed"` : ""}>
          <td class="mono small">${esc(k.key_type)}</td>
          <td class="mono small">${esc(k.fingerprint)}${k.status === "changed"
      ? `<br><span class="hostkey-mitm">CHANGED — was ${esc(k.old_fingerprint || "?")} (possible MITM)</span>` : ""}</td>
          <td class="row-actions"><div class="actions">
            <button class="slim" data-hk-confirm="${esc(k.fingerprint)}">Confirm</button>
            <button class="slim danger" data-hk-reject="${esc(k.fingerprint)}">Reject</button>
          </div></td>
        </tr>`).join("")}</tbody>
      </table>
    </div>`;
  return `
    <div class="panel hostkeys-banner">
      <div class="toolbar" style="margin-top:0">
        <h2>⚠ SSH host keys awaiting confirmation</h2>
        <span class="spacer"></span>
        <button class="slim" data-hk-all-confirm>Confirm all</button>
        <button class="slim danger" data-hk-all-reject>Reject all</button>
      </div>
      <p class="muted small">Connections to these hosts are refused until their key is
      confirmed. Verify each fingerprint out-of-band before trusting it${anyChanged
      ? " — one or more keys CHANGED, which may indicate a man-in-the-middle." : "."}</p>
      ${[...byHost].map(([host, keys]) => hostSection(host, keys)).join("")}
    </div>`;
}

function wireHostkeyButtons() {
  const post = (action, body, ok) => async () => {
    try {
      await api(`/hostkeys/${action}`, { method: "POST", body });
      toast(ok, action === "confirm" ? "success" : "info");
      route();
    } catch (err) {
      toast(err.message, "error");
    }
  };
  const wire = (sel, action, bodyFn, msg) =>
    main.querySelectorAll(sel).forEach((btn) =>
      btn.addEventListener("click", post(action, bodyFn(btn), msg)));
  wire("[data-hk-confirm]", "confirm", (b) => ({ fingerprints: [b.dataset.hkConfirm] }), "host key confirmed");
  wire("[data-hk-reject]", "reject", (b) => ({ fingerprints: [b.dataset.hkReject] }), "host key rejected");
  wire("[data-hk-host-confirm]", "confirm", (b) => ({ host: b.dataset.hkHostConfirm }), "host's keys confirmed");
  wire("[data-hk-host-reject]", "reject", (b) => ({ host: b.dataset.hkHostReject }), "host's keys rejected");
  wire("[data-hk-all-confirm]", "confirm", () => ({ all: true }), "all host keys confirmed");
  wire("[data-hk-all-reject]", "reject", () => ({ all: true }), "all host keys rejected");
}

/* Fill hypervisor reachability badges after the clusters page paints. Probing is
   solicited (this view) and TTL-cached server-side, so repeat views are free. */
async function loadHvStatus(clusters) {
  const byCluster = {};
  await Promise.all(
    clusters
      .filter((c) => c.hypervisors?.length)
      .map(async (c) => {
        try {
          const data = await api(`/clusters/${encodeURIComponent(c.name)}/status`);
          byCluster[c.name] = data.hypervisors || {};
        } catch {
          byCluster[c.name] = {};
        }
      })
  );
  main.querySelectorAll(".hv-status").forEach((el) => {
    const st = byCluster[el.dataset.hvCluster]?.[el.dataset.hvName];
    el.innerHTML = hvStatusPill(st ? st.status : "unknown");
    if (st?.error) el.title = st.error;
  });
}

/* Simple/Advanced segmented toggle: markup + wiring (Clusters + VMs pages).
 * `apply` receives the new mode after it's persisted to `storageKey`. */
function segmentedHtml(id, simple) {
  return `<div class="segmented" id="${id}">
    <button class="${simple ? "active" : ""}" data-view-mode="simple">Simple</button>
    <button class="${simple ? "" : "active"}" data-view-mode="advanced">Advanced</button>
  </div>`;
}
function wireViewToggle(sel, current, storageKey, apply) {
  main.querySelectorAll(`${sel} [data-view-mode]`).forEach((btn) => {
    btn.addEventListener("click", () => {
      if (btn.dataset.viewMode === current) return;
      localStorage.setItem(storageKey, btn.dataset.viewMode);
      apply(btn.dataset.viewMode);
    });
  });
}

/* One cluster fold for the cross-server view. Every action button carries its
 * owning server; the handlers focus that server, then reuse the same dialogs
 * as the single-server page. */
function clusterFoldAll(server, c, simple) {
  const hvActions = (hv) => `<td class="row-actions"><div class="actions">
    <button class="slim" data-perm="inventory.write" data-server="${esc(server)}" data-edit-hv="${esc(c.name)}|${esc(hv.name)}">Edit</button>
    <button class="slim danger" data-perm="inventory.write" data-server="${esc(server)}" data-rm-hv="${esc(c.name)}|${esc(hv.name)}">Remove</button>
  </div></td>`;
  const hvRows = (c.hypervisors || []).map((hv) => `<tr>
    <td><b>${esc(hv.name)}</b></td>
    ${simple ? "" : hvCells(hv)}
    ${hvActions(hv)}
  </tr>`).join("");
  const vmRows = (c.vms || []).map((vm) => `<tr class="clickable" onclick="openVm('${esc(server)}','${esc(vm.uuid)}')">
    <td>${vmCell(vm.name, vm.uuid)}</td>
    <td>${esc(vm.type || "auto")}</td>
    <td class="mono small">${esc(vm.schedule || "manual")}</td>
    ${simple ? "" : `<td class="mono small">${esc(vm.rotation || "—")}</td>`}
    ${vmActionsCell(vm, server)}
  </tr>`).join("");
  return `<details class="cluster panel">
    <summary>
      <span class="fold-caret">▸</span>
      <h2>⬡ ${esc(c.name)}</h2>
      ${srvChip(server)}
      <span class="muted small">· ${(c.hypervisors || []).length} hypervisors · ${(c.vms || []).length} VMs</span>
      <span class="spacer"></span>
      <button class="slim" data-perm="inventory.write" data-server="${esc(server)}" data-add-hv="${esc(c.name)}">Add hypervisor…</button>
      <button class="slim" data-perm="inventory.write" data-server="${esc(server)}" data-add-vm="${esc(c.name)}">Add VM…</button>
      <button class="slim danger" data-perm="inventory.write" data-server="${esc(server)}" data-rm-cluster="${esc(c.name)}">Delete cluster…</button>
    </summary>
    <div class="section-head"><span class="sh-title">Hypervisors</span></div>
    ${(c.hypervisors || []).length
      ? `<div class="table-wrap"><table><thead><tr><th>Name</th>${simple ? "" : "<th>FQDN</th><th>Connection URI</th><th>NBD</th>"}<th></th></tr></thead><tbody>${hvRows}</tbody></table></div>`
      : `<div class="empty">no hypervisors</div>`}
    <details class="subfold"><summary><span class="fold-caret">▸</span> VMs (${(c.vms || []).length})</summary>
      <div class="subfold-body"><div class="table-wrap"><table><thead><tr><th>VM</th><th>Type</th><th>Schedule</th>${simple ? "" : "<th>Rotation</th>"}<th></th></tr></thead><tbody>${vmRows}</tbody></table></div></div>
    </details>
  </details>`;
}

/* Cross-server clusters: one gateway call (shared live fan-out). Mutations
 * focus the owning server, then reuse the single-server dialogs. */
async function renderClustersAll() {
  const results = (await fleet("/clusters")).servers || [];
  const simple = clusterView === "simple";
  const blocks = results.flatMap((r) => r.error
    ? [`<div class="panel status-err small">${srvChip(r.server_id)} — ${esc(r.error)}</div>`]
    : (r.clusters || []).map((c) => clusterFoldAll(r.server_id, c, simple)));
  main.innerHTML = `
    <div class="toolbar"><h1>Clusters</h1><span class="spacer"></span>
      ${segmentedHtml("cluster-view", simple)}
      <button class="primary" data-perm="inventory.write" id="add-cluster">Add cluster…</button></div>
    ${fanoutCtxHtml()}
    ${blocks.length ? blocks.join("") : `<div class="empty">no clusters</div>`}`;
  wireViewToggle("#cluster-view", clusterView, "nc-cluster-view", (v) => { clusterView = v; renderClusters(); });
  $("#add-cluster")?.addEventListener("click", () => clusterAddDialog({ pickServer: true }));

  const clustersOf = (server) =>
    results.find((r) => r.server_id === server)?.clusters || [];
  // Buttons inside a fold <summary>: focus the owning server and don't let the
  // click toggle the fold.
  const noFold = (btn, fn) => btn.addEventListener("click", (e) => {
    e.preventDefault(); e.stopPropagation(); focusServer(btn.dataset.server); fn(btn);
  });
  main.querySelectorAll("[data-add-hv]").forEach((btn) =>
    noFold(btn, () => hypervisorEditDialog(btn.dataset.addHv, { ...NEW_HYPERVISOR }, true)));
  main.querySelectorAll("[data-add-vm]").forEach((btn) =>
    noFold(btn, () => vmAddDialog(btn.dataset.addVm)));
  main.querySelectorAll("[data-rm-cluster]").forEach((btn) =>
    noFold(btn, () => {
      const cluster = clustersOf(btn.dataset.server).find((c) => c.name === btn.dataset.rmCluster);
      if (cluster) clusterRemoveDialog(cluster);
    }));
  main.querySelectorAll("[data-edit-hv]").forEach((btn) =>
    btn.addEventListener("click", () => {
      focusServer(btn.dataset.server);
      const [clusterName, hvName] = btn.dataset.editHv.split("|");
      const hv = clustersOf(btn.dataset.server).find((c) => c.name === clusterName)
        ?.hypervisors?.find((h) => h.name === hvName);
      if (hv) hypervisorEditDialog(clusterName, hv);
    }));
  main.querySelectorAll("[data-rm-hv]").forEach((btn) =>
    btn.addEventListener("click", () => {
      focusServer(btn.dataset.server);
      const [clusterName, hvName] = btn.dataset.rmHv.split("|");
      hypervisorRemoveDialog(clusterName, hvName);
    }));
  // VM row actions (Schedule backup / Edit / Remove) — server-qualified.
  const allVms = results.flatMap((r) => (r.clusters || []).flatMap((c) =>
    (c.vms || []).map((vm) => ({ cluster: c.name, ...vm }))));
  wireBackupButtons();
  wireVmEditButtons(allVms);
  wireVmRemoveButtons(allVms);
}

async function renderClusters() {
  if (isAllScope()) return renderClustersAll();
  const clusters = (await api("/clusters")).clusters || [];
  const pendingKeys = await api("/hostkeys/pending").then((d) => d.pending || []).catch(() => []);
  const simple = clusterView === "simple";
  const hvTable = (cluster) => simple
    ? `<table class="fixed-cols"><colgroup><col><col style="width:140px"></colgroup>
        <thead><tr><th>Name</th><th></th></tr></thead>
        <tbody>${cluster.hypervisors.map((hv) => `<tr>
          <td>${esc(hv.name)} <span class="hv-status" data-hv-cluster="${esc(cluster.name)}" data-hv-name="${esc(hv.name)}">${hvStatusPill("checking")}</span></td>
          <td class="row-actions"><div class="actions">
            <button class="slim" data-edit-hv="${esc(cluster.name)}|${esc(hv.name)}">Edit</button>
            <button class="slim danger" data-rm-hv="${esc(cluster.name)}|${esc(hv.name)}">Remove</button>
          </div></td>
        </tr>`).join("")}</tbody></table>`
    : `<table class="fixed-cols">
        <colgroup><col style="width:150px"><col style="width:190px"><col><col style="width:180px"><col style="width:140px"></colgroup>
        <thead><tr><th>Name</th><th>FQDN</th><th>Connection URI</th><th>NBD</th><th></th></tr></thead>
        <tbody>${cluster.hypervisors.map((hv) => `<tr>
          <td>${esc(hv.name)} <span class="hv-status" data-hv-cluster="${esc(cluster.name)}" data-hv-name="${esc(hv.name)}">${hvStatusPill("checking")}</span></td>
          ${hvCells(hv)}
          <td class="row-actions">
            <div class="actions">
              <button class="slim" data-edit-hv="${esc(cluster.name)}|${esc(hv.name)}">Edit</button>
              <button class="slim danger" data-rm-hv="${esc(cluster.name)}|${esc(hv.name)}">Remove</button>
            </div>
          </td>
        </tr>`).join("")}</tbody></table>`;

  main.innerHTML = `
    <div class="toolbar"><h1>Clusters</h1><span class="spacer"></span>
      ${segmentedHtml("cluster-view", simple)}
      ${clusters.length ? `<button class="slim" id="expand-all">Expand all</button>
      <button class="slim" id="collapse-all">Collapse all</button>` : ""}
      <button class="primary" id="add-cluster">Add cluster…</button></div>
    ${serverCtxHtml()}
    ${pendingKeysBanner(pendingKeys)}
    ${clusters.length ? `<div class="note-line" style="margin-bottom:14px">VM lists are collapsed by default — expand a cluster's <b>VMs</b> section to work with its virtual machines.</div>` : ""}`
    + (clusters.length ? clusters.map((cluster) => `
    <details class="cluster panel" open>
      <summary>
        <span class="fold-caret">▸</span>
        <h2>⬡ ${esc(cluster.name)}</h2>
        <span class="muted small">· ${cluster.hypervisors?.length || 0} hypervisor${cluster.hypervisors?.length === 1 ? "" : "s"} · ${cluster.vms?.length || 0} VM${cluster.vms?.length === 1 ? "" : "s"}</span>
        <span class="spacer"></span>
        <button class="slim" data-add-hv="${esc(cluster.name)}">Add hypervisor…</button>
        <button class="slim" data-add-vm="${esc(cluster.name)}">Add VM…</button>
        <button class="slim danger" data-rm-cluster="${esc(cluster.name)}">Delete cluster…</button>
      </summary>
      <div class="section-head"><span class="sh-title">Hypervisors</span></div>
      ${cluster.hypervisors?.length ? hvTable(cluster) : `<div class="empty">no hypervisors</div>`}
      <details class="subfold">
        <summary><span class="fold-caret">▸</span> VMs (${cluster.vms?.length || 0})</summary>
        <div class="subfold-body">${vmTable(cluster.vms || [], cluster.name)}</div>
      </details>
    </details>`).join("") : `<div class="panel empty">no clusters configured</div>`);

  wireHostkeyButtons();
  wireBackupButtons();
  loadHvStatus(clusters);  // async: fill reachability badges after first paint
  const allVms = clusters.flatMap((c) => (c.vms || []).map((vm) => ({ cluster: c.name, ...vm })));
  wireVmEditButtons(allVms);
  main.querySelectorAll("[data-edit-hv]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const [clusterName, hvName] = btn.dataset.editHv.split("|");
      const cluster = clusters.find((c) => c.name === clusterName);
      const hv = cluster?.hypervisors.find((h) => h.name === hvName);
      if (hv) hypervisorEditDialog(clusterName, hv);
    });
  });
  $("#add-cluster").addEventListener("click", clusterAddDialog);
  wireViewToggle("#cluster-view", clusterView, "nc-cluster-view", (v) => { clusterView = v; renderClusters(); });
  const setAllFolds = (open) =>
    main.querySelectorAll("details.cluster").forEach((d) => { d.open = open; });
  $("#expand-all")?.addEventListener("click", () => setAllFolds(true));
  $("#collapse-all")?.addEventListener("click", () => setAllFolds(false));
  // These buttons live inside the fold <summary>; don't let a click toggle it.
  const noFold = (btn, fn) => btn.addEventListener("click", (e) => {
    e.preventDefault(); e.stopPropagation(); fn();
  });
  main.querySelectorAll("[data-add-hv]").forEach((btn) =>
    noFold(btn, () => hypervisorEditDialog(btn.dataset.addHv, { ...NEW_HYPERVISOR }, true)));
  main.querySelectorAll("[data-add-vm]").forEach((btn) =>
    noFold(btn, () => vmAddDialog(btn.dataset.addVm)));
  main.querySelectorAll("[data-rm-cluster]").forEach((btn) =>
    noFold(btn, () => {
      const cluster = clusters.find((c) => c.name === btn.dataset.rmCluster);
      if (cluster) clusterRemoveDialog(cluster);
    }));
  main.querySelectorAll("[data-rm-hv]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const [clusterName, hvName] = btn.dataset.rmHv.split("|");
      hypervisorRemoveDialog(clusterName, hvName);
    });
  });
  wireVmRemoveButtons(allVms);
}

/* ---------------- VMs ---------------- */

/* Backup / Edit / Remove actions for a VM row (permission-gated) — shared by
 * the cluster fold tables and the VMs page. In all-scope, `server` tags each
 * button with its owning server; the wire* handlers focus it before acting. */
function vmActionsCell(vm, server = null) {
  const srv = server ? ` data-server="${esc(server)}"` : "";
  return `<td class="row-actions" onclick="event.stopPropagation()">
    <div class="actions">
      <button class="slim primary" data-perm="backup.run"${srv} data-backup="${esc(vm.uuid)}">Schedule backup</button>
      <button class="slim" data-perm="inventory.write"${srv} data-edit-vm="${esc(vm.uuid)}">Edit</button>
      <button class="slim danger" data-perm="inventory.write"${srv} data-rm-vm="${esc(vm.uuid)}">Remove</button>
    </div></td>`;
}

function vmTable(vms, clusterName) {
  if (!vms.length) return `<div class="empty">no VMs</div>`;
  if (clusterView === "simple") {
    // Name (no uuid), type and a human-readable schedule; no uuid/rotation.
    return `<table class="fixed-cols">
      <colgroup><col><col style="width:80px"><col><col style="width:220px"></colgroup>
      <thead><tr><th>VM</th><th>Type</th><th>Schedule</th><th></th></tr></thead>
      <tbody>${vms.map((vm) => `
        <tr class="clickable" onclick="location.hash='#/vms/${esc(vm.uuid)}'">
          <td>${esc(vm.name || vm.uuid)}</td>
          <td>${esc(vm.type)}</td>
          <td title="${esc(vm.schedule || "manual")}">${esc(cronShort(vm.schedule))}</td>
          ${vmActionsCell(vm)}
        </tr>`).join("")}</tbody></table>`;
  }
  return `<table class="fixed-cols">
    <colgroup><col><col style="width:80px"><col style="width:150px"><col style="width:130px"><col style="width:220px"></colgroup>
    <thead><tr><th>VM</th><th>Type</th><th>Schedule</th><th>Rotation</th><th></th></tr></thead>
    <tbody>${vms.map((vm) => `
      <tr class="clickable" onclick="location.hash='#/vms/${esc(vm.uuid)}'">
        <td>${vmCell(vm.name, vm.uuid)}</td>
        <td>${esc(vm.type)}</td>
        <td class="mono small">${esc(vm.schedule || "manual")}</td>
        <td class="mono small">${esc(vm.rotation || "—")}</td>
        ${vmActionsCell(vm)}
      </tr>`).join("")}</tbody></table>`;
}

function wireBackupButtons(root = main) {
  root.querySelectorAll("[data-backup]").forEach((btn) => {
    // Opens the shared backup modal with the VM fixed; a data-server tag
    // (all-scope rows) focuses the owning server first.
    btn.addEventListener("click", () => {
      focusServer(btn.dataset.server);
      scheduleDialog({ uuid: btn.dataset.backup });
    });
  });
  gatePerms(root);  // drop action buttons the caller can't use (UX only)
}


/* ---- per-VM retention (override vs fall back to backup.retention) ---- */

function fmtRetention(policy) {
  return policy ? `keep ${policy.count} ${policy.unit}` : "keep forever";
}

/* Unit options come from the pydantic RetentionUnit enum via /ui/schema. */
async function retentionUnits() {
  try {
    await configSchema();
    return schemaDef("RetentionUnit").enum;
  } catch {
    return ["rotations", "days", "weeks", "months"];
  }
}

function retentionFieldHtml(prefix, current, defaultPolicy, units) {
  const override = current != null;
  return `
    <label class="field"><span>Retention</span>
      <select id="${prefix}-ret-mode">
        <option value="default" ${override ? "" : "selected"}>default — ${esc(fmtRetention(defaultPolicy))}</option>
        <option value="custom" ${override ? "selected" : ""}>custom for this VM</option>
      </select></label>
    <div id="${prefix}-ret-fields" style="display:${override ? "flex" : "none"}; gap:10px">
      <label class="field" style="flex:1"><span>Keep count</span>
        <input type="number" id="${prefix}-ret-count" min="1" step="1" value="${esc(current?.count ?? 2)}"></label>
      <label class="field" style="flex:1"><span>Unit</span>
        <select id="${prefix}-ret-unit">
          ${units.map((u) => `<option ${u === (current?.unit || "months") ? "selected" : ""}>${esc(u)}</option>`).join("")}
        </select></label>
    </div>`;
}

function wireRetentionField(backdrop, prefix) {
  const mode = $(`#${prefix}-ret-mode`, backdrop);
  mode.addEventListener("change", () => {
    $(`#${prefix}-ret-fields`, backdrop).style.display =
      mode.value === "custom" ? "flex" : "none";
  });
}

/* null = no override → the server falls back to backup.retention. */
function collectRetention(backdrop, prefix) {
  if ($(`#${prefix}-ret-mode`, backdrop).value !== "custom") return null;
  const count = $(`#${prefix}-ret-count`, backdrop).value;
  return {
    count: count === "" ? null : Number(count),
    unit: $(`#${prefix}-ret-unit`, backdrop).value,
  };
}

/* lz4 compression-level picker (virtnbdbackup --compress=<level>). Only
 * meaningful when the VM's compress checkbox is on; default level is 8. */
function compressLevelFieldHtml(prefix, current) {
  const lvl = current != null ? current : 8;
  const opts = Array.from({ length: 16 }, (_, i) => {
    const v = i + 1;
    const label = v === 1 ? "1 (fastest)" : v === 8 ? "8 (default)" : v === 16 ? "16 (smallest)" : String(v);
    return `<option value="${v}" ${v === lvl ? "selected" : ""}>${label}</option>`;
  }).join("");
  return `<label class="field" id="${prefix}-clevel-row"><span>Compression level (lz4; higher = smaller but slower)</span>
    <select id="${prefix}-clevel">${opts}</select></label>`;
}

/* Show the compression-level row only while the compress toggle is on, and (when
 * editing an existing VM) warn that flipping compression starts a new full chain.
 * `originalCompress` is the VM's saved value; omit it to skip the warning (add). */
function wireCompressToggle(backdrop, prefix, originalCompress) {
  const cb = $(`#${prefix}-compress`, backdrop);
  const row = $(`#${prefix}-clevel-row`, backdrop);
  const warn = $(`#${prefix}-compress-warning`, backdrop);
  const toggle = () => {
    row.hidden = !cb.checked;
    if (warn) warn.hidden = cb.checked === !!originalCompress;
  };
  cb.addEventListener("change", toggle);
  toggle();
}

/* Edit a VM's backup settings — PUT /clusters/{cluster}/vms/{uuid} (full
 * replace; uuid is fixed, the injected `cluster` key is stripped). */
function wireVmEditButtons(vms, root = main) {
  root.querySelectorAll("[data-edit-vm]").forEach((btn) => {
    btn.addEventListener("click", () => {
      focusServer(btn.dataset.server);
      const vm = vms.find((v) => v.uuid === btn.dataset.editVm);
      if (vm) vmEditDialog(vm);
    });
  });
}

async function vmEditDialog(vm) {
  const [backupCfg, units, repositories] = await Promise.all([
    api("/config/backup").catch(() => null),
    retentionUnits(),
    api("/repositories").then((d) => d.repositories || []).catch(() => []),
  ]);
  const repoOptions =
    `<option value="">(default repository)</option>` +
    repositories.map((r) =>
      `<option value="${esc(r.name)}" ${vm.repository === r.name ? "selected" : ""}>` +
      `${esc(r.name)}${r.default ? " · default" : ""}</option>`).join("");
  const backdrop = openModal(`Edit VM ${vm.name || vm.uuid.slice(0, 8)}`, `
    <label class="field"><span>UUID (fixed)</span><span class="mono">${esc(vm.uuid)}</span></label>
    <label class="field"><span>Name</span>
      <input type="text" id="e-name" value="${esc(vm.name || "")}"></label>
    <label class="field"><span>Type</span>
      <select id="e-type">
        <option value="auto" ${vm.type === "auto" ? "selected" : ""}>auto (full + incremental chain)</option>
        <option value="copy" ${vm.type === "copy" ? "selected" : ""}>copy (standalone full)</option>
      </select></label>
    <label class="field"><span>Backup repository (where new backups are written)</span>
      <select id="e-repository">${repoOptions}</select></label>
    ${cronFieldHtml("e-schedule", "Schedule", vm.schedule || "", "0 2 * * *", SCHEDULE_HELP, "schedule")}
    <div id="e-rotation-row">${cronFieldHtml("e-rotation", "Rotation", vm.rotation || "", "0 0 1 * *", ROTATION_HELP, "rotation")}</div>
    <label class="field"><span>Disks (comma-separated target devs, empty = all)</span>
      <input type="text" id="e-disks" class="mono" value="${esc((vm.disks || []).join(", "))}"></label>
    <label class="field"><span>Incremental threshold (e.g. 1MB; skip an inc/diff when less than this changed — fulls always run)</span>
      <input type="text" id="e-threshold" value="${vm.threshold != null ? vm.threshold : ""}"></label>
    ${retentionFieldHtml("e", vm.retention, backupCfg?.retention, units)}
    <label class="check"><input type="checkbox" class="toggle" id="e-compress" ${vm.compress ? "checked" : ""}> compress</label>
    <div class="form-warning" id="e-compress-warning" hidden>Changing compression starts a new full backup chain on the next run — the existing chain can't mix compressed and uncompressed data.</div>
    ${compressLevelFieldHtml("e", vm.compress_level)}
    <label class="check"><input type="checkbox" class="toggle" id="e-raw" ${vm.raw ? "checked" : ""}> include raw (non-qcow2) disks</label>
    <label class="check"><input type="checkbox" class="toggle" id="e-verify" ${vm.verify === false ? "" : "checked"}> verify each backup after it completes</label>
    <div class="form-error" id="e-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Save</button>
    </div>`);
  wireCronField(backdrop, "e-schedule", "schedule");
  wireCronField(backdrop, "e-rotation", "rotation");
  wireRetentionField(backdrop, "e");
  // A copy VM is a standalone full (its own folder per backup) — no rotation.
  const eType = $("#e-type", backdrop);
  const eRotToggle = () => { $("#e-rotation-row", backdrop).hidden = eType.value === "copy"; };
  eType.addEventListener("change", eRotToggle);
  eRotToggle();
  wireCompressToggle(backdrop, "e", vm.compress);
  wireForm(backdrop, async () => {
    const { cluster, ...body } = vm; // model forbids unknown keys
    body.retention = collectRetention(backdrop, "e");
    body.name = $("#e-name", backdrop).value.trim() || null;
    body.type = $("#e-type", backdrop).value;
    body.repository = $("#e-repository", backdrop).value || null;  // null → default
    body.schedule = $("#e-schedule", backdrop).value.trim() || null;
    // copy VMs have no rotation; auto VMs send their cron (blank → server default)
    body.rotation = body.type === "copy" ? null : ($("#e-rotation", backdrop).value.trim() || null);
    body.disks = $("#e-disks", backdrop).value.split(",").map((s) => s.trim()).filter(Boolean);
    body.compress = $("#e-compress", backdrop).checked;
    body.compress_level = body.compress ? Number($("#e-clevel", backdrop).value) : null;
    body.raw = $("#e-raw", backdrop).checked;
    body.verify = $("#e-verify", backdrop).checked;
    const threshold = parseSize($("#e-threshold", backdrop).value);
    if (Number.isNaN(threshold)) throw new Error("invalid incremental threshold (try e.g. 1MB, 2.3GB)");
    body.threshold = threshold;
    await api(`/clusters/${encodeURIComponent(cluster)}/vms/${encodeURIComponent(vm.uuid)}`, { method: "PUT", body });
    backdrop.remove();
    toast(`VM ${body.name || vm.uuid.slice(0, 8)} updated`, "success");
    route();
  });
}

/* Add VMs to a cluster: discover the hypervisors' domains, check the ones to
 * add, give them shared backup properties, POST as one batch. */
async function vmAddDialog(clusterName) {
  const backdrop = openModal(`Add VMs to ${clusterName}`, `<p class="muted">discovering domains on the cluster's hypervisors…</p>`);
  const [backupCfg, units] = await Promise.all([
    api("/config/backup").catch(() => null),
    retentionUnits(),
  ]);
  let data;
  try {
    data = await api(`/clusters/${encodeURIComponent(clusterName)}/discover`);
  } catch (err) {
    data = { domains: [], errors: [err.message] };
  }
  if (!backdrop.isConnected) return; // dialog closed while discovering
  const available = (data.domains || []).filter((d) => !d.configured);

  $(".modal-body", backdrop).innerHTML = `
    ${data.errors?.length ? `<div class="form-error" style="margin:0 0 10px">${data.errors.map((e) => `⚠ ${esc(e)}`).join("<br>")}</div>` : ""}
    ${available.length ? `
      <span class="field-label">Domains not yet configured — check to add</span>
      <div class="domain-list">
        ${available.map((d, i) => `
          <label class="check">
            <input type="checkbox" data-dom="${i}">
            <b>${esc(d.name)}</b>
            <span class="pill ${d.state === "running" ? "pill-running" : "pill-neutral"}">${esc(d.state)}</span>
            <span class="muted small">${esc(d.hypervisor)}</span>
            <span class="mono small muted">${esc(d.uuid)}</span>
          </label>`).join("")}
      </div>`
      : `<p class="muted small">No unconfigured domains were discovered.</p>`}
    <label class="field"><span>Manual UUIDs (comma-separated, optional)</span>
      <input type="text" id="a-uuids" class="mono" autocomplete="off"></label>

    <h2 class="muted small">Shared properties for all added VMs</h2>
    <label class="field"><span>Type</span>
      <select id="a-type">
        <option value="auto">auto (full + incremental chain)</option>
        <option value="copy">copy (standalone full)</option>
      </select></label>
    ${cronFieldHtml("a-schedule", "Schedule", "", "0 2 * * *", SCHEDULE_HELP, "schedule")}
    <div id="a-rotation-row">${cronFieldHtml("a-rotation", "Rotation", "0 0 1 * *", "0 0 1 * *", ROTATION_HELP, "rotation")}</div>
    <label class="field"><span>Incremental threshold (e.g. 1MB; skip an inc/diff when less than this changed — fulls always run)</span>
      <input type="text" id="a-threshold"></label>
    ${retentionFieldHtml("a", null, backupCfg?.retention, units)}
    <label class="check"><input type="checkbox" class="toggle" id="a-compress"> compress</label>
    ${compressLevelFieldHtml("a", null)}
    <label class="check"><input type="checkbox" class="toggle" id="a-raw"> include raw (non-qcow2) disks</label>
    <label class="check"><input type="checkbox" class="toggle" id="a-verify" checked> verify each backup after it completes</label>
    <div class="form-error" id="a-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Add selected</button>
    </div>`;
  wireCronField(backdrop, "a-schedule", "schedule");
  wireCronField(backdrop, "a-rotation", "rotation");
  wireRetentionField(backdrop, "a");
  // A copy VM is a standalone full (its own folder per backup) — no rotation.
  const aType = $("#a-type", backdrop);
  const aRotToggle = () => { $("#a-rotation-row", backdrop).hidden = aType.value === "copy"; };
  aType.addEventListener("change", aRotToggle);
  aRotToggle();
  wireCompressToggle(backdrop, "a");
  wireForm(backdrop, async () => {
    const threshold = parseSize($("#a-threshold", backdrop).value);
    if (Number.isNaN(threshold)) throw new Error("invalid incremental threshold (try e.g. 1MB, 2.3GB)");
    const addType = $("#a-type", backdrop).value;
    const shared = {
      type: addType,
      schedule: $("#a-schedule", backdrop).value.trim() || null,
      rotation: addType === "copy" ? null : ($("#a-rotation", backdrop).value.trim() || null),
      compress: $("#a-compress", backdrop).checked,
      compress_level: $("#a-compress", backdrop).checked ? Number($("#a-clevel", backdrop).value) : null,
      raw: $("#a-raw", backdrop).checked,
      verify: $("#a-verify", backdrop).checked,
      disks: [],
      threshold,
      retention: collectRetention(backdrop, "a"),
    };
    const checked = available.filter((_, i) => $(`[data-dom="${i}"]`, backdrop)?.checked);
    const manual = $("#a-uuids", backdrop).value.split(",").map((s) => s.trim()).filter(Boolean);
    const batch = [
      ...checked.map((d) => ({ uuid: d.uuid, name: d.name, ...shared })),
      ...manual.map((uuid) => ({ uuid, name: null, ...shared })),
    ];
    if (!batch.length) throw new Error("check at least one domain or enter a UUID");
    await api(`/clusters/${encodeURIComponent(clusterName)}/vms`, { method: "POST", body: batch });
    backdrop.remove();
    toast(`${batch.length} VM${batch.length === 1 ? "" : "s"} added to ${clusterName}`, "success");
    route();
  });
}

/* opts.pickServer (all-scope): choose the backup server the cluster lands on. */
function clusterAddDialog(opts = {}) {
  const pick = opts.pickServer && availableServers.length > 1;
  const serverField = pick ? `
    <label class="field"><span>Server</span>
      <select id="c-server">${availableServers.map((s) =>
    `<option value="${esc(s.id)}" ${s.id === currentServer ? "selected" : ""}>${esc(s.label)}</option>`).join("")}</select></label>` : "";
  const backdrop = openModal("Add cluster", `
    ${serverField}
    <label class="field"><span>Name</span>
      <input type="text" id="c-name" placeholder="cluster-a" autocomplete="off"></label>
    <div class="form-error" id="c-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Add cluster</button>
    </div>`);
  wireForm(backdrop, async () => {
    const name = $("#c-name", backdrop).value.trim();
    if (!name) throw new Error("name is required");
    if (pick) focusServer($("#c-server", backdrop).value);
    await api("/clusters", { method: "POST", body: { name, hypervisors: [], vms: [] } });
    backdrop.remove();
    toast(`cluster ${name} added`, "success");
    route();
  });
}

/* Edit (PUT) or add (POST) a hypervisor in a cluster. */
function hypervisorEditDialog(clusterName, hv, isNew = false) {
  const backdrop = openModal(
    isNew ? `Add hypervisor to ${clusterName}` : `Edit hypervisor ${hv.name}`, `
    ${isNew
    ? `<label class="field"><span>Name</span>
          <input type="text" id="h-name" class="mono" placeholder="hv101" autocomplete="off"></label>`
    : `<label class="field"><span>Name (fixed)</span><span class="mono">${esc(hv.name)}</span></label>`}
    <label class="field"><span>FQDN</span>
      <input type="text" id="h-fqdn" class="mono" value="${esc(hv.fqdn || "")}"></label>
    <label class="field"><span>Libvirt URI ({fqdn} substituted; no query params; qemu, qemu+ssh, qemu+tls)</span>
      <input type="text" id="h-uri" class="mono" value="${esc(hv.uri)}"></label>
    <label class="field"><span>NBD IP (empty = use fqdn)</span>
      <input type="text" id="h-nbd-ip" class="mono" value="${esc(hv.nbd_ip || "")}"></label>
    <label class="check"><input type="checkbox" class="toggle" id="h-nbd-tls" ${hv.nbd_tls ? "checked" : ""}> NBD over TLS</label>
    <label class="field"><span>Max concurrent backups (empty = use system default)</span>
      <input type="number" id="h-maxconc" class="mono" step="1" min="1" value="${esc(hv.max_concurrent_backups ?? "")}"></label>
    <div class="form-error" id="h-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Save</button>
    </div>`);
  wireForm(backdrop, async () => {
    const name = isNew ? $("#h-name", backdrop).value.trim() : hv.name;
    if (!name) throw new Error("name is required");
    const fqdn = $("#h-fqdn", backdrop).value.trim();
    const uri = $("#h-uri", backdrop).value.trim();
    const uriError = hypervisorUriError(uri, fqdn);
    if (uriError) throw new Error(uriError);
    const maxconc = $("#h-maxconc", backdrop).value.trim();
    // Spread the current hypervisor first so fields without a form input (and any
    // future field) are preserved through the full-replace PUT, then override.
    const body = { ...hv };
    body.name = name;
    body.fqdn = fqdn;
    body.uri = uri;
    body.nbd_ip = $("#h-nbd-ip", backdrop).value.trim() || null;
    body.nbd_tls = $("#h-nbd-tls", backdrop).checked;
    body.max_concurrent_backups = maxconc ? Number(maxconc) : null;
    const saved = isNew
      ? await api(`/clusters/${encodeURIComponent(clusterName)}/hypervisors`, { method: "POST", body })
      : await api(`/clusters/${encodeURIComponent(clusterName)}/hypervisors/${encodeURIComponent(hv.name)}`, { method: "PUT", body });
    backdrop.remove();
    toast(`hypervisor ${name} ${isNew ? "added" : "updated"}`, "success");
    // The server keyscans a new/changed host; unconfirmed keys need review.
    const pending = saved?.hostkeys?.pending?.length || 0;
    if (pending) toast(`${pending} SSH host key(s) awaiting confirmation`, "info");
    route();
  });
}

const NEW_HYPERVISOR = {
  name: "", fqdn: "", uri: "qemu+ssh://root@{fqdn}/system", nbd_ip: null, nbd_tls: false,
  max_concurrent_backups: null,
};

function hypervisorRemoveDialog(clusterName, hvName) {
  const backdrop = openModal(`Remove hypervisor ${hvName}`, `
    <p>Remove <b class="mono">${esc(hvName)}</b> from cluster <b>${esc(clusterName)}</b>?</p>
    <p class="muted small">Only the config entry is removed — nothing on the host is touched.
    VMs of this cluster stay configured; they just can no longer be discovered or backed up
    via this hypervisor.</p>
    <div class="form-error" id="hr-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go>Remove hypervisor</button>
    </div>`);
  wireForm(backdrop, async () => {
    await api(`/clusters/${encodeURIComponent(clusterName)}/hypervisors/${encodeURIComponent(hvName)}`, { method: "DELETE" });
    backdrop.remove();
    toast(`hypervisor ${hvName} removed`, "success");
    route();
  });
}

/* uuid -> {status, ended_at} for the last backup, from the vm_state read-model
 * (per-cluster /domains). Correct regardless of history depth. */
async function lastBackupByVm(clusterNames) {
  const lists = await Promise.all(
    clusterNames.map((n) =>
      api(`/clusters/${encodeURIComponent(n)}/discover`).catch(() => ({ domains: [] }))
    )
  );
  const map = {};
  for (const dl of lists)
    for (const d of dl.domains || [])
      if (d.last_backup_status)
        map[d.uuid] = { status: d.last_backup_status, ended_at: d.last_backup_at };
  return map;
}

/* Last-backup status cell: outcome pill + when it ended, colored by age. */
function lastBackupCell(job) {
  if (!job) return `<span class="muted">never</span>`;
  const at = job.ended_at || job.started_at;
  const cls = ageClass(at) || "muted";
  return `${pill(job.status)} <span class="${cls} small">${fmtTime(at)}</span>`;
}

/* Cross-server VMs, from the fleet cache's vm_state (protection status), plus
 * each server's orphaned backups (live shared fan-out). Row actions focus the
 * owning server, then reuse the single-server dialogs. */
async function renderVmsAll() {
  let data;
  try { data = await fleet("/vms"); }
  catch (err) { toast(err.message, "error"); data = { vms: [], as_of: {} }; }
  const orphanResults = await fleet("/orphans").then((d) => d.servers || []).catch(() => []);
  const orphans = orphanResults.flatMap((r) =>
    (r.orphans || []).map((o) => ({ server: r.server_id, ...o })));
  const vms = (data.vms || []).slice().sort((a, b) =>
    (a.server_id + a.name).localeCompare(b.server_id + b.name));
  const lastCell = (vm) => vm.last_backup_at
    ? `${pill(vm.last_backup_status || "—")} <span class="small muted">${fmtTime(vm.last_backup_at)}</span>`
    : `<span class="muted">—</span>`;
  main.innerHTML = `
    <div class="toolbar"><h1>VMs</h1><span class="spacer"></span></div>
    ${scopeContextHtml(data.as_of)}
    <div class="panel table-wrap">
      ${vms.length ? `<table>
        <thead><tr><th>Server</th><th>VM</th><th>Cluster · hypervisor</th><th>State</th><th>Last backup</th><th></th></tr></thead>
        <tbody>${vms.map((vm) => `
          <tr class="clickable" onclick="openVm('${esc(vm.server_id)}','${esc(vm.uuid)}')">
            <td class="small">${srvChip(vm.server_id)}</td>
            <td>${vmCell(vm.name, vm.uuid)}</td>
            <td class="small">${esc(vm.cluster || "—")}${vm.hypervisor ? ` · ${esc(vm.hypervisor)}` : ""}</td>
            <td class="small">${esc(vm.state || "—")}</td>
            <td>${lastCell(vm)}</td>
            ${vmActionsCell(vm, vm.server_id)}
          </tr>`).join("")}</tbody></table>`
        : `<div class="empty">no VMs</div>`}
    </div>
    ${orphans.length ? `
    <h2>Orphaned backups (${orphans.length})</h2>
    <p class="muted small">Backups of VMs that were removed from a server's config — still
    restorable and prunable.</p>
    <div class="panel table-wrap">
      <table>
        <thead><tr><th>Server</th><th>VM</th><th>Last cluster</th><th>Deleted</th><th>Chains</th><th>Size</th><th></th></tr></thead>
        <tbody>${orphans.map((o) => `
          <tr class="clickable" onclick="openVm('${esc(o.server)}','${esc(o.uuid)}')">
            <td class="small">${srvChip(o.server)}</td>
            <td>${vmCell(o.name, o.uuid)}</td>
            <td>${esc(o.cluster || "—")}</td>
            <td class="small">${fmtTime(o.deleted_at)}</td>
            <td>${o.chains}</td>
            <td>${fmtBytes(o.size_bytes)}</td>
            <td class="row-actions" onclick="event.stopPropagation()">
              <div class="actions">
                <button class="slim" data-perm="restore.run" data-server="${esc(o.server)}" data-restore-orphan="${esc(o.uuid)}">Restore</button>
                <button class="slim danger" data-perm="catalog.purge" data-server="${esc(o.server)}" data-prune="${esc(o.uuid)}">Prune…</button>
              </div>
            </td>
          </tr>`).join("")}</tbody></table>
    </div>` : ""}`;
  wireBackupButtons();
  // Edit/Remove need the VM's config entry — fetched from the owning server on
  // click (the fleet cache's vm_state rows don't carry schedule/rotation).
  const withConfigVm = (btn, uuid, fn) => btn.addEventListener("click", async () => {
    focusServer(btn.dataset.server);
    const vm = (await fetchAllVms()).vms.find((v) => v.uuid === uuid);
    if (vm) fn(vm);
    else toast("VM not found in the server's config", "error");
  });
  main.querySelectorAll("[data-edit-vm]").forEach((btn) =>
    withConfigVm(btn, btn.dataset.editVm, vmEditDialog));
  main.querySelectorAll("[data-rm-vm]").forEach((btn) =>
    withConfigVm(btn, btn.dataset.rmVm, vmRemoveDialog));
  main.querySelectorAll("[data-restore-orphan]").forEach((btn) =>
    btn.addEventListener("click", async () => {
      focusServer(btn.dataset.server);
      const uuid = btn.dataset.restoreOrphan;
      const [{ clusters }, chains] = await Promise.all([
        fetchAllVms(),
        api(`/backups?uuid=${encodeURIComponent(uuid)}`).then((d) => d.backups || []).catch(() => []),
      ]);
      restoreDialog(uuid, chains, { orphan: true, clusters });
    }));
  main.querySelectorAll("[data-prune]").forEach((btn) =>
    btn.addEventListener("click", () => {
      focusServer(btn.dataset.server);
      const orphan = orphans.find((o) =>
        o.server === btn.dataset.server && o.uuid === btn.dataset.prune);
      pruneOrphanDialog(btn.dataset.prune, orphan?.name);
    }));
  gatePerms();
}

/* Open a VM's detail on its owning server (from the cross-server list). */
window.openVm = (server, uuid) => {
  focusServer(server);
  location.hash = `#/vms/${encodeURIComponent(uuid)}`;
};

async function renderVms() {
  if (isAllScope()) return renderVmsAll();
  const [{ clusters, vms }, orphans, status] = await Promise.all([
    fetchAllVms(),
    api("/orphans").then((d) => d.orphans || []).catch(() => []),
    api("/status").catch(() => null),
  ]);
  const nextRuns = status?.scheduler?.next_runs || {};
  const clusterNames = [...new Set(vms.map((v) => v.cluster))];
  const lastBackup = await lastBackupByVm(clusterNames);
  const simple = vmView === "simple";
  const vmsTable = simple
    ? `<table class="fixed-cols">
        <colgroup><col><col><col style="width:200px"><col style="width:200px"></colgroup>
        <thead><tr><th>VM</th><th>Schedule</th><th>Last backup</th><th></th></tr></thead>
        <tbody>${vms.map((vm) => `
          <tr class="clickable" onclick="location.hash='#/vms/${esc(vm.uuid)}'">
            <td>${esc(vm.name || vm.uuid)}</td>
            <td title="${esc(vm.schedule || "manual")}">${esc(cronShort(vm.schedule))}</td>
            <td>${lastBackupCell(lastBackup[vm.uuid])}</td>
            ${vmActionsCell(vm)}
          </tr>`).join("")}</tbody></table>`
    : `<table class="fixed-cols">
        <colgroup><col><col style="width:130px"><col style="width:80px"><col style="width:150px"><col style="width:200px"><col style="width:150px"><col style="width:200px"></colgroup>
        <thead><tr><th>VM</th><th>Cluster</th><th>Type</th><th>Schedule</th><th>Last backup</th><th>Next backup</th><th></th></tr></thead>
        <tbody>${vms.map((vm) => `
          <tr class="clickable" onclick="location.hash='#/vms/${esc(vm.uuid)}'">
            <td>${vmCell(vm.name, vm.uuid)}</td>
            <td>${esc(vm.cluster)}</td>
            <td>${esc(vm.type)}</td>
            <td class="mono small">${esc(vm.schedule || "manual")}</td>
            <td>${lastBackupCell(lastBackup[vm.uuid])}</td>
            <td class="small">${nextRuns[vm.uuid] ? fmtTime(nextRuns[vm.uuid]) : "—"}</td>
            ${vmActionsCell(vm)}
          </tr>`).join("")}</tbody></table>`;
  main.innerHTML = `
    <div class="toolbar"><h1>VMs</h1><span class="spacer"></span>
      ${segmentedHtml("vm-view", simple)}
    </div>
    ${serverCtxHtml()}
    <div class="panel">
      ${vms.length ? vmsTable : `<div class="empty">no VMs configured</div>`}
    </div>
    ${orphans.length ? `
    <h2>Orphaned backups (${orphans.length})</h2>
    <p class="muted small">Backups of VMs that were removed from the config — still restorable
    and prunable.</p>
    <div class="panel">
      <table>
        <thead><tr><th>VM</th><th>Last cluster</th><th>Deleted</th><th>Chains</th><th>Size</th><th></th></tr></thead>
        <tbody>${orphans.map((o) => `
          <tr class="clickable" onclick="location.hash='#/vms/${esc(o.uuid)}'">
            <td>${vmCell(o.name, o.uuid)}</td>
            <td>${esc(o.cluster || "—")}</td>
            <td class="small">${fmtTime(o.deleted_at)}</td>
            <td>${o.chains}</td>
            <td>${fmtBytes(o.size_bytes)}</td>
            <td class="row-actions" onclick="event.stopPropagation()">
              <div class="actions">
                <button class="slim" data-perm="restore.run" data-restore-orphan="${esc(o.uuid)}">Restore</button>
                <button class="slim danger" data-perm="catalog.purge" data-prune="${esc(o.uuid)}">Prune…</button>
              </div>
            </td>
          </tr>`).join("")}</tbody></table>
    </div>` : ""}`;
  wireBackupButtons();
  wireVmEditButtons(vms);
  wireVmRemoveButtons(vms);
  wireOrphanButtons(orphans, clusters);
  wireViewToggle("#vm-view", vmView, "nc-vm-view", (v) => { vmView = v; renderVms(); });
}

/* Restore/Prune buttons on orphan rows (VMs + Storage pages). */
function wireOrphanButtons(orphans, clusters, root = main) {
  root.querySelectorAll("[data-restore-orphan]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const uuid = btn.dataset.restoreOrphan;
      const chains = await api(`/backups?uuid=${encodeURIComponent(uuid)}`).then((d) => d.backups || []).catch(() => []);
      restoreDialog(uuid, chains, { orphan: true, clusters });
    });
  });
  root.querySelectorAll("[data-prune]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const orphan = orphans.find((o) => o.uuid === btn.dataset.prune);
      pruneOrphanDialog(btn.dataset.prune, orphan?.name);
    });
  });
  gatePerms(root);  // drop restore/prune buttons the caller can't use (UX only)
}

/* ---------------- VM detail ---------------- */

async function renderVmDetail(uuid) {
  const { clusters, vms } = await fetchAllVms();
  const vm = vms.find((v) => v.uuid === uuid);
  const [storage, chains, jobs, orphans, backupCfg] = await Promise.all([
    api(`/vms/${encodeURIComponent(uuid)}/storage`).catch(() => null),
    api(`/backups?uuid=${encodeURIComponent(uuid)}`).then((d) => d.backups || []).catch(() => []),
    api(`/jobs?uuid=${encodeURIComponent(uuid)}&limit=15`).then((d) => d.jobs || []).catch(() => []),
    vm ? Promise.resolve([]) : api("/orphans").then((d) => d.orphans || []).catch(() => []),
    vm ? api("/config/backup").catch(() => null) : Promise.resolve(null),
  ]);
  const cluster = clusters.find((c) => c.name === vm?.cluster);
  const orphan = vm ? null : orphans.find((o) => o.uuid === uuid) || null;
  const canRestore = Boolean(vm) || (orphan && chains.length);

  main.innerHTML = `
    <h1><span class="crumb"><a href="#/vms" style="color:inherit">VMs</a> / </span>${esc(vm?.name || orphan?.name || uuid)}
      ${orphan ? `<span class="pill pill-cancelling">orphaned</span>` : ""}</h1>
    <div class="panel">
      <div class="toolbar" style="margin-bottom:0">
        <dl class="kv" style="flex:1">
          <dt>UUID</dt><dd class="mono">${esc(uuid)}</dd>
          <dt>Backup server</dt><dd>${esc(currentServerInfo()?.label || currentServer || "—")}
            ${currentServerInfo()?.url ? `<span class="muted mono small">${esc(currentServerInfo().url)}</span>` : ""}</dd>
          ${orphan ? `
          <dt>Last cluster</dt><dd>${esc(orphan.cluster || "unknown")}</dd>
          <dt>Deleted</dt><dd>${fmtTime(orphan.deleted_at)}</dd>` : `
          <dt>Cluster</dt><dd>${esc(vm?.cluster || "not in config")}</dd>
          <dt>Type / schedule</dt><dd>${esc(vm?.type || "—")} · <span class="mono">${esc(vm?.schedule || "manual")}</span></dd>
          <dt>Retention</dt><dd>${vm?.retention
      ? `${esc(fmtRetention(vm.retention))} <span class="muted small">(this VM)</span>`
      : backupCfg
        ? `${esc(fmtRetention(backupCfg.retention))} <span class="muted small">(default)</span>`
        : "—"}</dd>`}
          <dt>Storage used</dt><dd>${fmtBytes(storage?.used_bytes)}</dd>
          <dt>Last backup</dt><dd id="vm-last-backup" class="muted">—</dd>
          <dt>Last verify</dt><dd id="vm-last-verify" class="muted">—</dd>
          <dt>Success rate</dt><dd id="vm-success" class="muted">—</dd>
          <dt>Compression</dt><dd id="vm-compression" class="muted">—</dd>
          ${orphan ? "" : `<dt>Location</dt><dd id="vm-location" class="muted">unknown — <a href="#" id="locate-link">locate</a></dd>`}
        </dl>
        <div class="actions" style="align-self:flex-start">
          <button class="primary" data-backup="${esc(uuid)}" ${vm ? "" : "disabled"}>Schedule backup</button>
          <button id="restore-btn" ${canRestore ? "" : "disabled"}>Restore…</button>
          <button data-edit-vm="${esc(uuid)}" ${vm ? "" : "disabled"}>Edit…</button>
          ${vm ? `<button class="danger" data-rm-vm="${esc(uuid)}">Remove…</button>` : ""}
          ${orphan ? `<button class="danger" id="prune-btn">Prune all backups…</button>` : ""}
        </div>
      </div>
    </div>

    ${cluster?.hypervisors?.length ? `
    <h2>Connection <span class="muted small">— how ${esc(currentServerInfo()?.label || "the backup server")} reaches this VM's cluster</span></h2>
    <div class="panel">
      <table>
        <thead><tr><th>Hypervisor</th><th>FQDN</th><th>Connection URI</th><th>NBD</th></tr></thead>
        <tbody>${cluster.hypervisors.map((hv) => `<tr>
          <td>${esc(hv.name)}</td>
          ${hvCells(hv)}
        </tr>`).join("")}</tbody>
      </table>
    </div>` : ""}

    <h2>Backups (${chains.length} chain${chains.length === 1 ? "" : "s"})</h2>
    <div class="panel" id="chains-panel">
      ${chains.length ? chains.map((c) => chainRow(uuid, c)).join("") : `<div class="empty">no backups on disk</div>`}
    </div>

    <h2>Trends</h2>
    <div class="panel chart-grid" id="vm-metrics"><div class="empty">loading…</div></div>

    <h2>Jobs</h2>
    <div class="panel">${jobsTable(jobs)}</div>`;

  loadVmCharts(uuid);
  loadVmHealth(uuid);
  wireBackupButtons();
  $("#locate-link")?.addEventListener("click", async (e) => {
    e.preventDefault();
    const target = $("#vm-location");
    target.textContent = "locating…";
    try {
      const loc = await api(`/vms/${encodeURIComponent(uuid)}/location`);
      target.innerHTML = `<b>${esc(loc.hypervisor)}</b> · ${esc(loc.name)} · ${esc(loc.state)}`;
      target.classList.remove("muted");
    } catch (err) {
      target.textContent = `locate failed: ${err.message}`;
    }
  });
  $("#restore-btn")?.addEventListener("click", () => {
    if (orphan) {
      restoreDialog(uuid, chains, { orphan: true, clusters });
    } else {
      restoreDialog(uuid, chains, { clusters, defaultCluster: vm.cluster });
    }
  });
  $("#prune-btn")?.addEventListener("click", () => pruneOrphanDialog(uuid, orphan?.name));

  wireVmEditButtons(vms);
  wireVmRemoveButtons(vms);

  // chain delete from the summary row (don't toggle the <details>)
  main.querySelectorAll("[data-del-chain]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const node = btn.closest("details.chain");
      deleteChainDialog(uuid, node.dataset.rotation, node.dataset.chain);
    });
  });

  // verify a chain in place (virtnbdrestore -o verify), then follow the job
  main.querySelectorAll("[data-verify-chain]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.preventDefault();
      e.stopPropagation();
      const node = btn.closest("details.chain");
      try {
        const job = await api(`/vms/${encodeURIComponent(uuid)}/verify`, {
          method: "POST",
          body: { rotation: node.dataset.rotation, chain: node.dataset.chain },
        });
        toast(`verify queued (${job.id.slice(0, 8)})`, "success");
        location.hash = `#/jobs/${job.id}`;
      } catch (err) {
        toast(err.message, "error");
      }
    });
  });

  // open a read-only mount of a chain to browse/download files
  main.querySelectorAll("[data-browse-chain]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const node = btn.closest("details.chain");
      mountDialog(uuid, node.dataset.rotation, node.dataset.chain);
    });
  });

  // expandable chain details + delete
  main.querySelectorAll("details.chain").forEach((node) => {
    node.addEventListener("toggle", async () => {
      const body = $(".chain-body", node);
      if (!node.open || body.dataset.loaded) return;
      body.dataset.loaded = "1";
      try {
        const detail = await api(`/vms/${encodeURIComponent(uuid)}/backups/${encodeURIComponent(node.dataset.rotation)}/${encodeURIComponent(node.dataset.chain)}`);
        body.innerHTML = `
          <table class="small"><thead><tr><th>File</th><th>Size</th></tr></thead>
          <tbody>${detail.files.map((f) => `<tr><td class="mono">${esc(f.name)}</td><td>${fmtBytes(f.size_bytes)}</td></tr>`).join("")}</tbody></table>
          ${detail.dump ? `<h2 class="muted small">virtnbdrestore dump</h2><pre class="json">${esc(detail.dump)}</pre>` : ""}
          <button class="slim danger" style="margin-top:8px" data-del>Delete chain…</button>`;
        $("[data-del]", body).onclick = () => deleteChainDialog(uuid, node.dataset.rotation, node.dataset.chain);
      } catch (err) {
        body.innerHTML = `<span class="muted">${esc(err.message)}</span>`;
      }
    });
  });
}

function chainRow(uuid, chain) {
  return `<details class="chain" data-rotation="${esc(chain.rotation)}" data-chain="${esc(chain.chain)}">
    <summary>
      <span class="mono">${esc(chain.rotation)} / <b>${esc(chain.chain)}</b></span>
      <span class="muted small">${chain.points} point${chain.points === 1 ? "" : "s"}</span>
      <span class="muted small">${fmtBytes(chain.size_bytes)}</span>
      <span class="muted small">modified ${fmtTime(chain.modified)}</span>
      <span style="flex:1"></span>
      <button class="slim" data-browse-chain>Browse files…</button>
      <button class="slim" data-verify-chain>Verify</button>
      <button class="slim danger" data-del-chain>Delete…</button>
    </summary>
    <div class="chain-body"><span class="muted small">loading…</span></div>
  </details>`;
}

/* Open a read-only mount of a chain: pick a disk (if several) and a restore
 * point, then map it and jump to the file browser. Reuses the chain-detail
 * endpoint (which already returns disks + restore_points). */
async function mountDialog(uuid, rotation, chain) {
  let detail;
  try {
    detail = await api(`/vms/${encodeURIComponent(uuid)}/backups/${encodeURIComponent(rotation)}/${encodeURIComponent(chain)}`);
  } catch (err) {
    return toast(err.message, "error");
  }
  const disks = detail.disks || [];
  const points = detail.restore_points || [];
  const pointTimes = detail.restore_point_times || {};
  const backdrop = openModal("Browse backup files", `
    <p>Mount <b class="mono">${esc(rotation)}/${esc(chain)}</b> read-only to browse and download files.</p>
    ${disks.length > 1 ? `<label class="field"><span>Disk</span>
      <select id="mount-disk">${disks.map((d) => `<option value="${esc(d)}">${esc(d)}</option>`).join("")}</select></label>` : ""}
    <label class="field"><span>Restore point</span>
      <select id="mount-point">${restorePointOptions(points, pointTimes)}</select></label>
    <div class="form-error" id="mount-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Open mount</button>
    </div>`);
  wireForm(backdrop, async () => {
    const go = $("[data-go]", backdrop);
    go.disabled = true;
    go.textContent = "Mapping…";
    try {
      const m = await api("/mounts", {
        method: "POST",
        body: {
          uuid, rotation, chain,
          point: $("#mount-point", backdrop).value || null,
          disk: disks.length > 1 ? $("#mount-disk", backdrop).value : null,
        },
      });
      backdrop.remove();
      location.hash = `#/jobs/${encodeURIComponent(m.id)}`;
    } catch (err) {
      go.disabled = false;
      go.textContent = "Open mount";
      throw err;  // → #mount-error via wireForm
    }
  });
}

/* A mount rendered as a job: the standard job layout (status / commands /
 * output) plus a special "ready" section — the read-only file browser — shown
 * while the mount is mapped. Reached via #/jobs/{id} like any job. A mount is a
 * first-class job row now, so a finished/failed/interrupted one still replays
 * its persisted commands + log here even after its live session is gone (after
 * an idle reap or a service restart). `job` is the /jobs/{id} record. */
async function renderMountJob(job) {
  const uuid = job.uuid;
  const mountId = job.id;
  await loadVmNames();  // so a deep-linked mount can still show the VM name
  const vmName = vmNames[uuid] || uuid;

  // The in-memory mount session, if it's still around, drives live output +
  // browsing + close; once it's gone we fall back to the persisted job record
  // and on-disk log (streamed via the generic /jobs replay), so nothing 404s.
  const live = await api(`/mounts/${encodeURIComponent(mountId)}`).catch(() => null);
  const sessionAlive = Boolean(live);
  let status = live?.status || job.status;
  const isLiveStatus = (s) => s === "mapping" || s === "ready";

  main.innerHTML = `
    <h1><span class="crumb"><a href="#/jobs" style="color:inherit">Jobs</a> / </span><span class="mono">${esc(mountId.slice(0, 8))}</span></h1>
    <div class="panel">
      <div class="toolbar" style="margin-bottom:0">
        <dl class="kv" style="flex:1" id="job-kv"></dl>
        <div class="actions" style="align-self:flex-start">
          <button class="danger" id="close-mount">Close mount</button>
        </div>
      </div>
    </div>
    <div id="mount-files"></div>
    <h2>Executed commands</h2>
    <div class="log" id="mount-commands"></div>
    <h2>Output ${sessionAlive && isLiveStatus(status) ? '<span class="pill pill-running">live</span>' : ""}
      <span class="muted small">— virtnbdmap / mount</span></h2>
    <div class="log" id="mount-log"></div>`;

  const kv = $("#job-kv");
  function renderKv() {
    const err = live?.error || job.error;
    kv.innerHTML = `
      <dt>Status</dt><dd>${pill(status)}${err ? ` <span class="small" style="color:var(--err)">${esc(err)}</span>` : ""}</dd>
      <dt>Kind / level</dt><dd>mount · ${esc(job.level || "—")}</dd>
      <dt>VM</dt><dd><a href="#/vms/${esc(uuid)}" class="mono">${esc(vmName)}</a></dd>
      ${live ? `<dt>Chain</dt><dd class="mono">${esc(live.rotation)}/${esc(live.chain)}</dd>` : ""}
      ${live ? `<dt>Device</dt><dd class="mono" id="mount-device">${esc(live.device)}</dd>` : ""}
      <dt>Created</dt><dd>${fmtTime(job.created_at)}</dd>
      <dt>Started / ended</dt><dd>${fmtTime(job.started_at)} → ${fmtTime(job.ended_at)} (${elapsedHtml(job.started_at, job.ended_at)})</dd>`;
  }
  const closeBtn = $("#close-mount");
  const refreshCloseBtn = () => {
    // Closing (tearing down the device) only makes sense while the session is
    // live; a finished/interrupted mount has nothing to close.
    closeBtn.disabled = !(sessionAlive && isLiveStatus(status));
  };
  renderKv();
  refreshCloseBtn();

  const cmdNode = $("#mount-commands");
  const addCommand = (c) => {
    const d = document.createElement("div"); d.className = "cmd"; d.textContent = c;
    cmdNode.appendChild(d);
  };

  const { appendLine, showProgress } = logView($("#mount-log"));

  const dlBase = `${serverBase()}/api/v1/mounts/${encodeURIComponent(mountId)}/download`;

  // The file browser is a lazy-loaded checkbox tree. Folders expand in place
  // (children fetched on first open via /ls); files and folders can be checked,
  // and "Download selected" fetches the checked set as one .tar.gz (a single
  // checked file streams as-is). Checking a folder selects its whole subtree —
  // the server recurses — so the download set is the top-most checked nodes.
  function showFiles() {
    if ($("#file-tree")) return;  // already rendered
    $("#mount-files").innerHTML = `
      <div class="toolbar" style="margin-bottom:8px">
        <h2>Files</h2>
        <span class="spacer"></span>
        <span class="muted small" id="sel-count">nothing selected</span>
        <button class="slim primary" id="dl-selected" disabled>Download selected</button>
      </div>
      <div class="panel"><ul class="file-tree" id="file-tree"><li class="muted small">loading…</li></ul></div>`;

    const treeEl = $("#file-tree");
    const countEl = $("#sel-count");
    const dlBtn = $("#dl-selected");
    const roots = [];  // top-level nodes (the mounted filesystems)

    const lsUrl = (path) =>
      `/mounts/${encodeURIComponent(mountId)}/ls?path=${encodeURIComponent(path)}`;

    // A node counts toward the download set when it's fully checked and no
    // ancestor is. Folders download recursively, so an unexpanded checked folder
    // still covers everything beneath it — the set is the top-most checked nodes.
    const selectedPaths = () => {
      const out = [];
      const walk = (nodes) => {
        for (const n of nodes) {
          if (n.checked && !n.indeterminate) { out.push(n.path); continue; }
          if (n.children) walk(n.children);
        }
      };
      walk(roots);
      return out;
    };
    const refreshSelection = () => {
      const paths = selectedPaths();
      countEl.textContent = paths.length
        ? `${paths.length} item${paths.length === 1 ? "" : "s"} selected`
        : "nothing selected";
      dlBtn.disabled = paths.length === 0;
    };

    dlBtn.onclick = () => {
      const paths = selectedPaths();
      if (!paths.length) return;
      const qs = paths.map((p) => `path=${encodeURIComponent(p)}`).join("&");
      // Trigger the browser download (server sets the attachment filename).
      const a = document.createElement("a");
      a.href = `${dlBase}?${qs}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
    };

    const applyCb = (n) => {
      if (!n.cb) return;
      n.cb.checked = n.checked;
      n.cb.indeterminate = n.indeterminate;
    };
    const setSubtree = (n, val) => {
      n.checked = val; n.indeterminate = false; applyCb(n);
      if (n.children) for (const c of n.children) setSubtree(c, val);
    };
    const refreshAncestors = (n) => {
      let p = n.parent;
      while (p) {
        const kids = p.children || [];
        const all = kids.length > 0 && kids.every((c) => c.checked && !c.indeterminate);
        const none = kids.every((c) => !c.checked && !c.indeterminate);
        p.checked = all;
        p.indeterminate = !all && !none;
        applyCb(p);
        p = p.parent;
      }
    };
    const toggle = (n, val) => {
      setSubtree(n, val);
      refreshAncestors(n);
      refreshSelection();
    };

    const mkNode = (e, parent) => ({
      name: e.name, type: e.type, size: e.size, modified: e.modified,
      path: parent ? `${parent.path}/${e.name}` : e.name,
      checked: parent ? parent.checked : false, indeterminate: false,
      loaded: false, children: null, parent, cb: null,
    });

    async function loadChildren(node) {
      const data = await api(lsUrl(node.path));
      node.children = data.entries.map((e) => mkNode(e, node));
      node.loaded = true;
    }

    const renderInto = (ul, nodes) => {
      ul.innerHTML = "";
      for (const n of nodes) ul.appendChild(renderNode(n));
    };

    function renderNode(n) {
      const li = document.createElement("li");
      li.className = "tree-node";
      const row = document.createElement("div");
      row.className = "tree-row";

      const caret = document.createElement("span");
      caret.className = "tree-caret";
      caret.textContent = n.type === "dir" ? "▸" : "";

      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.className = "tree-cb";
      cb.disabled = n.type === "other";
      cb.checked = n.checked;
      cb.indeterminate = n.indeterminate;
      n.cb = cb;
      cb.addEventListener("change", () => toggle(n, cb.checked));

      const icon = n.type === "dir" ? "📁" : n.type === "file" ? "📄" : "🔗";
      const label = document.createElement("span");
      label.className = "tree-label" + (n.type === "dir" ? " clickable" : "");
      label.innerHTML = `${icon} ${esc(n.name)}` +
        (n.type === "file" && n.size != null
          ? ` <span class="muted small">${esc(fmtBytes(n.size))}</span>` : "");

      const childrenUl = document.createElement("ul");
      childrenUl.className = "tree-children";
      childrenUl.hidden = true;

      const expand = async () => {
        if (n.type !== "dir") return;
        n.expanded = !n.expanded;
        caret.textContent = n.expanded ? "▾" : "▸";
        childrenUl.hidden = !n.expanded;
        if (n.expanded && !n.loaded) {
          childrenUl.innerHTML = `<li class="muted small">loading…</li>`;
          try {
            await loadChildren(n);
            renderInto(childrenUl, n.children);
          } catch (err) {
            childrenUl.innerHTML = `<li class="empty">${esc(err.message)}</li>`;
          }
        }
      };
      caret.addEventListener("click", expand);
      if (n.type === "dir") label.addEventListener("click", expand);

      row.append(caret, cb, label);
      li.append(row, childrenUl);
      return li;
    }

    // Root entries = the mounted filesystems (ls of "").
    (async () => {
      try {
        const data = await api(lsUrl(""));
        for (const e of data.entries) roots.push(mkNode(e, null));
        if (!roots.length) { treeEl.innerHTML = `<li class="empty">no browsable files</li>`; return; }
        renderInto(treeEl, roots);
      } catch (err) {
        treeEl.innerHTML = `<li class="empty">${esc(err.message)}</li>`;
      }
    })();
  }

  async function showError() {
    if ($("#mount-error")) return;
    $("#mount-files").innerHTML = `<h2>Error</h2>
      <div class="log"><pre id="mount-error" style="color:var(--err); white-space:pre-wrap; margin:0"></pre></div>`;
    const fresh = await api(`/mounts/${encodeURIComponent(mountId)}`).catch(() => null);
    if (fresh?.device && $("#mount-device")) $("#mount-device").textContent = fresh.device;
    $("#mount-error").textContent = fresh?.error || live?.error || job.error || "mount failed";
  }

  closeBtn.onclick = async () => {
    if (!confirm("Close this mount? Any in-progress downloads will be interrupted.")) return;
    try {
      await api(`/mounts/${encodeURIComponent(mountId)}`, { method: "DELETE" });
      toast("mount closed", "success");
      route();  // re-render as a finished job: status "closed" + its persisted log
    } catch (err) {
      toast(err.message, "error");
    }
  };

  // Live mounts stream from the mount session (command/line/progress + terminal
  // status); once the session is gone we replay the persisted commands + log via
  // the same /jobs stream every finished job uses. The event shape is identical.
  const streamUrl = sessionAlive
    ? `${serverBase()}/api/v1/mounts/${encodeURIComponent(mountId)}/stream`
    : `${serverBase()}/api/v1/jobs/${encodeURIComponent(mountId)}/stream`;
  const source = new EventSource(streamUrl);
  onCleanup(() => source.close());
  source.onmessage = (msg) => {
    let ev; try { ev = JSON.parse(msg.data); } catch { return; }
    if (ev.type === "line") appendLine(ev.data);
    else if (ev.type === "progress") showProgress(ev.data);
    else if (ev.type === "command") addCommand(ev.data);
    else if (ev.type === "status") {
      status = ev.data;
      renderKv();
      refreshCloseBtn();
      if (ev.data === "ready" && sessionAlive) showFiles();
      else if (ev.data === "failed" || ev.data === "interrupted") showError();
    }
  };
  source.onerror = () => source.close();  // don't auto-reconnect (would re-replay)
}

function deleteChainDialog(uuid, rotation, chain) {
  const backdrop = openModal("Delete backup chain", `
    <p>Delete chain <b class="mono">${esc(rotation)}/${esc(chain)}</b> of
    <span class="mono">${esc(uuid)}</span> — a full backup and all its increments.</p>
    <p class="muted small">The server refuses deletion unless it is forced
    (and always refuses while a job is running for this VM).</p>
    <label class="check"><input type="checkbox" id="force-delete"> force deletion</label>
    <div class="form-error" id="del-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go>Delete chain</button>
    </div>`);
  wireForm(backdrop, async () => {
    const force = $("#force-delete", backdrop).checked;
    await api(`/vms/${encodeURIComponent(uuid)}/backups/${encodeURIComponent(rotation)}/${encodeURIComponent(chain)}?force=${force}`, { method: "DELETE" });
    backdrop.remove();
    toast(`chain ${rotation}/${chain} deleted`, "success");
    route();
  });
}

/* Remove a VM from config: the server trims its backups to the newest chain,
 * which stays on disk as an orphan. */
function vmRemoveDialog(vm) {
  const backdrop = openModal(`Remove VM ${vm.name || vm.uuid.slice(0, 8)}`, `
    <p>Remove <b>${esc(vm.name || vm.uuid)}</b> from cluster <b>${esc(vm.cluster)}</b>?</p>
    <p class="muted small">Its backups are trimmed to the <b>newest chain</b>, which stays on
    disk as an <i>orphaned backup</i> — still visible, restorable and prunable later. All
    older chains are deleted now. Refused while a job is running for this VM.</p>
    <div class="form-error" id="vr-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go>Remove VM</button>
    </div>`);
  wireForm(backdrop, async () => {
    await api(`/clusters/${encodeURIComponent(vm.cluster)}/vms/${encodeURIComponent(vm.uuid)}`, { method: "DELETE" });
    backdrop.remove();
    toast(`VM ${vm.name || vm.uuid.slice(0, 8)} removed — newest chain kept as orphan`, "success");
    route();
  });
}

function wireVmRemoveButtons(vms, root = main) {
  root.querySelectorAll("[data-rm-vm]").forEach((btn) => {
    btn.addEventListener("click", () => {
      focusServer(btn.dataset.server);
      const vm = vms.find((v) => v.uuid === btn.dataset.rmVm);
      if (vm) vmRemoveDialog(vm);
    });
  });
}

/* Prune an orphan: delete ALL of its backups incl. the {uuid} dir. Typed
 * confirmation (first 8 uuid chars) since this is irreversible. */
function pruneOrphanDialog(uuid, name) {
  const confirmation = uuid.slice(0, 8);
  const backdrop = openModal(`Prune all backups of ${name || confirmation}`, `
    <p>This permanently deletes <b>every backup</b> of
    <b>${esc(name || uuid)}</b> <span class="mono small">(${esc(uuid)})</span> —
    the orphan disappears entirely. There is no undo.</p>
    <label class="field"><span>Type <b class="mono">${esc(confirmation)}</b> to confirm</span>
      <input type="text" id="prune-confirm" class="mono" autocomplete="off"></label>
    <div class="form-error" id="prune-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go disabled>Prune everything</button>
    </div>`);
  wireTypedConfirm(backdrop, "#prune-confirm", confirmation);
  wireForm(backdrop, async () => {
    await api(`/vms/${encodeURIComponent(uuid)}/backups?force=true`, { method: "DELETE" });
    backdrop.remove();
    toast(`orphan ${name || confirmation} pruned`, "success");
    location.hash = "#/vms";
    route();
  });
}

/* Delete a whole cluster: every VM in it is trimmed to its newest chain and
 * orphaned. Typed confirmation (the cluster name). */
function clusterRemoveDialog(cluster) {
  const vmCount = (cluster.vms || []).length;
  const backdrop = openModal(`Delete cluster ${cluster.name}`, `
    <p>Delete cluster <b>${esc(cluster.name)}</b>
    (${cluster.hypervisors?.length || 0} hypervisor(s), ${vmCount} VM(s))?</p>
    <p class="muted small">Every VM's backups are trimmed to the <b>newest chain</b> and kept
    on disk as <i>orphaned backups</i> (restorable, prunable). Older chains are deleted now.
    Refused while any of its VMs has a running job.</p>
    <label class="field"><span>Type the cluster name to confirm</span>
      <input type="text" id="cr-confirm" class="mono" placeholder="${esc(cluster.name)}" autocomplete="off"></label>
    <div class="form-error" id="cr-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go disabled>Delete cluster</button>
    </div>`);
  wireTypedConfirm(backdrop, "#cr-confirm", cluster.name);
  wireForm(backdrop, async () => {
    await api(`/clusters/${encodeURIComponent(cluster.name)}`, { method: "DELETE" });
    backdrop.remove();
    toast(`cluster ${cluster.name} deleted — its VMs' backups are now orphans`, "success");
    route();
  });
}

/* opts: { clusters (all clusters, for the target selectors), defaultCluster
 * (preselected cluster name), orphan (VM not in config → a cluster must be
 * chosen explicitly) }. */
function restoreDialog(uuid, chains, opts = {}) {
  // Cluster + hypervisor are both selectable so a VM can be restored onto a
  // different cluster than its own. Default = the VM's current cluster (a
  // placeholder for orphans, which have none). "auto" (resolve the current
  // owner via discovery) is only offered on the VM's own cluster; on any other
  // cluster the VM isn't defined, so a hypervisor must be picked explicitly.
  const clusters = opts.clusters || [];
  const hypervisorsOf = (name) =>
    clusters.find((c) => c.name === name)?.hypervisors || [];
  const autoAllowed = (name) => Boolean(name) && name === opts.defaultCluster;
  const clusterOptions = (opts.orphan
    ? `<option value="">— choose a cluster —</option>` : "")
    + clusters.map((c) =>
      `<option value="${esc(c.name)}"${c.name === opts.defaultCluster ? " selected" : ""}>${esc(c.name)}</option>`
    ).join("");
  const targetOptionsFor = (clusterName) =>
    (autoAllowed(clusterName)
      ? `<option value="">auto (current owner)</option>`
      : `<option value="">— choose a hypervisor —</option>`)
    + hypervisorsOf(clusterName).map((hv) =>
      `<option value="${esc(hv.name)}">${esc(hv.name)}</option>`).join("");
  const backdrop = openModal(opts.orphan ? "Restore orphaned VM" : "Restore VM", `
    ${opts.orphan ? `<p class="muted small">This VM is no longer in the config; pick the
      cluster and hypervisor to restore onto explicitly.</p>` : ""}
    <label class="field"><span>Restore from</span>
      <select id="r-chain">
        <option value="">latest chain</option>
        ${chains.map((c) => `<option value="${esc(c.rotation)}|${esc(c.chain)}">${esc(c.rotation)} / ${esc(c.chain)}</option>`).join("")}
      </select>
    </label>
    <label class="field" id="r-until-field"><span>Restore up to (point in time)</span>
      <select id="r-until"></select>
    </label>
    <label class="field"><span>Target cluster${opts.orphan ? " (required)" : ""}</span>
      <select id="r-cluster">${clusterOptions}</select>
    </label>
    <label class="field"><span>Target hypervisor</span>
      <select id="r-target">${targetOptionsFor(opts.orphan ? "" : opts.defaultCluster)}</select>
    </label>
    <label class="field"><span>Storage pool (images restore into &lt;pool&gt;/${esc(uuid.slice(0, 8))}…)</span>
      <select id="r-pool"><option value="">loading pools…</option></select>
    </label>
    <label class="field"><span>Mode</span>
      <select id="r-mode">
        <option value="define">define (restore + define as new domain)</option>
        <option value="files_only">files only</option>
      </select>
    </label>
    <label class="check"><input type="checkbox" class="toggle" id="r-redefine"> redefine over the original domain name</label>
    <div class="field" id="r-disks-field">
      <span>Disks to restore (files-only; none checked = all)</span>
      <div id="r-disks" class="domain-list"></div>
    </div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Start restore</button>
    </div>`);
  // Point-in-time: populate the "restore up to" list from the selected chain's
  // restore points (newest-first list → "latest chain" is chains[0]). Hidden
  // for single-backup chains (no intermediate point to choose).
  const chainByKey = new Map(chains.map((c) => [`${c.rotation}|${c.chain}`, c]));
  const selectedChain = () => {
    const v = $("#r-chain", backdrop).value;
    return v ? chainByKey.get(v) : chains[0];
  };
  const populateUntil = () => {
    const chain = selectedChain();
    const points = chain?.restore_points || [];
    $("#r-until", backdrop).innerHTML = restorePointOptions(
      points,
      chain?.restore_point_times,
    );
    $("#r-until-field", backdrop).style.display = points.length ? "" : "none";
  };
  populateUntil();
  // Per-disk file restore: a multi-select of the selected chain's disks, shown
  // only in files-only mode (a define restore always does the whole domain).
  const populateDisks = () => {
    const filesOnly = $("#r-mode", backdrop).value === "files_only";
    const disks = selectedChain()?.disks || [];
    $("#r-disks", backdrop).innerHTML = disks.map((d) =>
      `<label class="check"><input type="checkbox" data-disk="${esc(d)}" checked> <span class="mono">${esc(d)}</span></label>`
    ).join("");
    $("#r-disks-field", backdrop).style.display = filesOnly && disks.length ? "" : "none";
  };
  populateDisks();
  $("#r-mode", backdrop).addEventListener("change", populateDisks);
  $("#r-chain", backdrop).addEventListener("change", () => { populateUntil(); populateDisks(); });
  // Rebuild the hypervisor list from the chosen cluster whenever it changes.
  const clusterSel = $("#r-cluster", backdrop);
  const targetSel = $("#r-target", backdrop);
  clusterSel.addEventListener("change", () => {
    targetSel.innerHTML = targetOptionsFor(clusterSel.value);
    loadPools();
  });
  // Storage pools live on the target hypervisor, so (re)load them whenever the
  // cluster or hypervisor changes. Only the pools the API returns (filesystem-
  // backed) are valid restore targets — arbitrary paths are no longer accepted.
  const poolSel = $("#r-pool", backdrop);
  const loadPools = async () => {
    const clusterName = clusterSel.value;
    const target = targetSel.value;
    if (!clusterName) {
      poolSel.innerHTML = `<option value="">— choose a cluster first —</option>`;
      return;
    }
    if (!autoAllowed(clusterName) && !target) {
      poolSel.innerHTML = `<option value="">— choose a hypervisor first —</option>`;
      return;
    }
    poolSel.innerHTML = `<option value="">loading pools…</option>`;
    try {
      // Pools live on a specific host. For the "auto (current owner)" case,
      // resolve the owning hypervisor via discovery (falling back to the
      // cluster's first host), so we can query that host's pools directly.
      let host = target;
      if (!host) {
        try {
          host = (await api(`/vms/${encodeURIComponent(uuid)}/location`)).hypervisor;
        } catch {
          const hvs = hypervisorsOf(clusterName);
          host = hvs.length ? hvs[0].name : "";
        }
      }
      if (!host) {
        poolSel.innerHTML = `<option value="">no hypervisor to query</option>`;
        return;
      }
      const pools = (await api(
        `/clusters/${encodeURIComponent(clusterName)}/hypervisors/${encodeURIComponent(host)}/pools`,
      )).pools || [];
      if (!pools.length) {
        poolSel.innerHTML = `<option value="">no eligible pools on this hypervisor</option>`;
        return;
      }
      poolSel.innerHTML = pools.map((p) => {
        const label = `${p.name} · ${esc(p.path)} · ${fmtBytes(p.available_bytes)} free`
          + (p.active ? "" : " (inactive)");
        return `<option value="${esc(p.name)}"${p.active ? "" : " disabled"}>${label}</option>`;
      }).join("");
    } catch (err) {
      poolSel.innerHTML = `<option value="">could not load pools: ${esc(err.message)}</option>`;
    }
  };
  loadPools();
  targetSel.addEventListener("change", loadPools);
  wireForm(backdrop, async () => {  // no .form-error here: errors surface as toasts
    const clusterName = clusterSel.value;
    if (!clusterName) throw new Error("pick a target cluster");
    if (!autoAllowed(clusterName) && !targetSel.value) throw new Error("pick a target hypervisor");
    const pool = $("#r-pool", backdrop).value;
    if (!pool) throw new Error("pick a storage pool");
    const [rotation, chain] = ($("#r-chain", backdrop).value || "|").split("|");
    const body = {
      pool,
      mode: $("#r-mode", backdrop).value,
      redefine: $("#r-redefine", backdrop).checked,
    };
    if (rotation) { body.rotation = rotation; body.chain = chain; }
    const until = $("#r-until", backdrop).value;
    if (until) body.until = until;
    if (body.mode === "files_only") {
      const boxes = [...backdrop.querySelectorAll("#r-disks [data-disk]")];
      const checked = boxes.filter((b) => b.checked).map((b) => b.dataset.disk);
      if (boxes.length && !checked.length) throw new Error("select at least one disk (or switch mode)");
      // A strict subset → send it; all (or none available) → omit = all disks.
      if (checked.length && checked.length < boxes.length) body.disks = checked;
    }
    body.target_cluster = clusterName;
    const target = targetSel.value;
    if (target) body.target_hypervisor = target;
    const job = await api(`/vms/${encodeURIComponent(uuid)}/restore`, { method: "POST", body });
    backdrop.remove();
    toast(`restore queued (${job.id.slice(0, 8)})`, "success");
    location.hash = `#/jobs/${job.id}`;
  });
}

/* ---------------- repositories ---------------- */

/* Usage bar + used/free line for a repository. */
function repoUsage(r) {
  const pct = r.total_bytes ? Math.round((r.used_bytes / r.total_bytes) * 100) : 0;
  const cls = usageClass(pct);
  return `<div class="card-value">${fmtBytes(r.total_bytes)}</div>
    <div class="bar" style="width:200px"><div class="bar-fill ${cls}" style="width:${pct}%"></div></div>
    <div class="card-sub">${fmtBytes(r.used_bytes)} used (${pct}%) · ${fmtBytes(r.free_bytes)} free</div>`;
}

/* One VM table for a repository's detail page (a VM appears in each repo it has
 * data in). */
function repoVmTable(r) {
  const rows = [...(r.vms || [])].sort((a, b) => (b.used_bytes || 0) - (a.used_bytes || 0));
  const maxUsed = Math.max(1, ...rows.map((v) => v.used_bytes || 0));
  const clusterCell = (v) =>
    v.orphan ? `orphan${v.cluster ? ` · was ${v.cluster}` : ""}` : (v.cluster || "");
  return `<div class="panel">${rows.length ? `<table>
    <thead><tr><th>VM</th><th>Cluster</th><th>Chains</th><th>Points</th><th>Newest backup</th><th>Used</th></tr></thead>
    <tbody>${rows.map((v) => `
      <tr class="clickable" data-vm="${esc(v.uuid)}" onclick="location.hash='#/vms/${esc(v.uuid)}'">
        <td>${vmCell(v.name, v.uuid)}</td>
        <td>${esc(clusterCell(v))}</td>
        <td>${v.chains}</td>
        <td>${v.points}</td>
        <td class="small">${fmtTime(v.newest)}</td>
        <td><div class="usage-cell">
          <div class="bar"><div class="bar-fill" style="width:${Math.round(((v.used_bytes || 0) / maxUsed) * 100)}%"></div></div>
          <span>${fmtBytes(v.used_bytes || 0)}</span>
        </div></td>
      </tr>`).join("")}</tbody></table>` : `<div class="empty">no backups in this repository</div>`}</div>`;
}

/* Cross-server repositories: polled live from each server (repository config +
 * usage isn't in the fleet cache). Read only — a card drills into its server. */
async function renderReposAll() {
  const results = (await fleet("/repositories")).servers || [];
  const cards = results.flatMap((r) => r.error
    ? [`<div class="card"><div class="card-label">${srvChip(r.server_id)}</div>
        <div class="status-err small">${esc(r.error)}</div></div>`]
    : (r.repositories || []).map((repo) => `
      <div class="card clickable" onclick="openRepo('${esc(r.server_id)}','${esc(repo.name)}')">
        <div class="card-label">${srvChip(r.server_id)}</div>
        <div class="card-value" style="font-size:15px">${repo.default ? '<span class="repo-default" title="default">✓</span> ' : ""}${esc(repo.name)}</div>
        ${repoUsage(repo)}
        <div class="card-sub mono small">${esc(repo.dir)}</div>
      </div>`));
  main.innerHTML = `
    <div class="toolbar"><h1>Repositories</h1><span class="spacer"></span></div>
    ${fanoutCtxHtml()}
    <div class="note-line" style="margin-bottom:12px">Read-only across all servers — open a repository to manage it on its server.</div>
    ${cards.length ? `<div class="cards">${cards.join("")}</div>` : `<div class="empty">no repositories</div>`}`;
}

/* Open a repository's detail on its owning server (from the cross-server list). */
window.openRepo = (server, name) => {
  focusServer(server);
  location.hash = `#/repositories/${encodeURIComponent(name)}`;
};

async function renderRepositories(opts = {}) {
  if (isAllScope()) return renderReposAll();
  const repos = await api(
    `/repositories${opts.refresh ? "?refresh=true" : ""}`
  ).catch(() => []);

  // Per-repo Edit/Remove and the Add button are available to any logged-in
  // user; the default is marked with a checkmark. Clicking a block opens its
  // detail page.
  const repoCard = (r) => `<div class="card clickable repo-card" data-repo="${esc(r.name)}">
    <div class="card-label">${r.default ? '<span class="repo-default" title="default">✓</span> ' : ""}${esc(r.name)}</div>
    ${repoUsage(r)}
    <div class="card-sub mono small">${esc(r.dir)}</div>
    <div class="card-actions">
      <button data-action="edit" data-repo="${esc(r.name)}">Edit</button>
      <button class="danger" data-action="remove" data-repo="${esc(r.name)}">Remove</button>
    </div>
  </div>`;

  main.innerHTML = `
    <div class="toolbar"><h1>Repositories</h1><span class="spacer"></span>
      <button id="repo-refresh-btn">Refresh</button>
      <button id="cleanup-btn">Retention cleanup…</button>
      <button class="primary" id="repo-add-btn">Add repository</button></div>
    ${serverCtxHtml()}
    ${repos.length ? `<div class="cards">${repos.map(repoCard).join("")}</div>`
      : `<div class="empty">no backup repository configured</div>`}`;

  $("#cleanup-btn").addEventListener("click", cleanupDialog);
  $("#repo-refresh-btn")?.addEventListener("click", (e) => {
    e.target.disabled = true;
    e.target.textContent = "Refreshing…";
    renderRepositories({ refresh: true });
  });
  $("#repo-add-btn")?.addEventListener("click", () => repositoryEditDialog(null));
  main.querySelectorAll(".repo-card").forEach((card) => {
    card.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-action]");
      if (btn) {  // Edit/Remove — don't navigate
        e.stopPropagation();
        const r = repos.find((x) => x.name === btn.dataset.repo);
        if (btn.dataset.action === "edit") repositoryEditDialog(r);
        else repositoryRemoveDialog(r);
        return;
      }
      location.hash = `#/repositories/${encodeURIComponent(card.dataset.repo)}`;
    });
  });
}

async function renderRepositoryDetail(name) {
  const r = await api(
    `/repositories/${encodeURIComponent(name)}?vms=true`
  ).catch(() => null);
  if (!r) {
    main.innerHTML = `<div class="toolbar"><a href="#/repositories" class="muted">← Repositories</a></div>
      <div class="empty">unknown repository '${esc(name)}'</div>`;
    return;
  }
  const actions = `
    <button id="repo-edit-btn">Edit</button>
    ${r.default ? "" : `<button id="repo-default-btn">Set as default</button>`}
    <button class="danger" id="repo-remove-btn">Remove</button>`;
  main.innerHTML = `
    <div class="toolbar">
      <a href="#/repositories" class="muted" style="margin-right:12px">← Repositories</a>
      <h1>${r.default ? '<span class="repo-default" title="default">✓</span> ' : ""}${esc(r.name)}</h1>
      ${r.vms_as_of ? `<span class="muted small" style="margin-left:12px">per-VM as of ${fmtTime(r.vms_as_of)}</span>` : ""}
      <span class="spacer"></span>${actions}</div>
    <div class="cards"><div class="card">
      ${repoUsage(r)}
      <div class="card-sub mono small">${esc(r.dir)}</div>
      <div class="card-sub">max concurrent backups: ${r.max_concurrent}</div>
    </div></div>
    <h2>Trends</h2>
    <div class="panel chart-grid" id="repo-metrics"><div class="empty">loading…</div></div>
    <h2>VMs <span class="muted small">— hover a row to highlight its usage above</span></h2>
    ${repoVmTable(r)}`;
  loadRepoChart(r.name, r.vms);
  main.querySelectorAll("[data-vm]").forEach((row) => {
    row.addEventListener("mouseenter", () => highlightRepoSeries(row.dataset.vm));
    row.addEventListener("mouseleave", () => highlightRepoSeries(null));
  });
  $("#repo-edit-btn")?.addEventListener("click", () => repositoryEditDialog(r));
  $("#repo-remove-btn")?.addEventListener("click", () => repositoryRemoveDialog(r));
  $("#repo-default-btn")?.addEventListener("click", () => setDefaultRepository(r.name));
}

/* Add (POST) or edit (PUT) a repository. On edit the name is fixed (it keys the
 * URL and VMs reference it); dir + max_concurrent are editable. Admin only. */
function repositoryEditDialog(repo) {
  const isNew = !repo;
  const backdrop = openModal(isNew ? "Add repository" : `Edit repository ${repo.name}`, `
    ${isNew
      ? `<label class="field"><span>Name</span>
          <input type="text" id="r-name" class="mono" placeholder="primary" autocomplete="off"></label>`
      : `<label class="field"><span>Name (fixed)</span><span class="mono">${esc(repo.name)}</span></label>`}
    <label class="field"><span>Directory (absolute path)</span>
      <input type="text" id="r-dir" class="mono" placeholder="/mnt/backup" value="${esc(repo?.dir || "")}"></label>
    <label class="field"><span>Max concurrent backups</span>
      <input type="number" id="r-max" step="1" min="1" value="${esc(repo?.max_concurrent ?? 4)}"></label>
    <div class="form-error" id="r-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>${isNew ? "Add repository" : "Save"}</button>
    </div>`);
  wireForm(backdrop, async () => {
    const name = isNew ? $("#r-name", backdrop).value.trim() : repo.name;
    const dir = $("#r-dir", backdrop).value.trim();
    const maxRaw = $("#r-max", backdrop).value;
    if (!name) throw new Error("name is required");
    if (!dir) throw new Error("directory is required");
    const body = { name, dir, max_concurrent: Number(maxRaw) };
    if (isNew) await api("/repositories", { method: "POST", body });
    else await api(`/repositories/${encodeURIComponent(name)}`, { method: "PUT", body });
    backdrop.remove();
    toast(`repository ${name} ${isNew ? "added" : "saved"}`, "success");
    route();
  });
}

function repositoryRemoveDialog(repo) {
  const backdrop = openModal(`Remove repository ${repo.name}`, `
    <p class="muted">Removes the repository from the configuration. On-disk backups
    under <span class="mono">${esc(repo.dir)}</span> are <b>not</b> deleted, but they
    become unmanaged (not browsable or restorable) until re-added.</p>
    <div class="form-error" id="r-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go>Remove</button>
    </div>`);
  wireForm(backdrop, async () => {
    await api(`/repositories/${encodeURIComponent(repo.name)}`, { method: "DELETE" });
    backdrop.remove();
    toast(`repository ${repo.name} removed`, "success");
    location.hash = "#/repositories";
    route();  // in case we were already on the list
  });
}

async function setDefaultRepository(name) {
  try {
    await api(`/repositories/${encodeURIComponent(name)}/default`, { method: "PUT" });
    toast(`default repository set to ${name}`, "success");
    route();
  } catch (err) {
    toast(err.message, "error");
  }
}

/* Retention cleanup: show the dry run first, delete only on confirmation. */
async function cleanupDialog() {
  const backdrop = openModal("Retention cleanup", `<p class="muted">computing dry run…</p>`);
  let preview;
  try {
    preview = await api("/cleanup", { method: "POST" }); // dry run by default
  } catch (err) {
    $(".modal-body", backdrop).innerHTML = `<div class="form-error">${esc(err.message)}</div>
      <div class="modal-actions"><button data-cancel>Close</button></div>`;
    wireForm(backdrop);
    return;
  }
  if (!backdrop.isConnected) return;
  const total = preview.vms.reduce((n, v) => n + v.chains.length, 0);
  $(".modal-body", backdrop).innerHTML = `
    <p class="muted small">Applies each VM's effective retention (override else the backup
    default) to whole chains. The newest functional chain of a VM is never deleted.
    Orphans are untouched — prune those individually.</p>
    ${total ? `
      <span class="field-label">Would delete ${total} chain${total === 1 ? "" : "s"}:</span>
      <div class="domain-list">
        ${preview.vms.map((v) => `
          <div style="margin-bottom:8px">
            <b>${esc(v.name || v.uuid.slice(0, 8))}</b>
            <span class="muted small">(${esc(v.cluster)} · keep ${v.policy.count} ${esc(v.policy.unit)})</span><br>
            ${v.chains.map((c) => `<span class="mono small">${esc(c.rotation)}/${esc(c.chain)} · ${fmtBytes(c.size_bytes)}</span>`).join("<br>")}
          </div>`).join("")}
      </div>`
      : `<p>Nothing to delete — all chains are within retention.</p>`}
    <div class="form-error" id="cl-error"></div>
    <div class="modal-actions">
      <button data-cancel>Close</button>
      <button class="danger" data-go ${total ? "" : "disabled"}>Delete ${total} chain${total === 1 ? "" : "s"}</button>
    </div>`;
  wireForm(backdrop, async () => {
    const result = await api("/cleanup?force=true", { method: "POST" });
    backdrop.remove();
    const deleted = result.vms.reduce((n, v) => n + v.chains.length, 0);
    const busy = result.skipped_busy.length;
    toast(`retention cleanup: ${deleted} chain${deleted === 1 ? "" : "s"} deleted${busy ? `, ${busy} VM(s) skipped (busy)` : ""}`, "success");
    route();
  });
}

/* ---------------- jobs ---------------- */

function jobsTable(jobs, opts = {}) {
  if (!jobs?.length) return `<div class="empty">no jobs</div>`;
  const showServer = !!opts.showServer;
  // A row opens the job-detail view; in all-scope it drills into the owning
  // server (openJob repoints the active server, then navigates).
  const rowAttrs = (job) =>
    showServer
      ? ` class="clickable" onclick="openJob('${esc(job.server_id)}','${esc(job.id)}')"`
      : ` class="clickable" onclick="location.hash='#/jobs/${esc(job.id)}'"`;
  return `<table>
    <thead><tr>${showServer ? "<th>Server</th>" : ""}<th>Job</th><th>Kind</th><th>Level</th><th>VM</th><th>Status</th><th>Started</th><th>Duration</th></tr></thead>
    <tbody>${jobs.map((job) => `
      <tr${rowAttrs(job)}>
        ${showServer ? `<td class="small">${srvChip(job.server_id)}</td>` : ""}
        <td class="mono small">${esc(job.id.slice(0, 8))}</td>
        <td>${esc(job.kind)}</td>
        <td>${esc(job.level || "—")}</td>
        <td>${vmCell(vmNames[job.uuid], job.uuid)}</td>
        <td>${pill(job.status)}</td>
        <td class="small">${fmtTime(job.started_at || job.created_at)}</td>
        <td class="small">${elapsedHtml(job.started_at, job.ended_at)}</td>
      </tr>`).join("")}</tbody></table>`;
}

/* Active (mapping/ready) mounts, pinned up top in their own panel so a live
 * browse session is obvious; each row opens the same job-detail page. They're
 * de-duplicated out of the jobs table below (a mount is one job row now). */
function mountsTable(mounts) {
  return `<table>
    <thead><tr><th>Mount</th><th>Status</th><th>VM</th><th>Chain</th><th>Disk / point</th><th>Device</th><th>Opened</th></tr></thead>
    <tbody>${mounts.map((m) => `
      <tr class="clickable" onclick="location.hash='#/jobs/${esc(m.id)}'">
        <td class="mono small">${esc(m.id.slice(0, 8))}</td>
        <td>${esc(m.status)}</td>
        <td>${vmCell(vmNames[m.uuid], m.uuid)}</td>
        <td class="mono small">${esc(m.rotation)}/${esc(m.chain)}</td>
        <td class="small">${esc(m.disk)} · ${esc(m.point || "latest")}</td>
        <td class="mono small">${esc(m.device)}</td>
        <td class="small">${fmtTime(m.created_at)}</td>
      </tr>`).join("")}</tbody></table>`;
}

async function renderJobs() {
  main.innerHTML = `<h1>Jobs</h1>
    <div id="jobs-ctx"></div>
    <div id="mounts-section"></div>
    <div class="toolbar">
      <select id="f-status">
        <option value="">all statuses</option>
        ${["queued", "running", "succeeded", "skipped", "failed", "cancelled", "interrupted", "mapping", "ready", "closed"].map((s) => `<option>${s}</option>`).join("")}
      </select>
      <select id="f-type">
        <option value="">all kinds</option><option>backup</option><option>restore</option><option>mount</option>
      </select>
      <span class="spacer"></span>
      <span class="muted small" id="jobs-count"></span>
    </div>
    <div class="panel" id="jobs-panel"></div>`;

  // Last-fetched all-scope rows; live SSE deltas are applied in place so a job
  // event re-renders from memory instead of re-fetching the whole collection.
  let fleetRows = [];

  function renderFleetRows(asOf) {
    const sec = $("#mounts-section");
    if (sec) sec.innerHTML = "";  // mounts are per-server; not shown here
    if (asOf) $("#jobs-ctx").innerHTML = scopeContextHtml(asOf);
    const panel = $("#jobs-panel");
    if (panel) {
      panel.innerHTML = jobsTable(fleetRows, { showServer: true });
      $("#jobs-count").textContent = `${fleetRows.length} item${fleetRows.length === 1 ? "" : "s"}`;
    }
  }

  async function refreshAll() {
    // Cross-server: read the gateway fleet cache.
    const params = new URLSearchParams({ limit: "100" });
    const status = $("#f-status").value;
    const type = $("#f-type").value;
    if (status) params.set("status", status);
    if (type) params.set("kind", type);
    let data;
    try {
      data = await fleet(`/jobs?${params}`);
    } catch (err) {
      toast(err.message, "error");
      data = { jobs: [], as_of: {} };
    }
    fleetRows = data.jobs;
    await loadFleetVmNames();  // resolve cross-server VM names (initial/manual)
    renderFleetRows(data.as_of);
  }

  // Apply one fleet job event in place: upsert by (server, id), newest-first,
  // trimmed to the page size. With a status/kind filter active the list is a
  // server-side filtered query — fall back to a (debounced) refetch there.
  const renderFleetSoon = debounce(() => renderFleetRows(), 250);
  function applyFleetEvent(ev) {
    if ($("#f-status").value || $("#f-type").value) { refreshSoon(); return; }
    const j = { ...ev.job, server_id: ev.server_id };
    const i = fleetRows.findIndex((r) => r.server_id === j.server_id && r.id === j.id);
    if (i >= 0) fleetRows[i] = { ...fleetRows[i], ...j };
    else {
      fleetRows.unshift(j);
      fleetRows.sort((a, b) => (b.created_at || "").localeCompare(a.created_at || ""));
      if (fleetRows.length > 100) fleetRows.length = 100;
    }
    renderFleetSoon();
  }

  async function refreshOne() {
    const params = new URLSearchParams({ limit: "100" });
    const status = $("#f-status").value;
    const type = $("#f-type").value;
    if (status) params.set("status", status);
    if (type) params.set("kind", type);
    // The job history (server-side filtered) already includes finished mounts,
    // persisted as kind "mount"; only currently-active mounts need the live feed.
    const [jobs, mounts] = await Promise.all([
      api(`/jobs?${params}`).then((d) => d.jobs || []).catch((err) => { toast(err.message, "error"); return []; }),
      api("/mounts").then((d) => d.mounts || []).catch(() => []),
    ]);

    // Active (mapping/ready) mounts stay pinned up top in their own panel;
    // since a mount is a persisted job row now, it also comes back in `jobs`, so
    // drop the active ones from the table below to avoid listing them twice.
    const active = mounts.filter((m) => m.status === "mapping" || m.status === "ready");
    const activeIds = new Set(active.map((m) => m.id));
    const tableJobs = jobs.filter((j) => !activeIds.has(j.id));
    $("#jobs-ctx").innerHTML = scopeContextHtml();
    const sec = $("#mounts-section");
    if (sec) {
      sec.innerHTML = active.length
        ? `<h2 style="margin-top:0">Active mounts <span class="muted small">— file-restore browse sessions</span></h2>
           <div class="panel">${mountsTable(active)}</div>`
        : "";
    }

    const panel = $("#jobs-panel");
    if (panel) {
      panel.innerHTML = jobsTable(tableJobs);
      $("#jobs-count").textContent = `${tableJobs.length} item${tableJobs.length === 1 ? "" : "s"}`;
    }
  }

  const refresh = () => (isAllScope() ? refreshAll() : refreshOne());
  const refreshSoon = debounce(refresh, 400);  // coalesce bursts from many servers
  $("#f-status").onchange = refresh;
  $("#f-type").onchange = refresh;
  if (isAllScope()) {
    // Live push across every server via the gateway broker (not just the active
    // one). Names arrive on the event, so keep the uuid→name hint current too.
    onCleanup(openFleetStream("/jobs/stream", (ev) => {
      if (ev.job?.uuid && ev.job.name) vmNames[ev.job.uuid] = ev.job.name;
      if (ev.job?.id) applyFleetEvent(ev);
    }));
  } else {
    const listener = () => refresh();
    liveListeners.add(listener);
    onCleanup(() => liveListeners.delete(listener));
  }
  await loadVmNames();
  await refresh();
}

/* ---------------- scheduled jobs ---------------- */

/* Humanize a raw cron string; fall back to the literal on a parse error. */
function cronText(expr) {
  if (!expr) return "—";
  try { return describeCron(parseCron(expr)); } catch { return expr; }
}

/* Tag one server's /schedules payload with the server id, so the all-scope
 * (fan-out) view can show a Server column and act on the right backend. */
function tagSchedules(serverId, data) {
  return {
    recurring: (data.recurring || []).map((r) => ({ server_id: serverId, ...r })),
    oneoff: (data.oneoff || []).map((o) => ({ server_id: serverId, ...o })),
  };
}

/* Date → "YYYY-MM-DDTHH:MM" in local time, for a datetime-local input value. */
function toLocalInput(d) {
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
}

async function renderSchedules() {
  main.innerHTML = `<h1>Scheduled</h1>
    <div id="sched-ctx"></div>
    <div class="toolbar">
      <button class="primary" data-perm="backup.run" id="sched-add">Schedule backup</button>
      <span class="spacer"></span>
      <span class="muted small" id="sched-count"></span>
    </div>
    <div id="sched-body"><p class="muted">Loading…</p></div>`;

  $("#sched-add").onclick = () => scheduleDialog({ onDone: refresh });
  gatePerms(main);  // hide the button without backup.run (UX only; backend enforces)

  async function load() {
    if (isAllScope()) {
      // One gateway-cache read; rows already carry server_id. The ingest loop
      // re-pulls a server's schedules on its job events, so this stays fresh
      // without fanning out to every backend.
      const d = await fleet("/schedules");
      return { recurring: d.recurring || [], oneoff: d.oneoff || [],
               asOf: d.as_of, errors: [], showServer: true };
    }
    const t = tagSchedules(currentServer, await api("/schedules"));
    return { ...t, errors: [], showServer: false };
  }

  async function refresh() {
    let d;
    try { d = await load(); }
    catch (err) { const b = $("#sched-body"); if (b) b.innerHTML = `<div class="empty">${esc(err.message)}</div>`; return; }
    const ctx = $("#sched-ctx");
    if (!ctx) return;  // navigated away mid-fetch
    ctx.innerHTML = isAllScope() ? scopeContextHtml(d.asOf) : serverCtxHtml();
    const recurring = d.recurring.slice().sort((a, b) =>
      (a.next_run || "9999").localeCompare(b.next_run || "9999"));  // soonest first, nulls last
    const rank = (s) => (s === "pending" ? 0 : 1);  // pending one-offs first
    const oneoff = d.oneoff.slice().sort((a, b) =>
      rank(a.status) - rank(b.status) || (a.run_at || "").localeCompare(b.run_at || ""));
    $("#sched-body").innerHTML = schedulesBody(recurring, oneoff, d);
    $("#sched-count").textContent =
      `${recurring.length} recurring · ${oneoff.filter((o) => o.status === "pending").length} pending`;
    $("#sched-body").querySelectorAll("[data-cancel-oneoff]").forEach((btn) => {
      btn.onclick = () => cancelOneoff(btn.dataset.server, btn.dataset.cancelOneoff, refresh);
    });
    gatePerms($("#sched-body"));
  }

  // A one-off firing flips its status and adds a job — refresh on live job
  // events (coalesced). All-scope uses the fleet stream; else the active server.
  const soon = debounce(refresh, 500);
  if (isAllScope()) {
    onCleanup(openFleetStream("/jobs/stream", soon));
  } else {
    liveListeners.add(soon); onCleanup(() => liveListeners.delete(soon));
  }
  await loadVmNames();
  await refresh();
}

function schedulesBody(recurring, oneoff, d) {
  const srvCol = d.showServer ? "<th>Server</th>" : "";
  const srvCell = (row) => d.showServer ? `<td class="small">${srvChip(row.server_id)}</td>` : "";
  const errs = (d.errors || []).length
    ? `<div class="callout">Some servers didn't respond: ${d.errors.map((e) => `<strong>${esc(serverLabel(e.server))}</strong> (${esc(e.error)})`).join(", ")}</div>`
    : "";
  const recRows = recurring.length ? `<table>
      <thead><tr>${srvCol}<th>VM</th><th>Cluster</th><th>Schedule</th><th>Type</th><th>Next run</th></tr></thead>
      <tbody>${recurring.map((r) => `<tr class="clickable" onclick="location.hash='#/vms/${esc(r.uuid)}'">
        ${srvCell(r)}
        <td>${vmCell(r.name || vmNames[r.uuid], r.uuid)}</td>
        <td>${esc(r.cluster)}</td>
        <td class="small" title="${esc(r.schedule)}">${esc(cronText(r.schedule))}</td>
        <td>${esc(r.type)}</td>
        <td class="small">${r.next_run ? fmtTime(r.next_run) : "—"}</td>
      </tr>`).join("")}</tbody></table>`
    : `<div class="empty">no recurring schedules — set a VM's schedule in its configuration</div>`;
  const oneRows = oneoff.length ? `<table>
      <thead><tr>${srvCol}<th>VM</th><th>Run at</th><th>Level</th><th>Status</th><th>Requested by</th><th></th></tr></thead>
      <tbody>${oneoff.map((o) => `<tr>
        ${srvCell(o)}
        <td>${vmCell(o.name || vmNames[o.uuid], o.uuid)}</td>
        <td class="small">${fmtTime(o.run_at)}</td>
        <td>${esc(o.level || "VM default")}</td>
        <td>${o.job_id
          ? `<span class="clickable" onclick="openJob('${esc(o.server_id)}','${esc(o.job_id)}')">${pill(o.status)}</span>`
          : pill(o.status)}</td>
        <td class="small mono">${esc(o.requested_by || "—")}</td>
        <td>${o.status === "pending"
          ? `<button class="slim danger" data-perm="backup.run" data-server="${esc(o.server_id)}" data-cancel-oneoff="${esc(o.id)}">Cancel</button>`
          : ""}</td>
      </tr>`).join("")}</tbody></table>`
    : `<div class="empty">no one-off backups</div>`;
  return `${errs}
    <div class="panel">
      <h3>Recurring schedules</h3>
      <div class="panel-sub">VMs with a cron schedule</div>
      <div class="table-wrap">${recRows}</div>
    </div>
    <div class="panel">
      <h3>One-off backups</h3>
      <div class="panel-sub">pending and recent scheduled / immediate runs</div>
      <div class="table-wrap">${oneRows}</div>
    </div>`;
}

async function cancelOneoff(serverId, id, done) {
  if (!confirm("Cancel this scheduled backup?")) return;
  try {
    await apiOn(serverId, `/schedules/oneoff/${encodeURIComponent(id)}`, { method: "DELETE" });
    toast("scheduled backup cancelled", "success");
    if (done) done();
  } catch (err) { toast(err.message, "error"); }
}

/* Run-now / schedule-for-later dialog — the single backup modal, used both by
 * the Scheduled page's "Schedule backup" and by every VM's "Backup" button.
 * Posts to /schedules/oneoff on the target server: no/past run_at runs
 * immediately (returns a job), a future run_at persists a pending one-off.
 *
 * opts: { uuid?, server?, onDone? }. With `uuid` the VM is fixed (its "Backup"
 * button) — no VM/server pickers, server defaults to the active one; without it
 * the full picker is shown (server picker only when >1 server). `onDone` runs
 * after a successful future schedule (e.g. re-render the Scheduled page). */
async function scheduleDialog(opts = {}) {
  const onDone = opts.onDone;
  const fixedUuid = opts.uuid || null;
  const fixedServer = opts.server || currentServer;
  const multi = availableServers.length > 1 && !fixedUuid;  // choose across servers
  const serverField = multi ? `
    <label class="field"><span>Server</span>
      <select id="sd-server">${availableServers.map((s) =>
        `<option value="${esc(s.id)}" ${s.id === currentServer ? "selected" : ""}>${esc(s.label)}</option>`).join("")}</select>
    </label>` : "";
  const vmField = fixedUuid
    ? `<label class="field"><span>VM</span><span class="mono">${esc(vmNames[fixedUuid] || fixedUuid)}</span></label>`
    : `<label class="field"><span>VM</span><select id="sd-vm"><option value="">loading…</option></select></label>`;
  const backdrop = openModal("Schedule backup", `
    ${serverField}
    ${vmField}
    <label class="field"><span>When</span>
      <select id="sd-when">
        <option value="now">Now</option>
        <option value="later">At a specific time</option>
      </select></label>
    <label class="field" id="sd-at-field" style="display:none"><span>Run at</span>
      <input type="datetime-local" id="sd-at"></label>
    <label class="field"><span>Level</span>
      <select id="sd-level">
        <option value="">VM default</option>
        <option value="auto">auto</option>
        <option value="full">full</option>
        <option value="inc">inc</option>
        <option value="copy">copy</option>
      </select></label>
    <div class="form-error" id="sd-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Schedule</button>
    </div>`);

  const serverOf = () => (fixedUuid ? fixedServer : (multi ? $("#sd-server", backdrop).value : currentServer));
  const vmSel = fixedUuid ? null : $("#sd-vm", backdrop);
  async function loadVms() {
    vmSel.innerHTML = `<option value="">loading…</option>`;
    try {
      const clusters = (await apiServer(serverOf(), "/clusters")).clusters || [];
      const vms = [];
      for (const c of clusters) for (const v of c.vms || []) vms.push({ cluster: c.name, ...v });
      vms.sort((a, b) => (a.name || a.uuid).localeCompare(b.name || b.uuid));
      vmSel.innerHTML = vms.length
        ? vms.map((v) => `<option value="${esc(v.uuid)}">${esc(v.name || v.uuid)} — ${esc(v.cluster)}</option>`).join("")
        : `<option value="">no VMs on this server</option>`;
    } catch (err) { vmSel.innerHTML = `<option value="">${esc(err.message)}</option>`; }
  }
  if (multi) $("#sd-server", backdrop).onchange = loadVms;

  const whenSel = $("#sd-when", backdrop);
  const atField = $("#sd-at-field", backdrop);
  const atInput = $("#sd-at", backdrop);
  whenSel.onchange = () => {
    const later = whenSel.value === "later";
    atField.style.display = later ? "" : "none";
    if (later && !atInput.value) {
      const d = new Date(Date.now() + 3600_000);  // default +1h
      d.setSeconds(0, 0);
      atInput.value = toLocalInput(d);
      atInput.min = toLocalInput(new Date());
    }
  };

  wireForm(backdrop, async () => {
    const uuid = fixedUuid || vmSel.value;
    if (!uuid) throw new Error("select a VM");
    const level = $("#sd-level", backdrop).value;
    const body = { uuid };
    if (level) body.level = level;
    if (whenSel.value === "later") {
      const when = new Date(atInput.value);
      if (!atInput.value || isNaN(when.getTime())) throw new Error("pick a valid time");
      body.run_at = when.toISOString();
    }
    const res = await apiOn(serverOf(), "/schedules/oneoff", { method: "POST", body });
    backdrop.remove();
    if (res.mode === "started") {
      toast(`backup started (${res.job.id.slice(0, 8)})`, "success");
      openJob(serverOf(), res.job.id);
    } else {
      toast(`backup scheduled for ${fmtTime(res.oneoff.run_at)}`, "success");
      if (onDone) onDone();
    }
  });
  if (!fixedUuid) await loadVms();
}

/* ---------------- audit log ---------------- */

/* Tabs: one per action category (the dotted prefix of `action`), plus All.
 * The category is filtered server-side (`?category=`), as are the toolbar
 * filters — the table never holds more than the requested page. */
const AUDIT_TABS = [
  { key: "", label: "All" },
  { key: "config", label: "Config" },
  { key: "inventory", label: "Inventory" },
  { key: "catalog", label: "Catalog" },
  { key: "hostkey", label: "Host keys" },
  { key: "job", label: "Jobs" },
];

/* One audit row, full and untruncated, in a modal (click any table row). */
function auditDetailModal(r) {
  openModal("Audit entry", `<dl class="kv">
    <dt>Time</dt><dd>${fmtTime(r.ts)}<br><span class="mono small muted">${esc(r.ts)}</span></dd>
    <dt>Actor</dt><dd>${esc(r.actor)}</dd>
    <dt>Mechanism</dt><dd>${esc(r.mechanism)}</dd>
    <dt>Action</dt><dd class="mono">${esc(r.action)}</dd>
    <dt>Target</dt><dd class="mono">${esc(r.target || "—")}</dd>
    <dt>Detail</dt><dd style="white-space:pre-wrap; overflow-wrap:anywhere">${esc(r.detail || "—")}</dd>
  </dl>`);
}

async function renderAudit() {
  let category = "";
  // The gateway sign-in log is a gateway-local, admin-only tab (fetched from
  // /auth/audit, not the per-backend /audit). Only offer it to admins.
  const tabs =
    authRole === "admin"
      ? [...AUDIT_TABS, { key: "signin", label: "Sign-in" }]
      : AUDIT_TABS;
  main.innerHTML = `<div class="pagehead"><h1>Audit</h1>
    <div class="sub">Who performed which mutating action, newest first.</div></div>
    <div id="audit-ctx"></div>
    <div class="tabs" id="audit-tabs">${tabs
      .map(
        (t) =>
          `<button class="tab ${t.key === category ? "active" : ""}" data-tab="${esc(t.key)}">${esc(t.label)}</button>`
      )
      .join("")}</div>
    <div class="toolbar" id="audit-toolbar">
      <input type="text" id="f-actor" placeholder="actor" style="max-width:160px">
      <input type="text" id="f-action" placeholder="action (exact, e.g. config.write)" style="max-width:230px">
      <input type="datetime-local" id="f-since" title="only entries at or after this time">
      <select id="f-limit" title="max entries">
        <option>50</option><option selected>100</option><option>250</option><option>500</option>
      </select>
      <span class="spacer"></span>
      <span class="muted small" id="audit-count"></span>
    </div>
    <div class="panel" id="audit-panel"><div class="empty">loading…</div></div>`;

  // The actor/action/since/limit filters only apply to the backend audit log;
  // hide them on the Sign-in tab (which has its own fixed query).
  function applyTabUi() {
    const backendFilters = category !== "signin";
    ["f-actor", "f-action", "f-since", "f-limit"].forEach((id) => {
      const el = $("#" + id);
      if (el) el.style.display = backendFilters ? "" : "none";
    });
  }

  async function refreshSignin() {
    const panel = $("#audit-panel");
    if (!panel) return;
    let rows;
    try {
      const resp = await fetch("/auth/audit");
      if (!resp.ok) {
        panel.innerHTML = `<div class="empty">${resp.status === 403 ? "admin role required" : "not available"}</div>`;
        return;
      }
      rows = await resp.json();
    } catch (err) {
      panel.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
      return;
    }
    if (category !== "signin") return; // tab changed while fetching
    $("#audit-count").textContent = `${rows.length} item${rows.length === 1 ? "" : "s"}`;
    panel.innerHTML = rows.length
      ? `<table>
          <thead><tr><th>Time</th><th>Event</th><th>Actor</th><th>Role</th><th>Mechanism</th><th>Detail</th></tr></thead>
          <tbody>${rows
            .map(
              (r) => `
            <tr>
              <td class="small">${fmtTime(r.ts)}</td>
              <td class="mono small">${esc(r.event)}</td>
              <td>${esc(r.actor || "—")}</td>
              <td class="small">${esc(r.role || "—")}</td>
              <td class="muted small">${esc(r.mechanism)}</td>
              <td class="small">${esc(r.detail || "")}</td>
            </tr>`
            )
            .join("")}</tbody></table>`
      : `<div class="empty">no sign-in activity</div>`;
  }

  // Render backend-audit rows into the panel + wire click-for-detail. A Server
  // column is shown in all-scope (rows carry `server_id`).
  function renderRows(rows, showServer) {
    const panel = $("#audit-panel");
    if (!panel) return; // view changed while fetching
    $("#audit-count").textContent = `${rows.length} item${rows.length === 1 ? "" : "s"}`;
    panel.innerHTML = rows.length
      ? `<table>
          <thead><tr>${showServer ? "<th>Server</th>" : ""}<th>Time</th><th>Actor</th><th>Mechanism</th><th>Action</th><th>Target</th><th>Detail</th></tr></thead>
          <tbody>${rows.map((r, i) => `
            <tr class="clickable" data-idx="${i}" title="click for detail">
              ${showServer ? `<td class="small">${srvChip(r.server_id)}</td>` : ""}
              <td class="small">${fmtTime(r.ts)}</td>
              <td>${esc(r.actor)}</td>
              <td class="muted small">${esc(r.mechanism)}</td>
              <td class="mono small">${esc(r.action)}</td>
              <td class="mono small">${esc(r.target || "—")}</td>
              <td class="small">${esc(r.detail || "")}</td>
            </tr>`).join("")}</tbody></table>`
      : `<div class="empty">no audit entries</div>`;
    panel.querySelectorAll("tr.clickable").forEach((tr) => {
      tr.onclick = () => auditDetailModal(rows[Number(tr.dataset.idx)]);
    });
  }

  async function refreshOne() {
    const params = new URLSearchParams({ limit: $("#f-limit").value });
    if (category) params.set("category", category);
    const actor = $("#f-actor").value.trim();
    const action = $("#f-action").value.trim();
    const since = $("#f-since").value;
    if (actor) params.set("actor", actor);
    if (action) params.set("action", action);
    if (since) params.set("since", new Date(since).toISOString());
    let rows;
    try {
      rows = (await api(`/audit?${params}`)).audit || [];
    } catch (err) {
      const panel = $("#audit-panel");
      if (panel) panel.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
      return;
    }
    $("#audit-ctx").innerHTML = scopeContextHtml();
    renderRows(rows, false);
  }

  // Cross-server: the fleet cache filters by exact `actions` + `limit`; the
  // category (prefix), actor (substring) and since filters are applied locally
  // at render time — live SSE rows are upserted into `auditRaw` and re-rendered
  // from memory, no whole-collection refetch per event.
  let auditRaw = [];
  let auditAsOf = null;

  function localAuditFilter(rows) {
    if (category) rows = rows.filter((r) => (r.action || "").startsWith(category + "."));
    const actor = $("#f-actor").value.trim().toLowerCase();
    if (actor) rows = rows.filter((r) => (r.actor || "").toLowerCase().includes(actor));
    const since = $("#f-since").value;
    if (since) {
      const t = new Date(since).toISOString();
      rows = rows.filter((r) => (r.ts || "") >= t);
    }
    return rows;
  }

  function renderAllRows() {
    $("#audit-ctx").innerHTML = scopeContextHtml(auditAsOf);
    renderRows(localAuditFilter(auditRaw), true);
  }

  async function refreshAll() {
    const params = new URLSearchParams({ limit: $("#f-limit").value });
    const action = $("#f-action").value.trim();
    if (action) params.set("actions", action);
    let data;
    try {
      data = await fleet(`/audit?${params}`);
    } catch (err) {
      const panel = $("#audit-panel");
      if (panel) panel.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
      return;
    }
    auditRaw = data.audit || [];
    auditAsOf = data.as_of;
    renderAllRows();
  }

  // One live audit row: dedupe on (server, id), mirror the server-side exact
  // `actions` filter, keep newest-first, trim to the page size.
  const renderAllSoon = debounce(renderAllRows, 300);
  function applyAuditEvent(ev) {
    const row = ev.row;
    if (!row || row.id == null) return;
    const action = $("#f-action").value.trim();
    if (action && row.action !== action) return;
    if (auditRaw.some((r) => r.server_id === ev.server_id && r.id === row.id)) return;
    auditRaw.unshift({ server_id: ev.server_id, ...row });
    auditRaw.sort((a, b) => (b.ts || "").localeCompare(a.ts || ""));
    const limit = Number($("#f-limit").value) || 100;
    if (auditRaw.length > limit) auditRaw.length = limit;
    renderAllSoon();
  }

  function refresh() {
    if (category === "signin") {
      $("#audit-ctx").innerHTML = "";  // gateway-global; not server-scoped
      return refreshSignin();
    }
    return isAllScope() ? refreshAll() : refreshOne();
  }

  main.querySelectorAll("#audit-tabs [data-tab]").forEach((tab) => {
    tab.onclick = () => {
      category = tab.dataset.tab;
      main.querySelectorAll("#audit-tabs .tab").forEach((t) =>
        t.classList.toggle("active", t === tab));
      applyTabUi();
      refresh();
    };
  });
  const debounced = debounce(refresh, 300);
  $("#f-actor").oninput = debounced;
  $("#f-action").oninput = debounced;
  $("#f-since").onchange = refresh;
  $("#f-limit").onchange = refresh;
  // All-scope: live audit push from every server via the gateway broker,
  // applied as in-place row upserts (no refetch per event).
  if (isAllScope() && (await hasPerm("audit.read").catch(() => false))) {
    onCleanup(openFleetStream("/audit/stream",
      (ev) => { if (category !== "signin") applyAuditEvent(ev); }));
  }
  applyTabUi();
  await refresh();
}

/* ---------------- job detail ---------------- */

async function renderJobDetail(jobId) {
  let job = await api(`/jobs/${encodeURIComponent(jobId)}`);
  // A mount is a job with a special "ready" file-browser section — render it
  // through its own view (same job layout, plus browsing while it's mapped).
  if (job.kind === "mount") return renderMountJob(job);
  const isLive = ["queued", "running", "cancelling"].includes(job.status);

  main.innerHTML = `
    <h1><span class="crumb"><a href="#/jobs" style="color:inherit">Jobs</a> / </span><span class="mono">${esc(job.id.slice(0, 8))}</span></h1>
    <div class="panel">
      <div class="toolbar" style="margin-bottom:0">
        <dl class="kv" style="flex:1" id="job-kv"></dl>
        <div class="actions" style="align-self:flex-start">
          <button class="danger" id="cancel-btn" ${isLive ? "" : "disabled"}>Cancel job</button>
        </div>
      </div>
    </div>
    <h2>Output ${isLive ? '<span class="pill pill-running">live</span>' : ""}</h2>
    <div class="log" id="job-log"></div>
    <div id="commands-section"></div>
    <h2>Resource usage</h2>
    <div class="panel" id="job-metrics"><div class="empty">loading…</div></div>`;

  const kv = $("#job-kv");
  function renderKv(j) {
    // Live jobs carry `name`; DB-loaded ones don't — fall back to the current
    // config name, then the bare uuid (orphan/renamed). Name over muted uuid,
    // matching vmCell.
    const vmName = j.name || vmNames[j.uuid];
    const vmField = vmName
      ? `<a href="#/vms/${esc(j.uuid)}">${esc(vmName)}</a>`
      + `<br><span class="mono small muted">${esc(j.uuid)}</span>`
      : `<a href="#/vms/${esc(j.uuid)}" class="mono">${esc(j.uuid)}</a>`;
    kv.innerHTML = `
      <dt>Status</dt><dd>${pill(j.status)}${j.error ? ` <span class="small" style="color:var(--err)">${esc(j.error)}</span>` : ""}</dd>
      <dt>Kind / level</dt><dd>${esc(j.kind)} · ${esc(j.level || "—")}</dd>
      <dt>VM</dt><dd>${vmField}</dd>
      <dt>Backup server</dt><dd>${esc(serverLabel(currentServer))}</dd>
      <dt>Cluster / hypervisor</dt><dd>${esc(j.cluster || "—")} · ${esc(j.hypervisor || "—")}</dd>
      <dt>Created</dt><dd>${fmtTime(j.created_at)}</dd>
      <dt>Started / ended</dt><dd>${fmtTime(j.started_at)} → ${fmtTime(j.ended_at)} (${elapsedHtml(j.started_at, j.ended_at)})</dd>
      <dt>Exit code</dt><dd>${j.exit_code ?? "—"}</dd>`;
  }
  renderKv(job);

  function renderCommands(commands) {
    if (!commands?.length) return;
    $("#commands-section").innerHTML = `<h2>Executed commands</h2>
      <div class="log">${commands.map((c) => `<div class="cmd">[${esc(c.phase)}${c.duration_seconds != null ? ` · ${c.duration_seconds.toFixed(1)}s` : ""}] ${esc((c.argv || []).join(" "))}</div>`).join("")}</div>`;
  }
  renderCommands(job.commands);
  loadJobCharts(job);  // charts self-register for live redraw while running

  const { appendLine, showProgress } = logView($("#job-log"));

  $("#cancel-btn").onclick = async () => {
    try {
      await api(`/jobs/${encodeURIComponent(jobId)}/cancel`, { method: "POST" });
      toast("cancellation requested");
    } catch (err) {
      toast(err.message, "error");
    }
  };

  // Stream via SSE — replays buffered output then follows; for finished jobs
  // it replays the stored log and closes.
  const source = new EventSource(`${serverBase()}/api/v1/jobs/${encodeURIComponent(jobId)}/stream`);
  onCleanup(() => source.close());
  source.onmessage = (msg) => {
    let event;
    try { event = JSON.parse(msg.data); } catch { return; }
    if (event.type === "line") appendLine(event.data);
    else if (event.type === "progress") showProgress(event.data);
    else if (event.type === "command") appendLine(`$ ${(event.data.argv || []).join(" ")}`, "cmd");
    else if (event.type === "status") {
      appendLine(`── ${event.data} ──`, "status-line");
      api(`/jobs/${encodeURIComponent(jobId)}`).then((fresh) => {
        job = fresh;
        renderKv(fresh);
        renderCommands(fresh.commands);
        if (!["queued", "running", "cancelling"].includes(fresh.status)) $("#cancel-btn").disabled = true;
      }).catch(() => { });
    }
  };
  source.onerror = () => source.close(); // finished-job streams just end
}

/* ---------------- config (schema-driven) ----------------
 * Forms are generated from the backup package's own pydantic models: the UI
 * server imports nc_backup.config.AppConfig and serves its JSON schema at
 * /ui/schema (no schema endpoint on the backup API, no duplicated schema).
 * Types, enums, nullability and the notifications-provider union all come
 * from there, so the forms can't drift from the server's validation. */

let CONFIG_SCHEMA = null;
async function configSchema() {
  if (!CONFIG_SCHEMA) {
    const response = await fetch("/ui/schema");
    if (!response.ok) throw new Error("cannot load the config schema from the UI server");
    CONFIG_SCHEMA = await response.json();
  }
  return CONFIG_SCHEMA;
}
const schemaDef = (name) => CONFIG_SCHEMA.$defs[name];

/* Caller permissions from /status, cached per server for the session (the
 * backend cert identity — hence admin-ness — and the editable-path whitelist
 * are stable for a session, so we fetch once, not on every config render).
 * Cleared on logout. */
let CALLER_PERMS = {};
async function callerPerms() {
  const key = currentServer || "";
  if (!CALLER_PERMS[key]) {
    const st = await api("/status");
    const caller = st.caller || {};
    const permissions = caller.permissions || [];
    CALLER_PERMS[key] = {
      permissions,
      role: caller.role || null,
      user: caller.user || null,
      // Config-form gating keys on config.admin (unrestricted config edits).
      admin: permissions.includes("config.admin"),
      editablePaths: st.config_editable_paths || [],
    };
  }
  return CALLER_PERMS[key];
}

/* Whether the current server's caller holds a permission (UX gating only — the
 * backend is the real enforcer and 403s a request the caller may not make). */
async function hasPerm(perm) {
  const perms = await callerPerms();
  return perms.permissions.includes(perm);
}

/* Show the Audit nav item only when this server's caller holds audit.read
 * (UX only — the endpoint 403s without it). Hidden when /status is unreachable. */
async function updateAuditNav() {
  const item = $('#nav [data-view="audit"]');
  if (!item) return;
  let visible = false;
  try { visible = await hasPerm("audit.read"); } catch { /* keep hidden */ }
  item.style.display = visible ? "" : "none";
}

/* Remove any `[data-perm]` control the caller lacks the permission for. UX
 * only; the backend still enforces every action. */
async function gatePerms(root = main) {
  const perms = await callerPerms();
  root.querySelectorAll("[data-perm]").forEach((el) => {
    if (!perms.permissions.includes(el.dataset.perm)) el.remove();
  });
}

/* Mirrors the backend's `_non_admin_may_change`: a dotted config path is
 * editable if the caller is admin, or the path equals / sits beneath a
 * whitelisted prefix. */
function pathEditable(fullPath, perms) {
  if (perms.admin) return true;
  return perms.editablePaths.some((p) => fullPath === p || fullPath.startsWith(`${p}.`));
}

/* Whether a top-level section has any non-admin-editable field (else its tab is
 * hidden for non-admins — e.g. `api`). */
function sectionEditable(section, perms) {
  if (perms.admin) return true;
  return perms.editablePaths.some(
    (p) => p === section || p.startsWith(`${section}.`) || section.startsWith(`${p}.`),
  );
}
const resolveRef = (node) => (node && node.$ref ? schemaDef(node.$ref.split("/").pop()) : node);

/* anyOf [X, null] → {node: X, nullable: true} */
function unwrapNullable(node) {
  if (!node.anyOf) return { node, nullable: false };
  const members = node.anyOf.filter((n) => n.type !== "null");
  return {
    node: members.length === 1 ? members[0] : { anyOf: members },
    nullable: members.length !== node.anyOf.length,
  };
}

/* $ref members of an anyOf carrying a `type` discriminator — the
 * notifications provider union. New providers appear automatically. */
function unionMemberDefs(node) {
  if (!node.anyOf) return [];
  return node.anyOf
    .filter((n) => n.$ref).map((n) => n.$ref.split("/").pop())
    .filter((name) => {
      const t = schemaDef(name)?.properties?.type;
      return t !== undefined && (t.const ?? t.default) !== undefined;
    });
}
const discriminatorOf = (defName) => {
  const t = schemaDef(defName).properties.type;
  return t.const ?? t.default;
};

function schemaObjectHtml(def, value, prefix, skip = []) {
  return Object.entries(def.properties || {})
    .filter(([key]) => !skip.includes(key))
    .map(([key, node]) =>
      schemaFieldHtml(key, node, value == null ? undefined : value[key], prefix ? `${prefix}.${key}` : key))
    .join("");
}

function schemaFieldHtml(key, rawNode, value, path) {
  const union = unionMemberDefs(rawNode);
  const { node: bare, nullable } = unwrapNullable(rawNode);
  if (union.length) {
    const current = union.find((n) => discriminatorOf(n) === value?.type) || null;
    return `<div class="field"><span class="field-label">${esc(key)}</span>
      <select data-union="${esc(path)}">
        ${nullable ? `<option value="">none</option>` : ""}
        ${union.map((n) => `<option value="${esc(n)}" ${n === current ? "selected" : ""}>${esc(discriminatorOf(n))}</option>`).join("")}
      </select>
      <div data-union-fields="${esc(path)}">
        ${current ? `<fieldset class="nested">${schemaObjectHtml(schemaDef(current), value, path, ["type"])}</fieldset>` : ""}
      </div></div>`;
  }
  const node = resolveRef(bare);
  const id = `sf-${path}`;
  if (node.enum) {
    return `<label class="field"><span>${esc(key)}</span>
      <select id="${esc(id)}" data-nullable="${nullable}">
        ${nullable ? `<option value="" ${value == null ? "selected" : ""}>—</option>` : ""}
        ${node.enum.map((v) => `<option ${v === (value ?? node.default) ? "selected" : ""}>${esc(v)}</option>`).join("")}
      </select></label>`;
  }
  if (node.type === "boolean") {
    return `<label class="check"><input type="checkbox" class="toggle" id="${esc(id)}" ${(value ?? node.default) ? "checked" : ""}> ${esc(key)}</label>`;
  }
  if (node.type === "integer" || node.type === "number") {
    return `<label class="field"><span>${esc(key)}${nullable ? ' <span class="muted">(empty = null/default)</span>' : ""}</span>
      <input type="number" id="${esc(id)}" data-nullable="${nullable}"
        ${node.type === "integer" ? 'step="1"' : ""}
        ${node.minimum != null ? `min="${node.minimum}"` : ""}
        ${node.exclusiveMinimum != null ? `min="${node.exclusiveMinimum + 1}"` : ""}
        value="${esc(value ?? node.default ?? "")}"></label>`;
  }
  if (node.type === "string") {
    return `<label class="field"><span>${esc(key)}${nullable ? ' <span class="muted">(empty = null)</span>' : ""}</span>
      <input type="text" id="${esc(id)}" class="mono" data-nullable="${nullable}" value="${esc(value ?? node.default ?? "")}"></label>`;
  }
  if (node.type === "array" && resolveRef(node.items || {}).type === "string") {
    return `<label class="field"><span>${esc(key)} <span class="muted">(comma-separated list)</span></span>
      <input type="text" id="${esc(id)}" class="mono" data-kind="strlist" value="${esc((value || []).join(", "))}"></label>`;
  }
  if (node.type === "object" && node.properties) {
    const body = schemaObjectHtml(node, value, path);
    if (nullable) {
      const on = value != null;
      return `<div class="subform">
        <label class="check"><input type="checkbox" class="toggle" data-null-toggle="${esc(path)}" ${on ? "checked" : ""}>
          ${esc(key)} <span class="muted small">(off = null)</span></label>
        <fieldset class="nested" data-fields-for="${esc(path)}" ${on ? "" : "hidden"}>${body}</fieldset>
      </div>`;
    }
    return `<fieldset class="nested"><legend>${esc(key)}</legend>${body}</fieldset>`;
  }
  return `<label class="field"><span>${esc(key)} <span class="muted">(JSON)</span></span>
    <textarea class="json-edit" style="min-height:90px" id="${esc(id)}" data-kind="json">${esc(JSON.stringify(value ?? node.default ?? null, null, 2))}</textarea></label>`;
}

function collectSchemaObject(def, root, prefix, skip = []) {
  const out = {};
  for (const [key, node] of Object.entries(def.properties || {})) {
    if (skip.includes(key)) continue;
    out[key] = collectSchemaField(node, root, prefix ? `${prefix}.${key}` : key);
  }
  return out;
}

function collectSchemaField(rawNode, root, path) {
  const union = unionMemberDefs(rawNode);
  const { node: bare, nullable } = unwrapNullable(rawNode);
  if (union.length) {
    const select = root.querySelector(`[data-union="${path}"]`);
    if (!select || !select.value) return null;
    const member = collectSchemaObject(schemaDef(select.value), root, path, ["type"]);
    member.type = discriminatorOf(select.value);
    return member;
  }
  const node = resolveRef(bare);
  if (node.type === "object" && node.properties) {
    const toggle = root.querySelector(`[data-null-toggle="${path}"]`);
    if (nullable && toggle && !toggle.checked) return null;
    return collectSchemaObject(node, root, path);
  }
  const el = root.querySelector(`[id="sf-${path}"]`);
  if (!el) return null;
  if (el.dataset.kind === "json") {
    try { return JSON.parse(el.value); }
    catch { throw new Error(`${path}: invalid JSON`); }
  }
  if (el.dataset.kind === "strlist") return el.value.split(",").map((s) => s.trim()).filter(Boolean);
  if (el.type === "checkbox") return el.checked;
  if (el.type === "number") return el.value === "" ? null : Number(el.value);
  if (el.value === "" && el.dataset.nullable === "true") return null;
  return el.value;
}

function wireSchemaForm(root) {
  root.querySelectorAll("[data-null-toggle]").forEach((toggle) => {
    toggle.addEventListener("change", () => {
      const fields = root.querySelector(`[data-fields-for="${toggle.dataset.nullToggle}"]`);
      if (fields) fields.hidden = !toggle.checked;
    });
  });
  root.querySelectorAll("[data-union]").forEach((select) => {
    select.addEventListener("change", () => {
      const container = root.querySelector(`[data-union-fields="${select.dataset.union}"]`);
      container.innerHTML = select.value
        ? `<fieldset class="nested">${schemaObjectHtml(schemaDef(select.value), null, select.dataset.union, ["type"])}</fieldset>`
        : "";
    });
  });
}

async function renderConfig(root = main, opts = {}) {
  const [config, , perms] = await Promise.all([api("/config"), configSchema(), callerPerms()]);
  // clusters/hypervisors/VMs are managed on the dedicated Clusters page, and
  // repositories on the dedicated Repositories page — not as raw JSON here.
  // `enabled` is the service-level flag owned by serve-api (not part of the
  // AppConfig schema the UI edits), so it gets no tab. A non-admin only sees
  // sections it can edit at least one field in (so `api`, which is entirely
  // admin-only, gets no tab).
  const sections = Object.keys(config)
    .filter((s) => s !== "clusters" && s !== "enabled" && s !== "repositories")
    .filter((s) => sectionEditable(s, perms));
  let active = sections[0];

  function tabBody() {
    const footer = `<div class="form-error" id="cfg-error"></div>
      <div class="modal-actions" style="justify-content:flex-start">
        <button class="primary" id="cfg-save">Save ${esc(active)}</button>
      </div>`;
    // every shown section is a pydantic object (clusters is managed elsewhere)
    return schemaObjectHtml(resolveRef(CONFIG_SCHEMA.properties[active]), config[active], "") + footer;
  }

  // Disable inputs a non-admin may not edit (their current values are kept in
  // the DOM, so the full-section save round-trips unchanged and passes the
  // backend check). Admins skip this entirely.
  function gateFields(root) {
    if (perms.admin) return;
    root.querySelectorAll('[id^="sf-"]').forEach((el) => {
      const fullPath = `${active}.${el.id.slice(3)}`;
      if (pathEditable(fullPath, perms)) return;
      el.disabled = true;
      el.title = "admin only";
      const label = el.closest(".field, .check");
      if (label) label.classList.add("admin-only");
    });
  }

  function collect() {
    return collectSchemaObject(resolveRef(CONFIG_SCHEMA.properties[active]), $("#cfg-body"), "");
  }

  function render() {
    const gateNote = perms.admin ? "" :
      ` Fields marked <span class="admin-only-tag">admin only</span> can only be changed with the admin certificate.`;
    // Embedded (server-detail Config tab) drops the page H1 — the detail page
    // supplies its own header.
    const head = opts.embedded ? "" : `<h1>Config</h1>`;
    root.innerHTML = `${head}
      <p class="muted small">Saving replaces the whole section (the full config is re-validated
      server-side, other sections untouched). Secrets are shown redacted — re-enter them before
      saving a section that contains any.${gateNote}</p>
      <div class="tabs">${sections.map((s) =>
      `<button class="tab ${s === active ? "active" : ""}" data-tab="${esc(s)}">${esc(s)}</button>`).join("")}</div>
      <div class="panel" id="cfg-body">${tabBody()}</div>`;
    wireSchemaForm($("#cfg-body"));
    gateFields($("#cfg-body"));
    root.querySelectorAll("[data-tab]").forEach((tab) => {
      tab.onclick = () => { active = tab.dataset.tab; render(); };
    });
    $("#cfg-save").onclick = async () => {
      let body;
      try { body = collect(); }
      catch (err) { $("#cfg-error").textContent = err.message; return; }
      try {
        config[active] = await api(`/config/${encodeURIComponent(active)}`, { method: "PUT", body });
        toast(`config section '${active}' saved`, "success");
        render();
      } catch (err) {
        $("#cfg-error").textContent = err.message;
      }
    };
  }
  render();
}

/* ---------------- theme + user menu ---------------- */

/* Three modes: "light" | "dark" | "system". System (the default) stores nothing
 * and leaves data-theme unset, so the CSS prefers-color-scheme rules apply and
 * the UI tracks the OS live. Light/dark pin the attribute. */
function currentTheme() {
  try { return localStorage.getItem("nc-theme") || "system"; } catch { return "system"; }
}

function applyTheme(mode) {
  try {
    if (mode === "system") {
      localStorage.removeItem("nc-theme");
      delete document.documentElement.dataset.theme;
    } else {
      localStorage.setItem("nc-theme", mode);
      document.documentElement.dataset.theme = mode;
    }
  } catch { /* storage unavailable — theme is best-effort */ }
  rethemeCharts();  // ECharts has no live setTheme — re-render under the new one
  renderUserMenu(); // reflect the active segment
}

/* Track OS changes while in system mode so ECharts re-themes live (CSS updates
 * on its own via the media query). */
function initTheme() {
  const mq = window.matchMedia && window.matchMedia("(prefers-color-scheme: light)");
  if (mq && mq.addEventListener) {
    mq.addEventListener("change", () => { if (currentTheme() === "system") rethemeCharts(); });
  }
  const chip = $("#user-chip");
  if (chip) chip.addEventListener("click", (e) => {
    e.stopPropagation();
    $("#user-menu").hidden ? openUserMenu() : closeUserMenu();
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest("#user-area")) closeUserMenu();
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeUserMenu(); });
}

function renderUserMenu() {
  const menu = $("#user-menu");
  if (!menu) return;
  const t = currentTheme();
  const seg = (v, icon, lbl) =>
    `<button type="button" class="${t === v ? "active" : ""}" data-theme-set="${v}"><span class="ti">${icon}</span>${lbl}</button>`;
  menu.innerHTML = `
    <div class="menu-section-label">Theme</div>
    <div class="theme-seg">${seg("light", "☀", "Light")}${seg("dark", "☾", "Dark")}${seg("system", "🖳", "System")}</div>
    <button type="button" class="menu-item danger" id="menu-signout"><span class="nav-icon">⏻</span> Sign out</button>`;
  menu.querySelectorAll("[data-theme-set]").forEach((b) =>
    b.addEventListener("click", (e) => { e.stopPropagation(); applyTheme(b.dataset.themeSet); }));
  $("#menu-signout").addEventListener("click", (e) => { e.stopPropagation(); closeUserMenu(); logout(); });
}

function openUserMenu() {
  const m = $("#user-menu");
  if (!m) return;
  renderUserMenu();
  m.hidden = false;
  $("#user-chip").classList.add("open");
  $("#user-chip").setAttribute("aria-expanded", "true");
}

function closeUserMenu() {
  const m = $("#user-menu");
  if (!m || m.hidden) return;
  m.hidden = true;
  $("#user-chip").classList.remove("open");
  $("#user-chip").setAttribute("aria-expanded", "false");
}

/* Fill the user chip: avatar initials + email + role. textContent throughout so
 * a claim-derived value can never inject markup. */
function renderUserChip(user, role) {
  const chip = $("#user-chip");
  if (!chip) return;
  const initials = (user || "?").replace(/@.*/, "").split(/[.\-_ ]+/)
    .filter(Boolean).slice(0, 2).map((s) => s[0].toUpperCase()).join("") || "?";
  chip.textContent = "";
  const av = document.createElement("span");
  av.className = "user-avatar";
  av.textContent = initials;
  const lines = document.createElement("span");
  lines.className = "user-chip-lines";
  const email = document.createElement("span");
  email.className = "user-chip-email";
  email.title = user;
  email.textContent = user;
  lines.appendChild(email);
  if (role) {
    const r = document.createElement("span");
    r.className = "user-chip-role";
    r.textContent = role;
    lines.appendChild(r);
  }
  const chev = document.createElement("span");
  chev.className = "chev";
  chev.textContent = "▴";
  chip.append(av, lines, chev);
}

/* ---------------- auth + server selection ---------------- */

/* The sidebar is hidden on the login screen; the login card centers in #main. */
function showAppChrome(show) {
  const sidebar = document.querySelector(".sidebar");
  if (sidebar) sidebar.style.display = show ? "flex" : "none";
  const area = $("#user-area");
  if (area) area.style.display = show && authMode !== "none" ? "block" : "none";
}

function populateServerPicker() {
  const sel = $("#scope");
  if (!sel) return;
  const multi = availableServers.length > 1;
  const allOpt = multi
    ? `<option value="${ALL}" ${isAllScope() ? "selected" : ""}>All servers</option>`
    : "";
  const cur = isAllScope() ? ALL : currentServer;
  sel.innerHTML =
    allOpt +
    availableServers
      .map((s) => `<option value="${esc(s.id)}" ${s.id === cur ? "selected" : ""}>${esc(s.label)}</option>`)
      .join("");
  sel.onchange = () => setScope(sel.value);
  // Only worth showing when there's a choice to make.
  $("#scope-wrap").style.display = multi ? "block" : "none";
}

/* Change the view scope. "__all__" = cross-server (fleet cache); otherwise a
 * specific server, which also becomes the active server for per-server views. */
function setScope(value) {
  scope = value;
  localStorage.setItem("nc-scope", value);
  // The active real server backing per-server views / streams / permissions.
  const active = value === ALL ? availableServers[0]?.id || currentServer : value;
  if (active !== currentServer) focusServer(active);
  else refreshServerBindings();  // same server, new scope: re-bind streams/nav
  route();
}

/* Fetch session state; render the app if authed, the login screen otherwise. */
async function boot() {
  let me;
  try {
    const resp = await fetch("/auth/me");
    if (resp.status === 401) { renderLogin(); return; }
    me = await resp.json();
  } catch {
    main.innerHTML = `<div class="panel">Cannot reach the web UI server.</div>`;
    return;
  }
  authMode = me.mode;
  authRole = me.role || null;
  if (authMode !== "none" && me.user) renderUserChip(me.user, me.role);
  availableServers = me.servers || [];
  if (!availableServers.some((s) => s.id === currentServer)) {
    currentServer = availableServers[0]?.id || null;
    if (currentServer) localStorage.setItem("nc-server", currentServer);
  }
  if (!currentServer) {
    main.innerHTML = `<div class="panel">No backup servers are configured.</div>`;
    return;
  }
  // Resolve the persisted scope: keep "__all__" only with >1 server; otherwise
  // pin to a specific server (the active one). Single-server → no all-scope.
  if (scope === ALL && availableServers.length < 2) scope = currentServer;
  if (scope !== ALL && !availableServers.some((s) => s.id === scope)) {
    scope = currentServer;
  }
  showAppChrome(true);
  populateServerPicker();
  renderNav();  // also runs updateAuditNav
  loadFooterVersion();
  installActivityKeepalive();
  connectEvents();
  connectMetricsStream();
  route();
}

/* Footer build tag, from the selected server's /status. Best-effort. */
async function loadFooterVersion() {
  const el = $("#footer-version");
  if (!el) return;
  try {
    const st = await api("/status");
    el.textContent = st.version ? `nc-backup · v${st.version}` : "";
  } catch { el.textContent = ""; }
}

/* Keep the server-side idle clock alive on genuine user activity (mouse/keyboard),
   not just backend-driven fetches. A hit on /auth/me flows through the gateway's
   auth check, refreshing `last_seen` (and renewing the OAuth token if due).
   Throttled so a burst of events costs at most one request per KEEPALIVE_GAP. */
let keepaliveInstalled = false;
function installActivityKeepalive() {
  if (keepaliveInstalled || authMode === "none") return;
  keepaliveInstalled = true;
  const KEEPALIVE_GAP = 5 * 60 * 1000; // ≤1 ping / 5 min (idle timeout is ≥ that)
  let lastPing = Date.now();
  const ping = () => {
    if (document.hidden) return;
    const now = Date.now();
    if (now - lastPing < KEEPALIVE_GAP) return;
    lastPing = now;
    fetch("/auth/me").catch(() => {});
  };
  for (const ev of ["mousemove", "mousedown", "keydown", "touchstart"]) {
    window.addEventListener(ev, ping, { passive: true });
  }
}

function renderLogin() {
  disconnectEvents();
  disconnectMetricsStream();
  disposeCharts(true);
  showAppChrome(false);
  // Fetch mode if we don't know it yet (first load lands here on 401).
  const modePromise = authMode !== "none"
    ? Promise.resolve(authMode)
    : fetch("/auth/me").then((r) => r.status === 401 ? r.json().then((d) => d.mode || "local").catch(() => "local") : "local").catch(() => "local");
  Promise.resolve(modePromise).then((mode) => {
    authMode = mode;
    const body = mode === "oauth"
      ? `<p class="muted">Sign in to continue.</p>
         <button class="primary" id="sso-btn" style="width:100%">Sign in with SSO</button>`
      : `<label class="field"><span>Username</span><input type="text" id="login-user" autocomplete="username"></label>
         <label class="field"><span>Password</span><input type="password" id="login-pass" autocomplete="current-password"></label>
         <div class="form-error" id="login-error"></div>
         <button class="primary" id="login-btn" style="width:100%">Sign in</button>`;
    main.innerHTML = `<div class="login-wrap"><div class="panel login-card">
      <div class="brand" style="justify-content:center; padding-top:0">
        <span class="brand-mark">nc</span><span class="brand-name">backup</span>
      </div>${body}</div></div>`;
    if (mode === "oauth") {
      $("#sso-btn").onclick = () => { location.href = "/auth/login"; };
    } else {
      const submit = async () => {
        const username = $("#login-user").value.trim();
        const password = $("#login-pass").value;
        try {
          const resp = await fetch("/auth/login", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ username, password }),
          });
          if (!resp.ok) {
            const d = await resp.json().catch(() => ({}));
            $("#login-error").textContent = d.detail || "sign-in failed";
            return;
          }
          boot();
        } catch {
          $("#login-error").textContent = "cannot reach the server";
        }
      };
      $("#login-btn").onclick = submit;
      $("#login-pass").onkeydown = (e) => { if (e.key === "Enter") submit(); };
      $("#login-user").focus();
    }
  });
}

async function logout() {
  await fetch("/auth/logout", { method: "POST" }).catch(() => { });
  authMode = "none";  // force renderLogin to re-derive mode from /auth/me
  CALLER_PERMS = {};  // drop cached per-server permissions
  renderLogin();
}

/* ---------------- boot ---------------- */

registerEchartsThemes();
initTheme();
boot();
