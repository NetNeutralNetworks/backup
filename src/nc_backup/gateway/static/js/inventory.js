/* ---------------- servers ---------------- */

import { authRole, availableServers, currentServer, scope, setScopeState } from "./state.js";
import { $, api, apiOn, currentServerInfo, esc, focusServer, gateway, main, serverLabel, toast } from "./core.js";
import { openModal, wireForm, wireTypedConfirm } from "./components.js";
import { renderConfig } from "./config.js";
import { populateServerPicker, route, setRestartPending } from "./main.js";

export async function renderServers() {
  const admin = authRole === "admin";
  main.innerHTML = `<div class="pagehead"><h1>Backup servers</h1>
    <div class="sub">The backends this web UI manages. Open a server for its status and to edit its configuration.</div></div>
    ${admin ? `<div class="toolbar"><span class="spacer"></span>
      <button class="primary" id="srv-add">Add backup server…</button></div>` : ""}
    <div class="panel table-wrap"><table id="servers-table">
      <thead><tr><th>Server</th><th>Connection</th><th>Version</th><th>Scheduler</th><th>Status</th><th></th></tr></thead>
      <tbody><tr><td colspan="6" class="muted">Loading…</td></tr></tbody></table></div>`;

  // The gateway's own view of its config: entries it has not yet built a client
  // for (`live: false`) are enrolled but waiting on a restart. Admin-only, so
  // everyone else falls back to the picker list.
  let configured = null;
  if (admin) configured = await gateway("/servers").catch(() => null);
  const rows = configured?.servers || availableServers;
  const liveOf = (id) => (configured ? configured.servers.find((s) => s.id === id)?.live : true);

  const statuses = await Promise.all(
    rows.map((s) => (liveOf(s.id)
      ? apiOn(s.id, "/status").catch((err) => ({ _error: err.message }))
      : Promise.resolve({ _pending: true })))
  );

  if (!rows.length) {
    $("#servers-table tbody").innerHTML = `<tr><td colspan="6" class="empty">
      No backup servers yet.${admin
        ? ` Run <span class="mono">nbctl pki export-gateway</span> on a backup server, then add its enrollment string above.`
        : ""}</td></tr>`;
  } else {
    $("#servers-table tbody").innerHTML = rows.map((s, i) => {
      const st = statuses[i];
      const pending = st?._pending;
      const reachable = st && !st._error && !pending;
      const nextRuns = reachable ? Object.keys(st.scheduler?.next_runs || {}).length : 0;
      const statusPill = pending
        ? `<span class="pill pill-pending">restart required</span>`
        : s.id === currentServer
          ? `<span class="pill pill-running">active</span>`
          : `<span class="pill ${reachable ? "pill-succeeded" : "pill-failed"}">${reachable ? "reachable" : "unreachable"}</span>`;
      return `<tr class="clickable" data-open="${esc(s.id)}">
        <td><b>${esc(s.label)}</b></td>
        <td class="mono small muted">${esc(s.url)}</td>
        <td class="small">${reachable ? `v${esc(st.version)}` : "—"}</td>
        <td class="small">${pending
          ? `<span class="muted">not connected until restart</span>`
          : reachable ? (st.scheduler?.running ? `running · ${nextRuns} VM${nextRuns === 1 ? "" : "s"}` : "stopped")
          : `<span style="color:var(--err)">${esc(st?._error || "unreachable")}</span>`}</td>
        <td>${statusPill}</td>
        <td class="row-actions"><div class="actions">
          ${admin ? `<button class="slim" data-edit-srv="${esc(s.id)}">Edit</button>
            <button class="slim danger" data-rm-srv="${esc(s.id)}">Remove</button>` : ""}
          ${liveOf(s.id) ? `<button class="slim" data-open="${esc(s.id)}">Open ›</button>` : ""}
        </div></td>
      </tr>`;
    }).join("");
  }

  main.querySelectorAll("#servers-table [data-open]").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      location.hash = `#/servers/${encodeURIComponent(el.dataset.open)}`;
    });
  });
  if (!admin) return;
  $("#srv-add").onclick = () => serverAddDialog();
  // These sit inside a [data-open] row, so they must not bubble into it.
  main.querySelectorAll("[data-edit-srv]").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      serverEditDialog(rows.find((s) => s.id === el.dataset.editSrv));
    });
  });
  main.querySelectorAll("[data-rm-srv]").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      serverRemoveDialog(rows.find((s) => s.id === el.dataset.rmSrv));
    });
  });
}

/* Enroll a backup server from the string `nbctl pki export-gateway` prints on
 * that server. It carries the URL, the CA and a client bundle — a credential, so
 * it goes straight to the gateway and is never echoed back. */
function serverAddDialog() {
  const backdrop = openModal("Add backup server", `
    <p class="muted small">Run <span class="mono">nbctl pki export-gateway</span> on the backup
      server and paste the enrollment string it writes. It contains a private key.</p>
    <label class="field"><span>Enrollment string</span>
      <textarea class="json-edit" style="min-height:120px" id="s-token"
        placeholder="ncbhost1.…" autocomplete="off" spellcheck="false"></textarea></label>
    <label class="field"><span>Name in this UI <span class="muted">(optional)</span></span>
      <input type="text" id="s-label" placeholder="taken from the enrollment string"></label>
    <div class="form-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Add server</button>
    </div>`);
  wireForm(backdrop, async () => {
    const token = $("#s-token", backdrop).value.trim();
    if (!token) throw new Error("an enrollment string is required");
    const body = { token };
    const label = $("#s-label", backdrop).value.trim();
    if (label) body.label = label;
    const res = await gateway("/servers", { method: "POST", body });
    backdrop.remove();
    toast(`added ${res.server.label}`, "success");
    setRestartPending(true);
    route();
  });
}

