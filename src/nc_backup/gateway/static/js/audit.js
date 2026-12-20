/* ---------------- audit log ---------------- */

import { authRole, vmNames } from "./state.js";
import {
  $,
  actorName,
  api,
  debounce,
  esc,
  fleet,
  fmtTime,
  hasPerm,
  isAllScope,
  main,
  nameVms,
  scopeContextHtml,
  srvChip,
  vmCell,
} from "./core.js";
import { openModal } from "./components.js";
import { openFleetStream } from "./live.js";
import { onCleanup } from "./main.js";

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

/* The VM an entry is about: its target is a VM's id, or `cluster/id`. */
const vmOf = (r) => (r.target || "").split("/").pop();

/* The target as a table shows it: a VM by name over the stored target. */
function targetCell(r) {
  if (vmNames[vmOf(r)]) return vmCell(vmNames[vmOf(r)], r.target);
  return `<span class="mono small">${esc(r.target || "—")}</span>`;
}

/* One audit row, full and untruncated, in a modal (click any table row). */
function auditDetailModal(r) {
  openModal("Audit entry", `<dl class="kv">
    <dt>Time</dt><dd>${fmtTime(r.ts)}<br><span class="mono small muted">${esc(r.ts)}</span></dd>
    <dt>Actor</dt><dd>${esc(r.actor)}</dd>
    <dt>Mechanism</dt><dd>${esc(r.mechanism)}</dd>
    <dt>Action</dt><dd class="mono">${esc(r.action)}</dd>
    <dt>Target</dt><dd>${targetCell(r)}</dd>
    <dt>Detail</dt><dd style="white-space:pre-wrap; overflow-wrap:anywhere">${esc(r.detail || "—")}</dd>
  </dl>`);
}

export async function renderAudit() {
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
              <td title="${esc(r.actor || "")}">${esc(actorName(r.actor))}</td>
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
              <td title="${esc(r.actor)}">${esc(actorName(r.actor))}</td>
              <td class="muted small">${esc(r.mechanism)}</td>
              <td class="mono small">${esc(r.action)}</td>
              <td>${targetCell(r)}</td>
              <td class="small">${esc(r.detail || "")}</td>
            </tr>`).join("")}</tbody></table>`
      : `<div class="empty">no audit entries</div>`;
    panel.querySelectorAll("tr.clickable").forEach((tr) => {
      tr.onclick = () => auditDetailModal(rows[Number(tr.dataset.idx)]);
    });
  }

  // Show the rows, then again once the names of their VMs are known.
  async function showRows(showServer) {
    renderRows(auditRows, showServer);
    await nameVms(auditRows.map((r) => ({ uuid: vmOf(r), server_id: r.server_id })));
    if (category !== "signin") renderRows(auditRows, showServer);
  }

  // The filters are applied server-side in BOTH scopes (the fleet cache takes
  // the same actor/category/since/limit as a backend's own /audit), so one
  // query builder and one fetch serve them; only the action key differs — the
  // fleet endpoint takes a comma-separated `actions` set.
  let auditRows = [];
  let auditAsOf = null;

  function auditParams() {
    const params = new URLSearchParams({ limit: $("#f-limit").value });
    if (category) params.set("category", category);
    const actor = $("#f-actor").value.trim();
    const action = $("#f-action").value.trim();
    const since = $("#f-since").value;
    if (actor) params.set("actor", actor);
    if (action) params.set(isAllScope() ? "actions" : "action", action);
    if (since) params.set("since", new Date(since).toISOString());
    return params;
  }

  async function refreshAudit() {
    const params = auditParams();
    let data;
    try {
      data = isAllScope() ? await fleet(`/audit?${params}`) : await api(`/audit?${params}`);
    } catch (err) {
      const panel = $("#audit-panel");
      if (panel) panel.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
      return;
    }
    auditRows = data.audit || [];
    auditAsOf = data.as_of || null;
    $("#audit-ctx").innerHTML = scopeContextHtml(auditAsOf);
    await showRows(isAllScope());
  }

  // One live audit row (all-scope SSE): keep it only if it passes the same
  // filters the query applied, dedupe on (server, id), newest-first, trim.
  const renderSoon = debounce(() => showRows(true), 300);
  function applyAuditEvent(ev) {
    const row = ev.row;
    if (!row || row.id == null) return;
    const action = $("#f-action").value.trim();
    const actor = $("#f-actor").value.trim().toLowerCase();
    const since = $("#f-since").value;
    if (action && row.action !== action) return;
    if (category && !(row.action || "").startsWith(category + ".")) return;
    if (actor && !(row.actor || "").toLowerCase().includes(actor)) return;
    if (since && (row.ts || "") < new Date(since).toISOString()) return;
    if (auditRows.some((r) => r.server_id === ev.server_id && r.id === row.id)) return;
    auditRows.unshift({ server_id: ev.server_id, ...row });
    auditRows.sort((a, b) => (b.ts || "").localeCompare(a.ts || ""));
    const limit = Number($("#f-limit").value) || 100;
    if (auditRows.length > limit) auditRows.length = limit;
    renderSoon();
  }

  function refresh() {
    if (category === "signin") {
      $("#audit-ctx").innerHTML = "";  // gateway-global; not server-scoped
      return refreshSignin();
    }
    return refreshAudit();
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
