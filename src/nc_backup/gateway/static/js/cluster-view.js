/* ---------------- one cluster: its VMs, protection and hosts ---------------- */

import { clusterView } from "./state.js";
import { $, api, esc, fmtTime, gatePerms, hvCells, hvStatusPill, hypervisorUriError, pill, toast, vmCell } from "./core.js";
import { cronShort, openModal, primeCron, wireForm, wireTypedConfirm } from "./components.js";
import { scanHostkeys } from "./hostkeys.js";
import { addToRuleDialog, editProtection, excludeDialog, protectionTab, ruleEditor } from "./protection-editor.js";
import { vmAddDialog, vmEditDialog, vmRemoveDialog, wireBackupButtons } from "./vms.js";
import { navigate, route } from "./main.js";

const enc = encodeURIComponent;
const TABS = { vms: "VMs", protection: "Protection", hosts: "Hosts" };
const plural = (n, word = "VM") => `${n} ${word}${n === 1 ? "" : "s"}`;

/* Renders cluster `name` into `root`, on the active backup server. `setTab`
 * is told the tab shown, to keep the address in step. */
export async function renderCluster(root, name, tab, { refresh, setTab }) {
  const base = `/clusters/${enc(name)}`;
  const [cluster, view] = await Promise.all([
    api(base),
    api(`${base}/inventory${refresh ? "?refresh=true" : ""}`)
      .catch((err) => ({ vms: [], hosts: [], as_of: null, errors: [err.message] })),
  ]);
  const p = cluster.protection;
  await primeCron([p?.settings, ...(p?.rules || []).map((r) => r.settings), ...view.vms.map((v) => v.settings)]
    .flatMap((s) => [{ expr: s?.schedule }, { expr: s?.rotation }]));
  const zone = cluster.cloudstack;
  const hosts = zone ? view.hosts.length : cluster.hypervisors.length;
  const counts = { vms: ` (${view.vms.length})`, hosts: ` (${hosts})` };
  root.innerHTML = `
    <div class="toolbar">
      <h2>${zone ? "☁" : "⬡"} ${esc(name)}</h2>
      <span class="muted small">${zone
        ? `CloudStack zone ${esc(zone.zone)} on ${esc(zone.server)}` : "KVM cluster"}${
        view.as_of ? ` · read ${fmtTime(view.as_of)}` : ""}</span>
      <span class="spacer"></span>
      <button class="slim" data-perm="hostkey.scan" id="cl-scan">Scan host keys</button>
      <button class="slim danger" data-perm="inventory.write" id="cl-delete">Delete cluster…</button>
    </div>
    ${view.errors.map((e) => `<div class="status-err small" style="margin-bottom:8px">⚠ ${esc(e)}</div>`).join("")}
    <div class="tabs" id="cl-tabs">${Object.entries(TABS).map(([k, label]) =>
      `<button class="tab" data-tab="${k}">${label}${counts[k] || ""}</button>`).join("")}</div>
    <div id="cl-body"></div>`;
  const page = { body: $("#cl-body", root), base, cluster, view, zone, simple: clusterView === "simple" };
  const show = (t) => {
    root.querySelectorAll("#cl-tabs .tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === t));
    ({ vms: vmsTab, protection: protectionTab, hosts: hostsTab })[t](page);
    gatePerms(root);
  };
  root.querySelectorAll("#cl-tabs .tab").forEach((b) =>
    b.addEventListener("click", () => { setTab(b.dataset.tab); show(b.dataset.tab); }));
  $("#cl-scan", root).addEventListener("click", () => scanHostkeys(name));
  $("#cl-delete", root).addEventListener("click", () => clusterRemoveDialog(cluster, hosts,
    view.vms.filter((v) => v.status === "protected").length));
  show(tab in TABS ? tab : "vms");
}

/* ---- VMs ---- */

/* Every VM picked by hand or seen on the cluster. Protect / Exclude / Include
 * change single VMs; rules for many are made from a selection. */
function vmsTab(page) {
  const { body, base, cluster, view, zone, simple } = page;
  const excluded = new Set(cluster.protection.exclude);  // by hand, not by a rule
  const rows = view.vms;
  const byUuid = new Map(rows.map((v) => [v.uuid, v]));
  const checked = new Set();
  const FILTERS = { all: "All", protected: "Protected", excluded: "Excluded", unprotected: "Not protected" };
  const count = (k) => (k === "all" ? rows.length : rows.filter((v) => v.status === k).length);
  let filter = "all";
  let shown = [];

  const can = {
    protect: (v) => v.status !== "protected" && !excluded.has(v.uuid),
    exclude: (v) => v.status === "protected",
    include: (v) => excluded.has(v.uuid),
  };
  const LABEL = { protect: "Protect", exclude: "Exclude", include: "Include" };

  const how = (v) => {
    if (v.status === "protected") {
      const by = [v.listed ? "picked by hand" : "", v.rule ? `rule ${v.rule}` : "",
        v.listed || v.rule ? "" : "default"].filter(Boolean).join(" · ");
      return `<span class="pill pill-succeeded">protected</span> <span class="muted small">${esc(by)}</span>`;
    }
    if (v.status === "excluded") {
      return `<span class="pill pill-cancelling">excluded</span>
        <span class="muted small">${esc(v.rule ? `rule ${v.rule}` : "by hand")}</span>`;
    }
    return `<span class="muted">not protected</span>`;
  };
  const act = (v, name, label, cls = "") =>
    `<button class="slim ${cls}" data-perm="inventory.write" data-act="${name}" data-uuid="${esc(v.uuid)}">${label}</button>`;
  const actions = (v) => {
    if (v.status === "protected") {
      return `<button class="slim primary" data-perm="backup.run" data-backup="${esc(v.uuid)}">Schedule backup</button>
        ${act(v, "edit", "Edit")}
        ${v.listed ? act(v, "remove", "Remove", "danger") : act(v, "exclude", "Exclude", "danger")}`;
    }
    return can.include(v) ? act(v, "include", "Include") : act(v, "protect", "Protect");
  };
  const row = (v) => {
    const s = v.settings;
    return `<tr${s ? ` class="clickable" data-vm-page="${esc(v.uuid)}"` : ""}>
      <td><input type="checkbox" data-pick="${esc(v.uuid)}"${checked.has(v.uuid) ? " checked" : ""}></td>
      <td>${simple ? esc(v.name || v.uuid) : vmCell(v.name, v.uuid)}</td>
      <td class="small">${esc(v.state || "—")}</td>
      ${simple ? "" : `<td class="small">${esc(v.hypervisor || "—")}</td>${zone
        ? `<td class="small">${esc(v.project ? `${v.project} (project)` : v.account || "—")}</td>` : ""}`}
      <td>${how(v)}</td>
      <td class="mono small" title="${esc(s?.schedule || "")}">${s ? esc(simple ? cronShort(s.schedule) : s.schedule || "manual") : "—"}</td>
      <td>${v.last_backup_status
        ? `${pill(v.last_backup_status)} <span class="muted small">${fmtTime(v.last_backup_at)}</span>`
        : `<span class="muted">${s ? "never" : "—"}</span>`}</td>
      <td class="row-actions"><div class="actions">${actions(v)}</div></td>
    </tr>`;
  };

  body.innerHTML = `
    <div class="toolbar">
      <input type="text" id="vm-q" placeholder="Search name or UUID" autocomplete="off">
      <div class="segmented" id="vm-filter">${Object.entries(FILTERS).map(([k, label]) =>
        `<button data-filter="${k}"${k === filter ? ` class="active"` : ""}>${label} ${count(k)}</button>`).join("")}</div>
      <span class="spacer"></span>
      <button class="slim" data-perm="inventory.write" id="vm-add">Add VMs…</button>
    </div>
    <div class="toolbar" id="vm-bulk" data-perm="inventory.write" hidden>
      <b id="vm-bulk-n"></b>
      ${Object.keys(can).map((k) => `<button class="slim" data-bulk="${k}"></button>`).join("")}
      <button class="slim" data-bulk="rule">New rule from selection…</button>
      <button class="slim" data-bulk="add">Add to rule…</button>
      <span class="spacer"></span>
      <button class="slim" data-bulk="clear">Clear selection</button>
    </div>
    <div class="panel table-wrap"><table>
      <thead><tr><th style="width:28px"><input type="checkbox" id="vm-all" title="select all shown"></th>
        <th>VM</th><th>State</th>${simple ? "" : `<th>Host</th>${zone ? "<th>Account</th>" : ""}`}
        <th>Protection</th><th>Schedule</th><th>Last backup</th><th></th></tr></thead>
      <tbody id="vm-rows"></tbody></table></div>`;
  const tbody = $("#vm-rows", body);

  const drawBulk = () => {
    $("#vm-all", body).checked = shown.length > 0 && shown.every((v) => checked.has(v.uuid));
    const bulk = $("#vm-bulk", body);
    if (!bulk) return;  // removed: the caller may not change the inventory
    const picked = rows.filter((v) => checked.has(v.uuid));
    bulk.hidden = !picked.length;
    $("#vm-bulk-n", bulk).textContent = `${picked.length} selected`;
    for (const k of Object.keys(can)) {
      const n = picked.filter(can[k]).length;
      const btn = $(`[data-bulk="${k}"]`, bulk);
      btn.textContent = `${LABEL[k]} (${n})`;
      btn.disabled = !n;
    }
  };
  const draw = () => {
    const q = $("#vm-q", body).value.trim().toLowerCase();
    shown = rows.filter((v) => (filter === "all" || v.status === filter)
      && (!q || `${v.name || ""} ${v.uuid}`.toLowerCase().includes(q)));
    tbody.innerHTML = shown.map(row).join("") || `<tr><td colspan="9" class="empty">${
      rows.length ? "no VMs match" : `no VMs seen yet${zone ? "" : " — add a hypervisor on the Hosts tab"}`}</td></tr>`;
    wireBackupButtons(tbody);  // also drops the row buttons the caller can't use
    drawBulk();
  };

  const run = async (fn, message) => {
    try {
      await fn();
      toast(message, "success");
      route();
    } catch (err) {
      toast(err.message, "error");
    }
  };
  const does = {
    // A zone's VM is named by CloudStack; a KVM VM keeps the name seen now.
    protect: (vms) => run(() => api(`${base}/vms`, {
      method: "POST", body: vms.map((v) => (zone ? { uuid: v.uuid } : { uuid: v.uuid, name: v.name })),
    }), `${plural(vms.length)} protected`),
    exclude: (vms) => excludeDialog(base, vms),
    include: (vms) => run(() => editProtection(base, (p) => {
      p.exclude = p.exclude.filter((u) => !vms.some((v) => v.uuid === u));
    }), `${plural(vms.length)} included`),
    edit: ([v]) => vmEditDialog({ uuid: v.uuid, cluster: cluster.name, name: v.name }),
    remove: ([v]) => vmRemoveDialog({ uuid: v.uuid, cluster: cluster.name, name: v.name }),
  };

  $("#vm-q", body).addEventListener("input", draw);
  body.querySelectorAll("[data-filter]").forEach((btn) => btn.addEventListener("click", () => {
    filter = btn.dataset.filter;
    body.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("active", b === btn));
    draw();
  }));
  $("#vm-add", body).addEventListener("click", () => vmAddDialog(cluster.name));
  $("#vm-all", body).addEventListener("change", (e) => {
    for (const v of shown) { if (e.target.checked) checked.add(v.uuid); else checked.delete(v.uuid); }
    draw();
  });
  tbody.addEventListener("change", (e) => {
    const uuid = e.target.dataset.pick;
    if (!uuid) return;
    if (e.target.checked) checked.add(uuid); else checked.delete(uuid);
    drawBulk();
  });
  // A row opens its VM's page, unless the click was on one of its controls.
  tbody.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-act]");
    if (btn) does[btn.dataset.act]([byUuid.get(btn.dataset.uuid)]);
    else if (!e.target.closest("button, input, .row-actions")) {
      const uuid = e.target.closest("[data-vm-page]")?.dataset.vmPage;
      if (uuid) window.openVm("", uuid);
    }
  });
  $("#vm-bulk", body).addEventListener("click", (e) => {
    const k = e.target.dataset.bulk;
    const picked = rows.filter((v) => checked.has(v.uuid));
    if (k === "clear") { checked.clear(); draw(); }
    else if (k === "rule") ruleEditor(page, null, picked.map((v) => v.uuid));
    else if (k === "add") addToRuleDialog(page, picked.map((v) => v.uuid));
    else if (k in can) does[k](picked.filter(can[k]));
  });
  draw();
}

