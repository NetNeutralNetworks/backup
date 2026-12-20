/* ---------------- helpers ---------------- */

import {
  ALL,
  CALLER_PERMS,
  availableServers,
  currentServer,
  scope,
  setCallerPerms,
  setCurrentServer,
  vmNames,
} from "./state.js";
import { connectEvents, rebindMetricsStream } from "./live.js";
import { renderLogin } from "./main.js";

export const $ = (sel, root = document) => root.querySelector(sel);
export const main = $("#main");

/* Data-plane origin for the selected server (api() paths are relative to this). */
export function serverBase() {
  return `/s/${encodeURIComponent(currentServer)}`;
}

/* The {id, label, url} of the currently selected backup server. */
export function currentServerInfo() {
  return availableServers.find((s) => s.id === currentServer) || null;
}

/* Cross-server ("all servers") view scope. */
export function isAllScope() {
  return scope === ALL;
}

export function serverLabel(id) {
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
export function srvChip(id) {
  return `<span class="srv-chip"><span class="dot dot-ok"></span>${esc(serverLabel(id))}</span>`;
}

/* Find a row by uuid, disambiguated by owning server in all-scope: the same uuid
 * can exist on several backup servers. */
export function findOn(rows, server, uuid) {
  return rows.find((r) => r.uuid === uuid && (!server || !r.server || r.server === server));
}

/* The per-page scope/freshness line. In all-scope it reports the aggregation
 * cache freshness (from a payload's `as_of` map); otherwise the active server. */
export function scopeContextHtml(asOf) {
  if (isAllScope()) {
    const times = Object.values(asOf || {}).filter(Boolean).sort();
    const freshest = times.length ? times[times.length - 1] : null;
    const badge = freshest
      ? `<span class="cache-badge" title="Cross-server views are served from the gateway's local cache, reconciled from each server and topped up by live event-stream deltas.">◴ aggregated from gateway cache · reconciled ${esc(agoText(freshest))}</span>`
      : `<span class="cache-badge warn">◴ cache warming…</span>`;
    return `<div class="ctx-line">Showing <span class="srv-tag">all backup servers</span> ${badge}</div>`;
  }
  return serverCtxHtml();
}

/* Context line for cross-server views polled live from each server (clusters,
 * repositories — not held in the fleet cache). */
export function fanoutCtxHtml() {
  return `<div class="ctx-line">Showing <span class="srv-tag">all backup servers</span>
    <span class="cache-badge ok" title="Polled live from each server (not the aggregation cache)">● all servers · live</span></div>`;
}

/* Per-server context line (the active server + a live indicator). Used where a
 * view is inherently single-server even under all-scope (e.g. config). */
export function serverCtxHtml() {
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
export function hvCells(hv) {
  return `<td class="mono small">${esc(hv.fqdn || "")}</td>
    <td class="mono small" title="${esc(hv.uri)}">${esc(resolveUri(hv))}</td>
    <td class="small">${esc(hv.nbd_ip || hv.fqdn || "")}${hv.nbd_tls ? " · tls" : ""}</td>`;
}

/* Best-effort client-side mirror of the server's Hypervisor.uri validation
 * (config.py _validate_uri) — catches the common mistakes before submit. The
 * server's 422 stays authoritative and renders inline if anything slips past. */
const HV_URI_SCHEMES = ["qemu", "qemu+ssh", "qemu+tls"];
export function hypervisorUriError(uri, fqdn) {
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

export function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

/* Escape for a JS string literal inside an inline handler attribute, e.g.
 * onclick="f('${escJs(x)}')". esc() is unsafe there: the browser HTML-decodes
 * the attribute before compiling the JS, turning &#39; back into a live quote.
 * \xNN / \uNNNN carry no HTML-special characters, so they survive decoding. */
export function escJs(value) {
  return String(value ?? "").replace(/[^A-Za-z0-9_.-]/g, (c) => {
    const n = c.charCodeAt(0);
    return n < 256
      ? `\\x${n.toString(16).padStart(2, "0")}`
      : `\\u${n.toString(16).padStart(4, "0")}`;
  });
}

export function fmtBytes(n) {
  if (n == null) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  let v = Number(n);
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(v >= 100 || i === 0 ? 0 : 1)} ${units[i]}`;
}

export function fmtRate(bps) {
  if (bps == null) return "—";
  return `${fmtBytes(bps)}/s`;
}

// Byte count as the shortest string parseSize() maps back to the SAME number —
// for size *inputs*, where fmtBytes' rounding would silently rewrite the stored
// value on a save the user never touched. Falls back to the plain integer when
// no unit divides it exactly.
const _EXACT_UNITS = [
  ["TiB", 1024 ** 4], ["GiB", 1024 ** 3], ["MiB", 1024 ** 2], ["KiB", 1024],
  ["TB", 1e12], ["GB", 1e9], ["MB", 1e6], ["KB", 1e3],
];
export function fmtSize(n) {
  if (n == null) return "";
  if (n === 0) return "0";
  for (const [unit, size] of _EXACT_UNITS) {
    if (n % size === 0) return `${n / size}${unit}`;
  }
  return String(n);
}

/* Storage-pressure coloring shared by every usage bar/tile. */
export function usageClass(pct) { return pct > 90 ? "err" : pct > 75 ? "warn" : ""; }

/* Sum total/used/free bytes across repositories; `get` maps a row to the object
 * carrying the *_bytes fields (e.g. r.latest for fleet snapshots). */
function sumRepoBytes(repos, get = (r) => r) {
  return (repos || []).reduce((a, r) => {
    const l = get(r) || {};
    a.total += l.total_bytes || 0; a.used += l.used_bytes || 0; a.free += l.free_bytes || 0;
    return a;
  }, { total: 0, used: 0, free: 0 });
}

export function sinceQ(since, joiner = "?") { return since ? `${joiner}since=${encodeURIComponent(since)}` : ""; }
export function fmtPct(v) { return `${Math.round(v)}%`; }
export function fmtCores(v) { return `${v.toFixed(2)} cores`; }

/* Trailing-edge debounce (coalesces live-event refresh bursts). */
export function debounce(fn, ms) {
  let t;
  return () => { clearTimeout(t); t = setTimeout(fn, ms); };
}

/* Short-TTL GET memo: callers hitting the same endpoint+window in one redraw tick
 * share a single in-flight request. Caches the promise, so synchronous callers in
 * a tick get the same one; a failed read is not kept. Idempotent reads only,
 * never mutations. `.clear()` forgets everything. */
function memoized(fetcher, defaultTtl) {
  const cache = new Map();  // path -> {at, promise}
  const get = (path, ttl = defaultTtl) => {
    const now = Date.now();
    const hit = cache.get(path);
    if (hit && now - hit.at < ttl) return hit.promise;
    const promise = fetcher(path);
    cache.set(path, { at: now, promise });
    promise.catch(() => { if (cache.get(path)?.promise === promise) cache.delete(path); });
    if (cache.size > 128) {  // opportunistic eviction of stale entries
      for (const [k, v] of cache) if (now - v.at >= ttl) cache.delete(k);
    }
    return promise;
  };
  get.clear = () => cache.clear();
  return get;
}
export const cachedApi = memoized((path) => api(path), 1500);
/* Same memo for gateway /fleet/* GETs, so a redraw burst across all-scope
 * charts sharing one `since` collapses into one upstream fan-out. Separate
 * cache: fleet paths aren't server-scoped. */
export const fleetCached = memoized((path) => fleet(path), 2500);

// Inverse of fmtBytes: "1MB"/"2.3GiB"/"500K" → bytes, since the API is bytes-only.
// null for empty input (field unset), NaN for unparseable (caller shows an error).
export function parseSize(str) {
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

export function fmtTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return esc(iso);
  return d.toLocaleString(undefined, {
    month: "short", day: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  });
}

// Options for a restore-point <select>, shared by the mount and restore dialogs:
// a "whole chain" default, then each point as `point <i> · <date> · <token>`.
// `times` maps a token -> ISO; the last point equals the whole chain.
export function restorePointOptions(points, times) {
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

export function fmtDuration(startIso, endIso) {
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
export function elapsedHtml(startIso, endIso) {
  if (!startIso) return "—";
  const attr = endIso ? "" : ` data-elapsed-start="${esc(startIso)}"`;
  return `<span${attr}>${fmtDuration(startIso, endIso)}</span>`;
}

// Hypervisor reachability badge (reuses the job-pill palette): up=green,
// down=red, unverified=amber, checking/unknown=neutral.
export function hvStatusPill(status) {
  const cls = { up: "pill-succeeded", down: "pill-failed", unverified: "pill-cancelling" }[status]
    || "pill-neutral";
  const label = status === "checking" ? "checking…" : (status || "unknown");
  return `<span class="pill ${cls}">${esc(label)}</span>`;
}

export function pill(status) {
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

export function toast(message, kind = "info") {
  const node = document.createElement("div");
  node.className = `toast ${kind}`;
  node.textContent = message;
  $("#toasts").appendChild(node);
  setTimeout(() => node.remove(), 5000);
}

/* Gateway-local fleet endpoint (cross-server): /fleet/{path}. Not proxied to
 * any single backend. Mutations carry a JSON body (same handling as api()) —
 * the gateway checks Origin + content type server-side. */
export async function fleet(path, options = {}) {
  return handleResponse(await send(`/fleet${path}`, options));
}

/* JSON-encode a non-string body and set the matching Content-Type. */
function withJsonBody(options) {
  const opts = { ...options };
  if (opts.body !== undefined && typeof opts.body !== "string") {
    opts.body = JSON.stringify(opts.body);
    opts.headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  }
  return opts;
}

/* Gateway-local admin endpoint: /gateway/{path}. Edits the gateway's own config
 * (the backup servers it proxies) rather than talking to any backend, so it is
 * admin-only and the mutations are same-origin checked server-side — the browser
 * sets Origin on these automatically. Bodies are JSON, as apiOn does. */
export async function gateway(path, options = {}) {
  return handleResponse(await send(`/gateway${path}`, options));
}

/* Make `id` the active server without changing the view scope — for drilling into
 * one server's detail from a cross-server list. */
export function focusServer(id) {
  if (!id || id === currentServer) return;
  setCurrentServer(id);
  localStorage.setItem("nc-server", id);
  setCallerPerms({});  // permissions are per server
  refreshServerBindings();
}

/* Re-point everything that hangs off the active server: nav gating and the
 * event + metrics streams. (The footer version is the gateway's own, so it
 * doesn't change with the selected server.) */
export function refreshServerBindings() {
  updateAuditNav();
  connectEvents();
  rebindMetricsStream();
}

export async function api(path, options = {}) {
  return apiOn(currentServer, path, options);
}

/* Like `api`, but against a specific server — e.g. scheduling a one-off on the
 * backend the user picked in all-scope. Same body/401/error handling. */
export async function apiOn(serverId, path, options = {}) {
  const url = `/s/${encodeURIComponent(serverId)}/api/v1${path}`;
  return handleResponse(await send(url, options));
}

/* The clusters as they are backed up, without their VMs. They change rarely:
 * one read serves 30 s, per server. */
const backed = memoized((server) => apiOn(server, "/inventory?vms=false"), 30000);

/* [{name, cloudstack, hypervisors, protected}]: what a restore or a VM's
 * connection needs of each cluster. */
export async function backedClusters(server = currentServer) {
  return (await backed(server)).clusters || [];
}

/* The fetch behind every call. One that changes something drops the cached
 * clusters once it is answered, so the next read sees the change. */
async function send(url, options) {
  try {
    return await fetch(url, withJsonBody(options));
  } finally {
    if ((options.method || "GET") !== "GET") backed.clear();
  }
}

/* Shared response handling for every gateway fetch: 401 → login screen; error
 * bodies decoded to a message. A backup server answers `{detail: {code,
 * message, errors?}}`, with one `{loc, msg}` per refused value; the gateway's
 * own endpoints a string or such a list. The error thrown carries the
 * response's `status` and the backup server's `code`. */
async function handleResponse(response) {
  if (response.status === 401) {
    // Session expired / not logged in — drop to the login screen.
    renderLogin();
    throw new Error("authentication required");
  }
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    let code;
    try {
      const data = await response.json();
      const d = data.detail ?? data;
      const refused = Array.isArray(d) ? d : d.errors;
      code = d.code;
      if (typeof d === "string") detail = d;
      else if (refused?.length) {
        // [{loc, msg}, ...] → one line per refused value
        detail = refused.map((e) => `${(e.loc || []).join(".")}: ${e.msg || JSON.stringify(e)}`).join("\n");
      } else detail = d.message || JSON.stringify(d);
    } catch { /* non-JSON error body */ }
    throw Object.assign(new Error(detail), { status: response.status, code });
  }
  if (response.status === 204) return null;
  const type = response.headers.get("content-type") || "";
  return type.includes("json") ? response.json() : response.text();
}

/* ---------------- shared data ---------------- */

/* Aggregate repository `latest` snapshots into a capacity summary:
 * used/total/free bytes, used pct, and the soonest days-until-full. */
export function repoCapacity(repos) {
  const stor = sumRepoBytes(repos, (r) => r.latest);
  const pct = stor.total ? Math.round((100 * stor.used) / stor.total) : null;
  const days = (repos || []).map((r) => r.days_until_full).filter((d) => d != null);
  const soonestFull = days.length ? Math.round(Math.min(...days)) : null;
  return { ...stor, pct, soonestFull };
}

const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const NAME_TTL = 60000;
const NAME_BATCH = 100;  // per request: keeps the URL short
const nameAsked = new Map();  // uuid -> when its name was last learnt or asked for

/* Keep the names of VMs a page has just read. */
export function indexVmNames(vms) {
  for (const vm of vms || []) {
    if (!vm.name) continue;
    vmNames[vm.uuid] = vm.name;
    nameAsked.set(vm.uuid, Date.now());
  }
}

/* Learn the names of the VMs these rows are about, into `vmNames`: a row's
 * own, else asked of the server the row names (or the active one), of a VM
 * once a minute. Best-effort: a row stays labelled by its UUID. */
export async function nameVms(rows) {
  indexVmNames(rows);
  const now = Date.now();
  const ask = new Map();  // server -> uuids
  for (const row of rows || []) {
    const { uuid } = row;
    if (!UUID.test(uuid || "") || now - (nameAsked.get(uuid) || 0) < NAME_TTL) continue;
    nameAsked.set(uuid, now);
    const server = row.server_id || currentServer;
    ask.set(server, [...(ask.get(server) || []), uuid]);
  }
  const batches = [...ask].flatMap(([server, uuids]) =>
    Array.from({ length: Math.ceil(uuids.length / NAME_BATCH) }, (_, i) =>
      [server, uuids.slice(i * NAME_BATCH, (i + 1) * NAME_BATCH)]));
  await Promise.all(batches.map(async ([server, uuids]) => {
    const q = new URLSearchParams(uuids.map((u) => ["uuid", u]));
    try {
      Object.assign(vmNames, (await apiOn(server, `/vms/names?${q}`)).names);
    } catch { /* keep the last-known names */ }
  }));
}

/* The VM identity cell used in every table: name over uuid, or just the uuid
 * when the name isn't known (e.g. an orphan). */
export function vmCell(name, uuid) {
  const u = `<span class="mono small muted">${esc(uuid || "")}</span>`;
  return name ? `${esc(name)}<br>${u}` : `<span class="mono small">${esc(uuid || "—")}</span>`;
}

/* Who acted, as a table shows it: the name, without the subject id and the
 * gateway it came through (the full value stays in the entry's detail). */
export function actorName(actor) {
  return (actor || "").replace(/ \((sub|via) [^)]*\)/g, "") || "—";
}

/* Compact VM label for chart legends/tooltips: the known name, else a short uuid. */
export function vmShort(uuid) {
  return vmNames[uuid] || (uuid || "").slice(0, 8);
}

export async function callerPerms() {
  const key = currentServer || "";
  if (!CALLER_PERMS[key]) {
    const st = await api("/status");
    const caller = st.caller || {};
    const permissions = caller.permissions || [];
    CALLER_PERMS[key] = {
      permissions,
      role: caller.role || null,
      user: caller.user || null,
      // Config-form gating keys on config.admin (the only config-write grant).
      admin: permissions.includes("config.admin"),
    };
  }
  return CALLER_PERMS[key];
}

/* Whether the current server's caller holds a permission (UX gating only — the
 * backend is the real enforcer and 403s a request the caller may not make). */
export async function hasPerm(perm) {
  const perms = await callerPerms();
  return perms.permissions.includes(perm);
}

/* Show permission-gated nav items only when the caller holds the permission
 * (UX only — the endpoints 403 without it). Hidden when /status is unreachable:
 * Audit needs audit.read, Fleet config needs config.admin. */
export async function updateAuditNav() {
  const gates = [["audit", "audit.read"], ["fleetconfig", "config.admin"]];
  for (const [view, perm] of gates) {
    const item = $(`#nav [data-view="${view}"]`);
    if (!item) continue;
    let visible = false;
    try { visible = await hasPerm(perm); } catch { /* keep hidden */ }
    item.style.display = visible ? "" : "none";
  }
}

/* Remove any `[data-perm]` control the caller lacks the permission for. UX
 * only; the backend still enforces every action. */
export async function gatePerms(root = main) {
  const perms = await callerPerms();
  root.querySelectorAll("[data-perm]").forEach((el) => {
    if (!perms.permissions.includes(el.dataset.perm)) el.remove();
  });
}
