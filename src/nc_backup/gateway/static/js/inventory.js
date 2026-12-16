/* ---------------- servers ---------------- */

import {
  authRole,
  availableServers,
  clusterView,
  currentServer,
  scope,
  setClusterView,
  setScopeState,
} from "./state.js";
import {
  $,
  api,
  apiOn,
  currentServerInfo,
  esc,
  escJs,
  fanoutCtxHtml,
  fleet,
  focusServer,
  gatePerms,
  gateway,
  hvCells,
  hvStatusPill,
  isAllScope,
  main,
  serverCtxHtml,
  serverLabel,
  srvChip,
  toast,
  vmCell,
} from "./core.js";
import {
  NEW_HYPERVISOR,
  clusterAddDialog,
  clusterRemoveDialog,
  hypervisorEditDialog,
  hypervisorRemoveDialog,
  vmActionsCell,
  vmAddDialog,
  wireBackupButtons,
  wireVmEditButtons,
  wireVmRemoveButtons,
} from "./vms.js";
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

/* Collect a cluster's hypervisor host keys for review (trusts nothing); new
 * ones then show in the banner above to confirm. */
async function scanHostkeys(server, cluster) {
  try {
    const r = await apiOn(server || currentServer, "/hostkeys/scan", { method: "POST", body: { cluster } });
    // A local hypervisor has no ssh host (and no error worth showing).
    const failed = (r.results || []).filter((x) => x.error && x.host);
    if (failed.length) toast(failed.map((x) => `${x.hypervisor}: ${x.error}`).join("; "), "error");
    if (r.changed_total) toast(`${r.changed_total} host key(s) CHANGED — check before confirming`, "error");
    else if (r.pending_total) toast(`${r.pending_total} host key(s) to confirm`, "info");
    else if (!failed.length) toast("no new host keys", "success");
    route();
  } catch (err) {
    toast(err.message, "error");
  }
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
/* Simple/Advanced segmented toggle: markup + wiring (Clusters + VMs pages).
 * `apply` receives the new mode after it's persisted to `storageKey`. */
export function segmentedHtml(id, simple) {
  return `<div class="segmented" id="${id}">
    <button class="${simple ? "active" : ""}" data-view-mode="simple">Simple</button>
    <button class="${simple ? "" : "active"}" data-view-mode="advanced">Advanced</button>
  </div>`;
}
export function wireViewToggle(sel, current, storageKey, apply) {
  main.querySelectorAll(`${sel} [data-view-mode]`).forEach((btn) => {
    btn.addEventListener("click", () => {
      if (btn.dataset.viewMode === current) return;
      localStorage.setItem(storageKey, btn.dataset.viewMode);
      apply(btn.dataset.viewMode);
    });
  });
}

/* One cluster fold, used by both scopes. `server` is null per-server; when set
 * it adds the server chip and tags every action button, so the handlers focus
 * the owning backend and then reuse the same dialogs. */
function clusterFold(server, c, simple, open) {
  const tag = server ? ` data-server="${esc(server)}"` : "";
  const hvRows = (c.hypervisors || []).map((hv) => `<tr>
    <td>${esc(hv.name)} <span class="hv-status" data-hv-server="${esc(server || "")}" data-hv-cluster="${esc(c.name)}" data-hv-name="${esc(hv.name)}">${hvStatusPill("checking")}</span></td>
    ${simple ? "" : hvCells(hv)}
    <td class="row-actions"><div class="actions">
      <button class="slim" data-perm="inventory.write"${tag} data-edit-hv="${esc(c.name)}|${esc(hv.name)}">Edit</button>
      <button class="slim danger" data-perm="inventory.write"${tag} data-rm-hv="${esc(c.name)}|${esc(hv.name)}">Remove</button>
    </div></td>
  </tr>`).join("");
  const vmRows = (c.vms || []).map((vm) => `<tr class="clickable" onclick="openVm('${escJs(server || "")}','${escJs(vm.uuid)}')">
    <td>${vmCell(vm.name, vm.uuid)}</td>
    <td>${esc(vm.type || "auto")}</td>
    <td class="mono small">${esc(vm.schedule || "manual")}</td>
    ${simple ? "" : `<td class="mono small">${esc(vm.rotation || "—")}</td>`}
    ${vmActionsCell(vm, server)}
  </tr>`).join("");
  return `<details class="cluster panel"${open ? " open" : ""}>
    <summary>
      <span class="fold-caret">▸</span>
      <h2>⬡ ${esc(c.name)}</h2>
      ${server ? srvChip(server) : ""}
      <span class="muted small">· ${(c.hypervisors || []).length} hypervisor${(c.hypervisors || []).length === 1 ? "" : "s"} · ${(c.vms || []).length} VM${(c.vms || []).length === 1 ? "" : "s"}</span>
      <span class="spacer"></span>
      <button class="slim" data-perm="hostkey.scan"${tag} data-scan-keys="${esc(c.name)}">Scan host keys</button>
      <button class="slim" data-perm="inventory.write"${tag} data-add-hv="${esc(c.name)}">Add hypervisor…</button>
      <button class="slim" data-perm="inventory.write"${tag} data-add-vm="${esc(c.name)}">Add VM…</button>
      <button class="slim danger" data-perm="inventory.write"${tag} data-rm-cluster="${esc(c.name)}">Delete cluster…</button>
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

/* Clusters for the current scope as `[{server, clusters, error}]` — per-server
 * yields a single group with `server: null`, so both scopes render and wire
 * through exactly the same code below. */
async function loadClusters() {
  if (!isAllScope()) {
    return [{ server: null, clusters: (await api("/clusters")).clusters || [] }];
  }
  return (await fleet("/clusters").then((d) => d.servers || [])).map((r) => ({
    server: r.server_id,
    clusters: r.clusters || [],
    error: r.error,
  }));
}

/* Pending host keys across the scope's servers, tagged with their server. */
async function loadPendingKeys(groups) {
  const lists = await Promise.all(
    groups.map((g) =>
      apiOn(g.server || currentServer, "/hostkeys/pending")
        .then((d) => (d.pending || []).map((k) => ({ server: g.server, ...k })))
        .catch(() => [])
    )
  );
  return lists.flat();
}

/* Fill hypervisor reachability badges after the page paints. Probing is
   solicited (this view) and TTL-cached server-side, so repeat views are free. */
async function loadHvStatus(groups) {
  const byKey = {};
  await Promise.all(
    groups.flatMap((g) =>
      g.clusters.filter((c) => c.hypervisors?.length).map(async (c) => {
        const key = `${g.server || ""}|${c.name}`;
        try {
          const d = await apiOn(g.server || currentServer, `/clusters/${encodeURIComponent(c.name)}/status`);
          byKey[key] = d.hypervisors || {};
        } catch {
          byKey[key] = {};
        }
      })
    )
  );
  main.querySelectorAll(".hv-status").forEach((el) => {
    const st = byKey[`${el.dataset.hvServer}|${el.dataset.hvCluster}`]?.[el.dataset.hvName];
    el.innerHTML = hvStatusPill(st ? st.status : "unknown");
    if (st?.error) el.title = st.error;
  });
}

export async function renderClusters() {
  const allScope = isAllScope();
  const groups = await loadClusters();
  const pendingKeys = await loadPendingKeys(groups);
  const simple = clusterView === "simple";
  const total = groups.reduce((n, g) => n + g.clusters.length, 0);
  // Expanded while the page stays readable; collapsed once it would be a wall.
  const open = total <= 4;
  const blocks = groups.flatMap((g) => g.error
    ? [`<div class="panel status-err small">${srvChip(g.server)} — ${esc(g.error)}</div>`]
    : g.clusters.map((c) => clusterFold(g.server, c, simple, open)));

  main.innerHTML = `
    <div class="toolbar"><h1>Clusters</h1><span class="spacer"></span>
      ${segmentedHtml("cluster-view", simple)}
      ${total ? `<button class="slim" id="expand-all">Expand all</button>
      <button class="slim" id="collapse-all">Collapse all</button>` : ""}
      <button class="primary" data-perm="inventory.write" id="add-cluster">Add cluster…</button></div>
    ${allScope ? fanoutCtxHtml() : serverCtxHtml()}
    ${pendingKeysBanner(pendingKeys)}
    ${total ? `<div class="note-line" style="margin-bottom:14px">VM lists are collapsed by default — expand a cluster's <b>VMs</b> section to work with its virtual machines.</div>` : ""}
    ${blocks.length ? blocks.join("") : `<div class="panel empty">no clusters configured</div>`}`;

  const clustersOf = (server) =>
    groups.find((g) => (g.server || null) === (server || null))?.clusters || [];
  wireHostkeyButtons();
  wireBackupButtons();
  loadHvStatus(groups);  // async: fill reachability badges after first paint
  const allVms = groups.flatMap((g) => g.clusters.flatMap((c) =>
    (c.vms || []).map((vm) => ({ cluster: c.name, server: g.server, ...vm }))));
  wireVmEditButtons(allVms);
  wireVmRemoveButtons(allVms);
  $("#add-cluster")?.addEventListener("click", () => clusterAddDialog({ pickServer: allScope }));
  wireViewToggle("#cluster-view", clusterView, "nc-cluster-view", (v) => { setClusterView(v); renderClusters(); });
  const setAllFolds = (o) =>
    main.querySelectorAll("details.cluster").forEach((d) => { d.open = o; });
  $("#expand-all")?.addEventListener("click", () => setAllFolds(true));
  $("#collapse-all")?.addEventListener("click", () => setAllFolds(false));
  // Buttons inside a fold <summary>: focus the owning server (no-op per-server)
  // and don't let the click toggle the fold.
  const noFold = (btn, fn) => btn.addEventListener("click", (e) => {
    e.preventDefault(); e.stopPropagation(); focusServer(btn.dataset.server); fn(btn);
  });
  main.querySelectorAll("[data-scan-keys]").forEach((btn) =>
    noFold(btn, () => scanHostkeys(btn.dataset.server, btn.dataset.scanKeys)));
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
  gatePerms();
}