/* ---- hosts ---- */

/* A KVM cluster's hypervisors are added by hand; a zone's hosts are read from
 * CloudStack and reached as the zone's connection settings say. */
function hostsTab(page) {
  const { body, base, cluster, view, zone, simple } = page;
  const adv = simple ? "" : "<th>FQDN</th><th>Connection URI</th><th>NBD</th>";
  const status = (name) =>
    `<span class="hv-status" data-hv-name="${esc(name)}">${hvStatusPill("checking")}</span>`;
  const edit = (name) => `<button class="slim" data-perm="inventory.write" data-edit-host="${esc(name)}">Edit</button>`;
  if (zone) {
    body.innerHTML = `
      <div class="toolbar">
        <span class="note-line" style="flex:1">Hosts are read from CloudStack and reached at their
          <b>${zone.address === "ip" ? "IP address" : "name"}</b> with
          <span class="mono">${esc(zone.uri)}</span>${zone.nbd_tls ? " · NBD over TLS" : ""}.</span>
        <button class="slim" data-perm="inventory.write" id="zone-edit">Connection settings…</button>
      </div>
      <div class="panel table-wrap">${view.hosts.length ? `<table>
        <thead><tr><th>Host</th><th>CloudStack</th>${adv}<th></th></tr></thead>
        <tbody>${view.hosts.map((h) => `<tr>
          <td>${esc(h.name)} ${h.hypervisor ? status(h.name) : ""}
            ${zone.hosts[h.name] ? `<span class="pill pill-neutral" title="reached differently from the zone's connection settings">own settings</span>` : ""}
            ${h.error ? `<br><span class="status-err small">⚠ ${esc(h.error)}</span>` : ""}</td>
          <td class="small">${esc([h.state, h.resource_state].filter(Boolean).join(" · ") || "—")}</td>
          ${simple ? "" : h.hypervisor ? hvCells(h.hypervisor) : `<td colspan="3" class="muted small">not reached</td>`}
          <td class="row-actions"><div class="actions">${edit(h.name)}</div></td>
        </tr>`).join("")}</tbody></table>` : `<div class="empty">CloudStack reports no KVM hosts in this zone</div>`}</div>`;
    $("#zone-edit", body).addEventListener("click", () => zoneConnectionDialog(cluster));
    body.querySelectorAll("[data-edit-host]").forEach((btn) => btn.addEventListener("click", () =>
      hostOverrideDialog(cluster, view.hosts.find((h) => h.name === btn.dataset.editHost))));
  } else {
    const hvs = cluster.hypervisors;
    body.innerHTML = `
      <div class="toolbar"><span class="spacer"></span>
        <button class="slim primary" data-perm="inventory.write" id="hv-add">Add hypervisor…</button></div>
      <div class="panel table-wrap">${hvs.length ? `<table>
        <thead><tr><th>Name</th>${adv}<th></th></tr></thead>
        <tbody>${hvs.map((hv) => `<tr>
          <td>${esc(hv.name)} ${status(hv.name)}</td>
          ${simple ? "" : hvCells(hv)}
          <td class="row-actions"><div class="actions">${edit(hv.name)}
            <button class="slim danger" data-perm="inventory.write" data-rm-host="${esc(hv.name)}">Remove</button></div></td>
        </tr>`).join("")}</tbody></table>` : `<div class="empty">no hypervisors</div>`}</div>`;
    $("#hv-add", body).addEventListener("click", () =>
      hypervisorEditDialog(cluster.name, { ...NEW_HYPERVISOR }, true));
    body.querySelectorAll("[data-edit-host]").forEach((btn) => btn.addEventListener("click", () =>
      hypervisorEditDialog(cluster.name, hvs.find((h) => h.name === btn.dataset.editHost))));
    body.querySelectorAll("[data-rm-host]").forEach((btn) => btn.addEventListener("click", () =>
      hypervisorRemoveDialog(cluster.name, btn.dataset.rmHost)));
  }
  // Reachability is probed for this view and cached by the server.
  api(`${base}/status`).then((d) => d.hypervisors || {}).catch(() => ({})).then((byName) => {
    body.querySelectorAll(".hv-status").forEach((el) => {
      const st = byName[el.dataset.hvName];
      el.innerHTML = hvStatusPill(st ? st.status : "unknown");
      if (st?.error) el.title = st.error;
    });
  });
}

