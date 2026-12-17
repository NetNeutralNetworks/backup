/* nc-backup web UI — vanilla JS SPA, hash-routed.
 * Talks to the backup API through the gateway, which holds the mTLS client
 * certificates and the auth session. The gateway fronts several backup
 * servers; the SPA carries the selected server id and routes every data call
 * through `/s/{server}/...`. */

import {
  ALL,
  authMode,
  availableServers,
  currentServer,
  gatewayVersion,
  liveCharts,
  scope,
  setAuthMode,
  setAuthRole,
  setAvailableServers,
  setCallerPerms,
  setCurrentServer,
  setGatewayVersion,
  setScopeState,
  viewCleanups,
} from "./state.js";
import {
  $,
  esc,
  focusServer,
  isAllScope,
  main,
  refreshServerBindings,
  updateAuditNav,
} from "./core.js";
import { disposeCharts, registerEchartsThemes, rethemeCharts } from "./charts.js";
import {
  connectEvents,
  disconnectEvents,
  disconnectMetricsStream,
} from "./live.js";
import { renderDashboard } from "./dashboard.js";
import { renderMetrics } from "./metrics.js";
import { renderServerDetail, renderServers } from "./inventory.js";
import { renderVirtualInfrastructure } from "./virtual-infrastructure.js";
import { renderVmDetail, renderVms } from "./vms.js";
import { renderRepositories, renderRepositoryDetail } from "./repositories.js";
import { renderJobDetail, renderJobs, renderSchedules } from "./jobs.js";
import { renderAudit } from "./audit.js";
import { renderConfig } from "./config.js";
import { renderFleetConfig } from "./fleetconfig.js";

/* ---------------- routing ---------------- */

export function onCleanup(fn) { viewCleanups.push(fn); }

const routes = {
  dashboard: renderDashboard,
  servers: renderServers,
  "virtual-infrastructure": renderVirtualInfrastructure,
  clusters: renderVirtualInfrastructure,  // its former address
  vms: renderVms,
  repositories: renderRepositories,
  jobs: renderJobs,
  schedules: renderSchedules,
  metrics: renderMetrics,
  config: renderConfig,
  fleetconfig: renderFleetConfig,
  audit: renderAudit,
};

/* Sidebar nav, grouped. Each item maps to a route above; `route()` toggles the
 * active state by `data-view`. Permission-gated items (Audit: audit.read,
 * Fleet settings: config.admin) are hidden per-server by updateAuditNav. */
