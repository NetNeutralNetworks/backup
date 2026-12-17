/* ---------------- global live events (SSE) ---------------- */

import { liveCharts, liveListeners } from "./state.js";
import { $, fmtDuration, serverBase } from "./core.js";

let eventSource = null;          // the current server's global stream

export function connectEvents() {
  disconnectEvents();
  const source = new EventSource(`${serverBase()}/api/v1/jobs/stream`);
  eventSource = source;
  source.onopen = () => setConn(true);
  source.onerror = () => setConn(false); // EventSource auto-reconnects
  source.onmessage = (msg) => {
    let event;
    try { event = JSON.parse(msg.data); } catch { return; }
    for (const cb of liveListeners) cb(event);
  };
}

/* Tear down the current stream (on logout / server switch). */
export function disconnectEvents() {
  if (eventSource) { eventSource.close(); eventSource = null; }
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
 * down (metrics disabled, old server), a slow fallback timer takes over.
 * The stream is open only while the page has a live chart (`addLiveChart`):
 * a browser allows few connections per origin and each stream holds one. */
let metricsSource = null;
let metricsStreamUp = false;
const pendingRedraws = new Set();
let redrawTimer = null;

export function scheduleLiveRedraw(kind) {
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

/* Register a chart for redraws; a live one opens the metrics stream. */
export function addLiveChart(chart) {
  liveCharts.push(chart);
  if (chart.live && !metricsSource) connectMetricsStream();
}

/* Point an open stream at the server now active. */
export function rebindMetricsStream() {
  if (metricsSource) connectMetricsStream();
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

export function disconnectMetricsStream() {
  if (metricsSource) { metricsSource.close(); metricsSource = null; }
  metricsStreamUp = false;
}

/* ---------------- aggregate fleet events (SSE) ----------------
 * In all-scope, the cross-server Jobs/Audit pages update live from every server
 * via the gateway's broker-fed /fleet/{jobs,audit}/stream. Opened per page (see
 * renderJobs/renderAudit) and closed on navigation via onCleanup. Each frame is
 * {server_id, job|row}. */
export function openFleetStream(path, onEvent) {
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

/* Live SSE relay for the all-scope Metrics page: the gateway multiplexes each
 * backend's /metrics/stream. Each event {server_id, type, data} just triggers a
 * (throttled, per-type) redraw of the matching live charts, which re-read via
 * fleetCached — so a 3s host tick doesn't fan out on every sample. */
export function connectFleetMetricsStream() {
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


/* Upsert one fleet job event into a newest-first rows array keyed by
 * (server_id, id): merge into the matching row, else insert, re-sort by
 * created_at desc and trim to `limit`. Mutates `rows`. */
export function upsertJobEvent(rows, ev, limit) {
  const j = { ...ev.job, server_id: ev.server_id };
  const i = rows.findIndex((r) => r.server_id === j.server_id && r.id === j.id);
  if (i >= 0) rows[i] = { ...rows[i], ...j };
  else {
    rows.unshift(j);
    rows.sort((a, b) => (b.created_at || "").localeCompare(a.created_at || ""));
    if (rows.length > limit) rows.length = limit;
  }
}