/* How a zone's hosts are reached: the same fields when a zone is set up and
 * when its connection settings are edited. */
export function zoneFieldsHtml(z = {}) {
  return `
    <label class="field"><span>Libvirt URI for every host ({fqdn} substituted; no query params; qemu, qemu+ssh, qemu+tls)</span>
      <input type="text" id="z-uri" class="mono" value="${esc(z.uri || NEW_HYPERVISOR.uri)}"></label>
    <label class="field"><span>Reach each host at</span>
      <select id="z-address">
        <option value="name">its name in CloudStack</option>
        <option value="ip"${z.address === "ip" ? " selected" : ""}>its IP address in CloudStack</option>
      </select></label>
    <label class="check"><input type="checkbox" class="toggle" id="z-nbd-tls"${z.nbd_tls ? " checked" : ""}> NBD over TLS</label>
    <label class="field"><span>Max concurrent backups per host (empty = use system default)</span>
      <input type="number" id="z-maxconc" class="mono" step="1" min="1" value="${esc(z.max_concurrent_backups ?? "")}"></label>`;
}

export function collectZoneFields(root) {
  const uri = $("#z-uri", root).value.trim();
  const error = hypervisorUriError(uri, "host.example");
  if (error) throw new Error(error);
  const maxconc = $("#z-maxconc", root).value.trim();
  return {
    uri,
    address: $("#z-address", root).value,
    nbd_tls: $("#z-nbd-tls", root).checked,
    max_concurrent_backups: maxconc ? Number(maxconc) : null,
  };
}