const NAV = [
  { group: "Home", items: [{ id: "dashboard", icon: "◧", label: "Dashboard" }] },
  { group: "Infrastructure", items: [
    { id: "fleetconfig", icon: "◈", label: "Fleet settings" },
    { id: "servers", icon: "▤", label: "Backup servers" },
    { id: "repositories", icon: "◔", label: "Repositories" },
    { id: "metrics", icon: "◠", label: "Metrics" },
  ] },
  { group: "Inventory", items: [
    { id: "virtual-infrastructure", icon: "☁", label: "Virtual infrastructure" },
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

export async function route() {
  for (const fn of viewCleanups.splice(0)) { try { fn(); } catch { /* ignore */ } }
  liveCharts.length = 0;  // drop the previous page's chart handles
  disconnectMetricsStream();  // a page with a live chart opens it again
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
    else await (routes[view] || renderDashboard)();
  } catch (err) {
    main.innerHTML = `<h1>Error</h1><div class="panel">${esc(err.message)}</div>`;
  }
}

window.addEventListener("hashchange", route);

/* Go to `hash`, rendering again when it is already the address. */
export function navigate(hash) {
  if (location.hash === hash) route(); else location.hash = hash;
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
  const docsLink = currentServer
    ? `<a class="menu-item" id="menu-api-docs" href="/s/${encodeURIComponent(currentServer)}/docs" target="_blank" rel="noopener"><span class="nav-icon">🕮</span> API docs</a>`
    : "";
  menu.innerHTML = `
    <div class="menu-section-label">Theme</div>
    <div class="theme-seg">${seg("light", "☀", "Light")}${seg("dark", "☾", "Dark")}${seg("system", "🖳", "System")}</div>
    ${docsLink}
    <button type="button" class="menu-item danger" id="menu-signout"><span class="nav-icon">⏻</span> Sign out</button>`;
  menu.querySelectorAll("[data-theme-set]").forEach((b) =>
    b.addEventListener("click", (e) => { e.stopPropagation(); applyTheme(b.dataset.themeSet); }));
  const docs = $("#menu-api-docs");
  if (docs) docs.addEventListener("click", () => closeUserMenu());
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
  const banner = $("#global-banner");
  if (banner && !show) banner.hidden = true;  // never over the login screen
}

/* Show/hide the pending-restart banner. The flag is the gateway's own answer to
 * "does my config file still match what I loaded?", so it survives a page reload
 * and clears itself once serve-gateway restarts. */
export function setRestartPending(pending) {
  const banner = $("#global-banner");
  if (!banner) return;
  banner.hidden = !pending;
  if (!pending) { banner.innerHTML = ""; return; }
  banner.innerHTML = `<span class="banner-text">
      <span class="banner-title">Restart required.</span>
      The backup server configuration has changed on disk. This gateway builds each
      server's connection at startup, so restart <span class="mono">serve-gateway</span>
      before the changes take effect.
    </span>`;
}

export function populateServerPicker() {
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
  setScopeState(value);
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
    main.innerHTML = `<div class="panel">Cannot reach the gateway.</div>`;
    return;
  }
  setAuthMode(me.mode);
  setAuthRole(me.role || null);
  setGatewayVersion(me.version || null);
  if (authMode !== "none" && me.user) renderUserChip(me.user, me.role);
  setAvailableServers(me.servers || []);
  setRestartPending(!!me.restart_required);
  if (!availableServers.some((s) => s.id === currentServer)) {
    setCurrentServer(availableServers[0]?.id || null);
    if (currentServer) localStorage.setItem("nc-server", currentServer);
  }
  if (!currentServer) {
    // Nothing enrolled yet. Still render the shell and land on Servers, which is
    // where an admin adds the first one — every other view needs a backend, and
    // the live streams have nothing to connect to.
    showAppChrome(true);
    renderNav();
    location.hash = "#/servers";
    await renderServers();
    return;
  }
  // Resolve the view scope: a first visit opens on all servers when several
  // are enrolled, else on the only one. A persisted choice is kept — "__all__"
  // only with >1 server, a server id only while it still exists.
  if (!scope) setScopeState(availableServers.length > 1 ? ALL : currentServer);
  if (scope === ALL && availableServers.length < 2) setScopeState(currentServer);
  if (scope !== ALL && !availableServers.some((s) => s.id === scope)) {
    setScopeState(currentServer);
  }
  showAppChrome(true);
  populateServerPicker();
  renderNav();  // also runs updateAuditNav
  renderFooterVersion();
  installActivityKeepalive();
  connectEvents();
  route();
}

/* Footer build tag: this gateway's own version, from the /auth/me boot payload.
 * Each backup server's version is its own — see the Backup servers page. */
export function renderFooterVersion() {
  const el = $("#footer-version");
  if (!el) return;
  el.textContent = gatewayVersion || "";
  el.title = gatewayVersion ? `web UI served by nc-backup gateway v${gatewayVersion}` : "";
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

export function renderLogin() {
  disconnectEvents();
  disconnectMetricsStream();
  disposeCharts(true);
  showAppChrome(false);
  fetch("/auth/me")
    .then((r) => r.status === 401 ? r.json() : {})
    .catch(() => ({}))
    .then((d) => {
      const mode = d.mode || "local";
      setAuthMode(mode);
      const form = `<label class="field"><span>Username</span><input type="text" id="login-user" autocomplete="username"></label>
           <label class="field"><span>Password</span><input type="password" id="login-pass" autocomplete="current-password"></label>
           <div class="form-error" id="login-error"></div>
           <button class="primary" id="login-btn" style="width:100%">Sign in</button>`;
      const body = mode === "oauth"
        ? `<p class="muted">Sign in to continue.</p>
           <button class="primary" id="sso-btn" style="width:100%">Sign in with SSO</button>
           ${d.breakglass ? `<details style="margin-top:1rem"><summary class="muted">Break-glass login</summary>${form}</details>` : ""}`
        : form;
      main.innerHTML = `<div class="login-wrap"><div class="panel login-card">
        <div class="brand" style="justify-content:center; padding-top:0">
          <span class="brand-mark">nc</span><span class="brand-name">backup</span>
        </div>${body}</div></div>`;
      if (mode === "oauth") $("#sso-btn").onclick = () => { location.href = "/auth/login"; };
      if (!$("#login-btn")) return;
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
            const e = await resp.json().catch(() => ({}));
            $("#login-error").textContent = e.detail || "sign-in failed";
            return;
          }
          boot();
        } catch {
          $("#login-error").textContent = "cannot reach the server";
        }
      };
      $("#login-btn").onclick = submit;
      $("#login-pass").onkeydown = (e) => { if (e.key === "Enter") submit(); };
      if (mode !== "oauth") $("#login-user").focus();
    });
}

async function logout() {
  await fetch("/auth/logout", { method: "POST" }).catch(() => { });
  setAuthMode("none");
  setCallerPerms({});  // drop cached per-server permissions
  renderLogin();
}

/* ---------------- boot ---------------- */

registerEchartsThemes();
initTheme();
boot();
