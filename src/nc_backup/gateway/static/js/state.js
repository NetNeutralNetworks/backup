/* ---------------- shared mutable state ---------------- */
/* Imported bindings are read-only in ESM: every cross-module reassignment of
 * the `export let` vars below goes through its one-line setter. */

/* The backend the UI is currently pointed at, and the servers available to the
 * signed-in user. `currentServer` is threaded into every per-server data URL.
 * `scope` is the view scope: "__all__" (cross-server, served from the gateway
 * fleet cache) or a specific server id. In all-scope, `currentServer` still
 * holds the active real server for per-server views, streams and permissions. */
export const ALL = "__all__";
export let currentServer = localStorage.getItem("nc-server") || null;
export let scope = localStorage.getItem("nc-scope") || null;
export let clusterView = localStorage.getItem("nc-cluster-view") || "simple";  // simple | advanced
export let vmView = localStorage.getItem("nc-vm-view") || "simple";  // simple | advanced
export let availableServers = [];
export let authMode = "none";
export let authRole = null;  // the gateway session's role (gates the Sign-in audit tab)
/* The config file has servers this process didn't start with, so serve-gateway
 * must be restarted before they work. Server-side truth, from /auth/me. */
export let restartRequired = false;

export function setCurrentServer(v) { currentServer = v; }
export function setScopeState(v) { scope = v; }
export function setClusterView(v) { clusterView = v; }
export function setVmView(v) { vmView = v; }
export function setAvailableServers(v) { availableServers = v; }
export function setAuthMode(v) { authMode = v; }
export function setAuthRole(v) { authRole = v; }
export function setRestartRequired(v) { restartRequired = v; }

/* Caller permissions from /status, cached per server for the session (the
 * backend cert identity — hence admin-ness — and the editable-path whitelist
 * are stable for a session, so we fetch once, not on every config render).
 * Cleared on logout. Populated by callerPerms() in core.js. */
export let CALLER_PERMS = {};

export function setCallerPerms(v) { CALLER_PERMS = v; }

/* Shared containers — mutated in place, never reassigned. */

export const liveListeners = new Set(); // callbacks fed every /events message

// Charts currently mounted on the page, each {draw, live}. `live` charts redraw
// on a short timer (activity views); all charts redraw on any live event.
// Reset on navigation (see route()); charts register via ncChart().
export const liveCharts = [];

/* Per-view teardown callbacks, run by route() before rendering the next view. */
export const viewCleanups = [];

/* Best-effort uuid -> current VM name, for labelling the jobs list (jobs carry
 * only the uuid). Populated whenever VMs are fetched; a renamed/removed VM's
 * label lags until the next fetch, which is fine for a display hint. */
export const vmNames = {};