/* PATCH the zone link, then collect the keys of hosts now reached elsewhere
 * (nothing is trusted: they wait in the banner). */
async function saveZone(cluster, patch) {
  await api(`/clusters/${enc(cluster.name)}`, { method: "PATCH", body: { cloudstack: patch } });
  toast(`${cluster.name} saved`, "success");
  await scanHostkeys(cluster.name);
}

function zoneConnectionDialog(cluster) {
  const backdrop = openModal(`Connection settings of ${cluster.name}`, `
    ${zoneFieldsHtml(cluster.cloudstack)}
    <div class="form-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Save</button>
    </div>`);
  wireForm(backdrop, async () => {
    await saveZone(cluster, collectZoneFields(backdrop));
    backdrop.remove();
  });
}

/* One host's own settings; all empty removes them. */
function hostOverrideDialog(cluster, host) {
  const zone = cluster.cloudstack;
  const own = zone.hosts[host.name] || {};
  const backdrop = openModal(`Host ${host.name}`, `
    <p class="muted small">Leave a field empty to reach this host as the zone's connection settings say.</p>
    <label class="field"><span>FQDN or address</span>
      <input type="text" id="o-fqdn" class="mono" value="${esc(own.fqdn || "")}"
        placeholder="${esc((zone.address === "ip" ? host.ip : host.name) || "")}"></label>
    <label class="field"><span>NBD IP: backup data network, NBD and ssh commands</span>
      <input type="text" id="o-nbd-ip" class="mono" value="${esc(own.nbd_ip || "")}"></label>
    <label class="field"><span>Max concurrent backups</span>
      <input type="number" id="o-maxconc" class="mono" step="1" min="1" value="${esc(own.max_concurrent_backups ?? "")}"></label>
    <div class="form-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Save</button>
    </div>`);
  wireForm(backdrop, async () => {
    const maxconc = $("#o-maxconc", backdrop).value.trim();
    const next = {
      fqdn: $("#o-fqdn", backdrop).value.trim() || null,
      nbd_ip: $("#o-nbd-ip", backdrop).value.trim() || null,
      max_concurrent_backups: maxconc ? Number(maxconc) : null,
    };
    const any = Object.values(next).some((v) => v != null);
    await saveZone(cluster, { hosts: { [host.name]: any ? next : null } });
    backdrop.remove();
  });
}

