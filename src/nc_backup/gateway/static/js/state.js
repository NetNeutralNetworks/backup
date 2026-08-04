/* ---------------- shared mutable state ---------------- */
/* Imported bindings are read-only in ESM, so every cross-module reassignment of
 * the `export let` vars below goes through its one-line setter. */

/* `currentServer` is threaded into every per-server data URL. `scope` is the view
 * scope: "__all__" (cross-server, from the fleet cache) or a server id — in
 * all-scope `currentServer` still holds the active server for per-server views,
 * streams and permissions. */
export const ALL = "__all__";
export let currentServer = localStorage.getItem("nc-server") || null;
export let scope = localStorage.getItem("nc-scope") || null;
export let clusterView = localStorage.getItem("nc-cluster-view") || "simple";  // simple | advanced
export let vmView = localStorage.getItem("nc-vm-view") || "simple";  // simple | advanced
export let availableServers = [];
export let authMode = "none";
export let authRole = null;  // the gateway session's role (gates the Sign-in audit tab and the Servers admin UI)
export let gatewayVersion = null;  // this gateway's build, from /auth/me (footer)

export function setCurrentServer(v) { currentServer = v; }
export function setScopeState(v) { scope = v; }
export function setClusterView(v) { clusterView = v; }
export function setVmView(v) { vmView = v; }
export function setAvailableServers(v) { availableServers = v; }
export function setAuthMode(v) { authMode = v; }
export function setAuthRole(v) { authRole = v; }
export function setGatewayVersion(v) { gatewayVersion = v; }

/* Caller permissions from /status, cached per server: the cert identity and the
 * editable-path list are stable for a session, so fetch once rather than on every
 * config render. Populated by callerPerms(); cleared on logout. */
export let CALLER_PERMS = {};

export function setCallerPerms(v) { CALLER_PERMS = v; }

/* Shared containers — mutated in place, never reassigned. */

export const liveListeners = new Set(); // callbacks fed every /events message

// Charts mounted on the page, each {draw, live}. `live` ones also redraw on a
// short timer; all redraw on any live event. Reset on navigation by route().
export const liveCharts = [];

/* Per-view teardown callbacks, run by route() before rendering the next view. */
export const viewCleanups = [];

/* Best-effort uuid -> VM name for labelling jobs, which carry only the uuid.
 * A renamed VM's label lags until the next fetch — fine for a display hint. */
export const vmNames = {};