/* Edit a configured server. Credentials are replaced only by pasting a fresh
 * enrollment string; the certificate paths are never editable from here. */
function serverEditDialog(server) {
  if (!server) return;
  const backdrop = openModal(`Edit ${server.label}`, `
    <label class="field"><span>Id (fixed)</span><span class="mono">${esc(server.id)}</span></label>
    <label class="field"><span>Name in this UI</span>
      <input type="text" id="e-label" value="${esc(server.label)}"></label>
    <label class="field"><span>URL</span>
      <input type="text" id="e-url" class="mono" value="${esc(server.url)}"></label>
    <div class="form-warning">The host must be one the backup server's own certificate
      names, or every request is rejected. Changing it here is not checked against that
      certificate — re-enroll instead if the server was renamed.</div>
    <label class="field"><span>Replace credentials <span class="muted">(optional)</span></span>
      <textarea class="json-edit" style="min-height:90px" id="e-token"
        placeholder="paste a new enrollment string to rotate the certificate"
        autocomplete="off" spellcheck="false"></textarea></label>
    <div class="form-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Save</button>
    </div>`);
  wireForm(backdrop, async () => {
    const body = {
      label: $("#e-label", backdrop).value.trim(),
      url: $("#e-url", backdrop).value.trim(),
    };
    if (!body.label) throw new Error("name is required");
    if (!body.url) throw new Error("url is required");
    const token = $("#e-token", backdrop).value.trim();
    if (token) body.token = token;
    await gateway(`/servers/${encodeURIComponent(server.id)}`, { method: "PATCH", body });
    backdrop.remove();
    toast(`saved ${body.label}`, "success");
    setRestartPending(true);
    route();
  });
}

function serverRemoveDialog(server) {
  if (!server) return;
  const backdrop = openModal(`Remove ${server.label}`, `
    <p>This drops <b>${esc(server.label)}</b> from the gateway and deletes its client
      certificate bundle. Backups on that server are untouched, and it can be added again
      with a new enrollment string.</p>
    <label class="field"><span>Type <span class="mono">${esc(server.id)}</span> to confirm</span>
      <input type="text" id="rm-confirm" class="mono" autocomplete="off"></label>
    <div class="form-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go disabled>Remove server</button>
    </div>`);
  wireTypedConfirm(backdrop, "#rm-confirm", server.id);
  wireForm(backdrop, async () => {
    await gateway(`/servers/${encodeURIComponent(server.id)}`, { method: "DELETE" });
    backdrop.remove();
    toast(`removed ${server.label}`, "success");
    setRestartPending(true);
    route();
  });
}

const COPY_ICON = `<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor"
  stroke-width="1.5" aria-hidden="true" style="display:block"><rect x="5.5" y="5.5" width="8" height="8" rx="1.5"/>
  <path d="M10.5 3.5v-.5a1.5 1.5 0 0 0-1.5-1.5H4A1.5 1.5 0 0 0 2.5 3v5A1.5 1.5 0 0 0 4 9.5h.5"/></svg>`;

/* The key the server logs in to hypervisors with: {public_key} or {error}. */
function sshKeyHtml(key) {
  if (key.error) return `<span class="status-err small">${esc(key.error)}</span>`;
  if (!key.public_key) {
    return `<span class="muted small">none: restart the container, or run
      <span class="mono">nbctl ssh-key init</span> on the server</span>`;
  }
  return `<div style="display:flex;align-items:center;gap:6px">
      <span class="mono small" style="word-break:break-all">${esc(key.public_key)}</span>
      <button class="icon" id="sd-key-copy" title="Copy" aria-label="Copy public key">${COPY_ICON}</button></div>
    <div class="muted small">Add to <span class="mono">/root/.ssh/authorized_keys</span>
      on every hypervisor this server reaches over SSH</div>`;
}

/* Per-server detail: Overview (from /status) + a Configuration tab that embeds
 * the schema-driven config editor, scoped to this server. Opening a server
 * makes it the active server (per-server data/permissions target it). */
export async function renderServerDetail(id) {
  if (!availableServers.some((s) => s.id === id)) return renderServers();
  // Focus this server: it becomes the active server AND the view scope, so the
  // sidebar selector reflects it. Done without setScope() to avoid re-routing.
  if (currentServer !== id || scope !== id) {
    setScopeState(id);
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
    let st, key;
    try {
      [st, key] = await Promise.all([
        api("/status"), api("/ssh-key").catch((err) => ({ error: err.message }))]);
    } catch (err) { body.innerHTML = `<div class="panel empty">${esc(err.message)}</div>`; return; }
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
      <dt>SSH key</dt><dd>${sshKeyHtml(key)}</dd>
    </dl></div>`;
    $("#sd-key-copy", body)?.addEventListener("click", () => navigator.clipboard.writeText(key.public_key)
      .then(() => toast("public key copied", "success"), (err) => toast(err.message, "error")));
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