/* ---- cluster and hypervisor dialogs ---- */

/* Delete a whole cluster: every VM it backs up is trimmed to its newest chain
 * and orphaned. Typed confirmation (the cluster name). */
function clusterRemoveDialog(cluster, hosts, vms) {
  const backdrop = openModal(`Delete cluster ${cluster.name}`, `
    <p>Delete cluster <b>${esc(cluster.name)}</b>
    (${plural(hosts, "host")}, ${plural(vms, "protected VM")})?</p>
    ${cluster.cloudstack ? `<p class="muted small">The zone itself is untouched and can be set up again.</p>` : ""}
    <p class="muted small">Every VM's backups are trimmed to the <b>newest chain</b> and kept
    on disk as <i>orphaned backups</i> (restorable, prunable). Older chains are deleted now.
    Refused while any of its VMs has a running job.</p>
    <label class="field"><span>Type the cluster name to confirm</span>
      <input type="text" id="cr-confirm" class="mono" placeholder="${esc(cluster.name)}" autocomplete="off"></label>
    <div class="form-error" id="cr-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go disabled>Delete cluster</button>
    </div>`);
  wireTypedConfirm(backdrop, "#cr-confirm", cluster.name);
  wireForm(backdrop, async () => {
    await api(`/clusters/${enc(cluster.name)}`, { method: "DELETE" });
    backdrop.remove();
    toast(`cluster ${cluster.name} deleted — its VMs' backups are now orphans`, "success");
    navigate("#/virtual-infrastructure");
  });
}

