/* Chart series colors — the single source for every hardcoded series color. */

import { addLiveChart } from "./live.js";
import { esc, fleet, nameVms, serverLabel, sinceQ, vmShort } from "./core.js";
export const C_BLUE = "#4a90d9", C_TERRA = "#e2725b", C_GREEN = "#5cb85c", C_GOLD = "#c9a227";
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

/* Bucket width for success-rate series: ~1 bucket per minute of window, ≥1h. */
export function successBucket(since) {
  const secs = since ? Math.round((Date.now() - Date.parse(since)) / 1000) : null;
  return secs ? Math.max(3600, Math.round(secs / 60)) : 86400;
}

/* All-scope trend loaders (fleet cache), shared by the dashboard and the
 * Metrics page: one series per server. */
export async function fleetSuccessLoader(since) {
  const d = await fleet(`/metrics/success?bucket=${successBucket(since)}${sinceQ(since, "&")}`);
  return bySrvSeries(d.samples, (s) => ({ x: Date.parse(s.ts), y: s.total ? Math.round((100 * s.succeeded) / s.total) : null }));
}
export function fleetBackupBarsLoader(field, limit = 1000) {
  return async (since) => {
    const d = await fleet(`/metrics/backups?kind=backup&limit=${limit}${sinceQ(since, "&")}`);
    await nameVms(d.samples);  // the bars name VMs in their tooltip
    return backupBars(d.samples, field, { server: true });
  };
}

/* Compact category label for per-backup bars: "MM-DD HH:MM · level". */
export function backupBarLabel(iso, level) {
  const d = new Date(iso);
  const p = (n) => String(n).padStart(2, "0");
  const when = `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  return level ? `${when} · ${level}` : when;
}

/* Backup-summary rows -> per-backup bars: one bar per backup, oldest left, on a
 * category axis — so a burst of backups and a quiet night take the same width.
 * Both `/metrics/backups` (no uuid) and the fleet cache return rows newest-first,
 * hence the sort. The identity (server · VM · level) goes in each category's
 * `sub`, which buildBarOption renders in the tooltip, keeping the axis short. */
export function backupBars(samples, field, opts = {}) {
  const rows = (samples || [])
    .filter((s) => s[field] != null)
    .sort((a, b) => Date.parse(a.ts) - Date.parse(b.ts));
  return {
    categories: rows.map((s) => ({
      label: backupBarLabel(s.ts),
      sub: [opts.server && s.server_id ? serverLabel(s.server_id) : null,
        vmShort(s.uuid), s.level].filter(Boolean).join(" · "),
    })),
    series: [{ label: opts.label || field.replace(/_.*/, ""), color: opts.color, data: rows.map((s) => s[field]) }],
  };
}

/* Split fleet-metrics samples (each carrying `server_id`) into one chart series
 * per server, mapping each row to a {x,y} point via `pt`. */
export function bySrvSeries(samples, pt) {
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
export function registerEchartsThemes() {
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
export function disposeCharts(force = false) {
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
export function rethemeCharts() {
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
export function fmtSecs(v) {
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
 * data = {categories:[{label,sub?}], series:[{label?,color?,data:[num|null]}]}
 * `sub` is per-bar detail too long for the axis (e.g. server · VM · level); it
 * shows under the label in the tooltip. */
function buildBarOption(data, opts) {
  const fy = _NUMFMT(opts.fmtY);
  const cats = (data.categories || []).map((c) => c.label);
  const subs = (data.categories || []).map((c) => c.sub || "");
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
      // Hand-built (not valueFormatter) so `sub` gets its own line. Everything
      // interpolated here is data — escape it.
      formatter: (ps) => {
        const i = ps[0]?.dataIndex ?? 0;
        const rows = ps.filter((p) => p.value != null)
          .map((p) => `${p.marker}${esc(p.seriesName)} <b>${esc(fy(p.value))}</b>`);
        return [
          esc(cats[i] || ""),
          subs[i] ? `<span style="opacity:.7">${esc(subs[i])}</span>` : "",
          ...rows,
        ].filter(Boolean).join("<br>");
      },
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

/* Mount an ECharts chart with its own range selector into `parent`.
 *   loader(sinceISO|null) -> Promise<series[]>            (time charts)
 *                          | Promise<{categories, series}> (bar charts)
 *   opts: {title, titleHtml, type, defaultRange, ranges, noRange, domain, fmtY,
 *          connectGaps, zeroFill, live, kind, height, onInit}
 * `title` is escaped; `titleHtml` is literal markup and must never carry data.
 * Registers with liveCharts (live redraw) + activeCharts (dispose/retheme). */
export function ncChart(parent, loader, opts = {}) {
  const def = opts.defaultRange === undefined ? 86400 : opts.defaultRange;
  const rangeOpts = opts.ranges || RANGE_OPTS;
  const card = document.createElement("div");
  card.className = "metric";
  card.innerHTML = `
    <div class="metric-head">
      <h3>${opts.titleHtml || esc(opts.title || "")}</h3>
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
  addLiveChart({ draw: () => draw(false), live: !!opts.live, kind: opts.kind });
  draw();
  return draw;
}

/* A donut gauge showing 0–100%. `center` overrides the middle label. */
export function svgGauge(percent, opts = {}) {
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
export function ratePoints(samples, field) {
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
