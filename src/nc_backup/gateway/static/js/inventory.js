/* ---------------- servers ---------------- */

import {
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
  currentServerInfo,
  esc,
  fanoutCtxHtml,
  fleet,
  focusServer,
  gatePerms,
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
import { renderConfig } from "./config.js";
import { apiServer, populateServerPicker, route } from "./main.js";

export async function renderServers() {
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
  const vmRows = (c.vms || []).map((vm) => `<tr class="clickable" onclick="openVm('${esc(server || "")}','${esc(vm.uuid)}')">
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
      apiServer(g.server || currentServer, "/hostkeys/pending")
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
          const d = await apiServer(g.server || currentServer, `/clusters/${encodeURIComponent(c.name)}/status`);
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