/* The cluster's VMs are read from its hypervisors: after those change, have
 * the server read them again. */
function readAgain(clusterName) {
  return api(`/clusters/${enc(clusterName)}/inventory?refresh=true`).catch(() => {});
}

/* Edit (PUT) or add (POST) a hypervisor in a cluster. */
function hypervisorEditDialog(clusterName, hv, isNew = false) {
  const backdrop = openModal(
    isNew ? `Add hypervisor to ${clusterName}` : `Edit hypervisor ${hv.name}`, `
    ${isNew
    ? `<label class="field"><span>Name</span>
          <input type="text" id="h-name" class="mono" placeholder="hv101" autocomplete="off"></label>`
    : `<label class="field"><span>Name (fixed)</span><span class="mono">${esc(hv.name)}</span></label>`}
    <label class="field"><span>FQDN</span>
      <input type="text" id="h-fqdn" class="mono" value="${esc(hv.fqdn || "")}"></label>
    <label class="field"><span>Libvirt URI ({fqdn} substituted; no query params; qemu, qemu+ssh, qemu+tls)</span>
      <input type="text" id="h-uri" class="mono" value="${esc(hv.uri)}"></label>
    <label class="field"><span>NBD IP: backup data network, NBD and ssh commands (empty = use fqdn / URI host)</span>
      <input type="text" id="h-nbd-ip" class="mono" value="${esc(hv.nbd_ip || "")}"></label>
    <label class="check"><input type="checkbox" class="toggle" id="h-nbd-tls" ${hv.nbd_tls ? "checked" : ""}> NBD over TLS</label>
    <label class="field"><span>Max concurrent backups (empty = use system default)</span>
      <input type="number" id="h-maxconc" class="mono" step="1" min="1" value="${esc(hv.max_concurrent_backups ?? "")}"></label>
    <div class="form-error" id="h-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Save</button>
    </div>`);
  wireForm(backdrop, async () => {
    const name = isNew ? $("#h-name", backdrop).value.trim() : hv.name;
    if (!name) throw new Error("name is required");
    const fqdn = $("#h-fqdn", backdrop).value.trim();
    const uri = $("#h-uri", backdrop).value.trim();
    const uriError = hypervisorUriError(uri, fqdn);
    if (uriError) throw new Error(uriError);
    const maxconc = $("#h-maxconc", backdrop).value.trim();
    // Spread the current hypervisor first so fields without a form input (and any
    // future field) are preserved through the full-replace PUT, then override.
    const body = { ...hv };
    body.name = name;
    body.fqdn = fqdn;
    body.uri = uri;
    body.nbd_ip = $("#h-nbd-ip", backdrop).value.trim() || null;
    body.nbd_tls = $("#h-nbd-tls", backdrop).checked;
    body.max_concurrent_backups = maxconc ? Number(maxconc) : null;
    const saved = isNew
      ? await api(`/clusters/${enc(clusterName)}/hypervisors`, { method: "POST", body })
      : await api(`/clusters/${enc(clusterName)}/hypervisors/${enc(hv.name)}`, { method: "PUT", body });
    await readAgain(clusterName);
    backdrop.remove();
    toast(`hypervisor ${name} ${isNew ? "added" : "updated"}`, "success");
    // The server keyscans a new/changed host; unconfirmed keys need review.
    const pending = saved?.hostkeys?.pending?.length || 0;
    if (pending) toast(`${pending} SSH host key(s) awaiting confirmation`, "info");
    route();
  });
}

const NEW_HYPERVISOR = {
  name: "", fqdn: "", uri: "qemu+ssh://root@{fqdn}/system", nbd_ip: null, nbd_tls: false,
  max_concurrent_backups: null,
};

function hypervisorRemoveDialog(clusterName, hvName) {
  const backdrop = openModal(`Remove hypervisor ${hvName}`, `
    <p>Remove <b class="mono">${esc(hvName)}</b> from cluster <b>${esc(clusterName)}</b>?</p>
    <p class="muted small">Only the config entry is removed — nothing on the host is touched.
    VMs of this cluster stay configured; they just can no longer be discovered or backed up
    via this hypervisor.</p>
    <div class="form-error" id="hr-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go>Remove hypervisor</button>
    </div>`);
  wireForm(backdrop, async () => {
    await api(`/clusters/${enc(clusterName)}/hypervisors/${enc(hvName)}`, { method: "DELETE" });
    await readAgain(clusterName);
    backdrop.remove();
    toast(`hypervisor ${hvName} removed`, "success");
    route();
  });
}
