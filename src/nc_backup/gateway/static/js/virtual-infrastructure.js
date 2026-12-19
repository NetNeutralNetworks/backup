/* ---------------- virtual infrastructure ---------------- */

/* CloudStack servers with their zones, and KVM clusters, in a sidebar; the
 * chosen one beside it. A zone that is set up is a cluster whose hosts and VMs
 * are read from CloudStack; a KVM cluster's hypervisors are added by hand. */

import { availableServers, clusterView, currentServer, setClusterView } from "./state.js";
import {
  $,
  apiOn,
  esc,
  fanoutCtxHtml,
  fmtTime,
  focusServer,
  gatePerms,
  isAllScope,
  main,
  serverCtxHtml,
  srvChip,
  toast,
} from "./core.js";
import { collectZoneFields, renderCluster, zoneFieldsHtml } from "./cluster-view.js";
import { openModal, segmentedHtml, wireForm, wireViewToggle } from "./components.js";
import { pendingKeys, pendingKeysBanner, wireHostkeyButtons } from "./hostkeys.js";
import { modeOptionsHtml } from "./protection-editor.js";
import { navigate, route } from "./main.js";

const enc = encodeURIComponent;
const PATH = "/virtual-infrastructure";
// The kinds of virtual infrastructure, by config `type`.
const TYPES = { cloudstack: "CloudStack" };
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

/* The page's address: `kind` "s" (a CloudStack server) or "c" (a cluster). */
const hashFor = (kind, name, tab) =>
  `#/virtual-infrastructure/${kind}/${enc(name)}${tab ? `/${tab}` : ""}`;

/* Show an item of backup server `server` (null: the active one). */
function open(kind, name, server, tab) {
  focusServer(server);
  navigate(hashFor(kind, name, tab));
}

/* One backup server's infrastructure: {server, servers, clusters, pending,
 * error}. `servers` carry their zones; `clusters` are as configured, each with
 * `backed`: the same cluster as it is backed up. */
async function loadGroup(id, refresh) {
  const on = id || currentServer;
  try {
    const [infra, stored, backed, pending] = await Promise.all([
      apiOn(on, PATH), apiOn(on, "/clusters"), apiOn(on, "/inventory?vms=false"), pendingKeys(on),
    ]);
    const servers = await Promise.all(infra.virtual_infrastructure.map(async (s) => ({
      ...s,
      ...(await apiOn(on, `${PATH}/${enc(s.name)}/zones${refresh ? "?refresh=true" : ""}`)
        .catch((err) => ({ zones: [], as_of: null, errors: [err.message] }))),
    })));
    const byName = Object.fromEntries(backed.clusters.map((c) => [c.name, c]));
    const clusters = stored.clusters.map((c) => ({ ...c, backed: byName[c.name] }));
    return { server: id, servers, clusters, pending };
  } catch (err) {
    return { server: id, servers: [], clusters: [], pending: [], error: err.message };
  }
}

/* What the address names, if the active backup server has it; else the first
 * cluster or server there is. Null when nothing is configured. */
function selection(groups) {
  const [view, kind, name, tab] = location.hash.replace(/^#\//, "").split("/").map(decodeURIComponent);
  const here = groups.find((g) => (g.server || currentServer) === currentServer);
  const list = (g, k) => (k === "c" ? g.clusters : g.servers);
  if (view === "virtual-infrastructure" && here && ["c", "s"].includes(kind)
      && list(here, kind).some((x) => x.name === name)) {
    return { kind, name, tab };
  }
  for (const g of [here, ...groups].filter(Boolean)) {
    for (const k of ["c", "s"]) {
      if (list(g, k).length) {
        focusServer(g.server);
        return { kind: k, name: list(g, k)[0].name };
      }
    }
  }
  return null;
}

function sidebarHtml(groups, sel) {
  const none = `<div class="vi-none muted small">none</div>`;
  return groups.map((g) => {
    const tag = ` data-server="${esc(g.server || "")}"`;
    const here = (g.server || currentServer) === currentServer;
    const active = (kind, name) => (here && sel?.kind === kind && sel.name === name ? " active" : "");
    const head = (title, add) => `<div class="section-head"><span class="sh-title">${title}</span><span style="flex:1"></span>
      <button class="slim" data-perm="inventory.write"${tag} data-add="${add}">Add…</button></div>`;
    const cluster = (c, label, icon, sub) => `<a class="vi-item${sub}${active("c", c.name)}"${tag} data-open="c" data-name="${esc(c.name)}">
      <span class="vi-name">${icon} ${esc(label)}</span>
      <span class="muted small">${plural(c.backed?.hypervisors.length || 0, "host")} · ${c.backed?.protected || 0} protected</span></a>`;
    const byName = Object.fromEntries(g.clusters.map((c) => [c.name, c]));
    const zone = (s, z) => (byName[z.cluster]
      ? cluster(byName[z.cluster], z.cluster === z.name ? z.name : `${z.name} (${z.cluster})`, "◦", " vi-sub")
      : `<div class="vi-item vi-sub"><span class="vi-name muted">◦ ${esc(z.name)}</span>
          <button class="slim" data-perm="inventory.write"${tag} data-setup="${esc(s.name)}" data-zone="${esc(z.name)}">Set up…</button></div>`);
    const keys = g.pending.length
      ? `<span class="pill pill-cancelling" title="SSH host keys awaiting confirmation">${plural(g.pending.length, "host key")}</span>` : "";
    return `<div class="vi-group">
      ${g.server ? `<div class="vi-group-head">${srvChip(g.server)} ${keys}</div>` : ""}
      ${g.error ? `<div class="status-err small">⚠ ${esc(g.error)}</div>` : `
      ${head("CloudStack", "server")}
      ${g.servers.map((s) => `<a class="vi-item${active("s", s.name)}"${tag} data-open="s" data-name="${esc(s.name)}">
          <span class="vi-name">☁ ${esc(s.name)}</span>
          ${s.errors.length ? `<span class="pill pill-failed" title="${esc(s.errors.join("; "))}">error</span>` : ""}</a>
        ${s.zones.map((z) => zone(s, z)).join("")}`).join("") || none}
      ${head("KVM clusters", "cluster")}
      ${g.clusters.filter((c) => !c.cloudstack).map((c) => cluster(c, c.name, "⬡", "")).join("") || none}`}
    </div>`;
  }).join("");
}

/* A CloudStack server: its zones, each set up as a cluster or not yet. */
function serverView(root, s) {
  root.innerHTML = `
    <div class="toolbar">
      <h2>☁ ${esc(s.name)}</h2>
      <span class="muted small">${esc(TYPES[s.type] || s.type)} · <span class="mono">${esc(s.url)}</span>${
        s.as_of ? ` · read ${fmtTime(s.as_of)}` : ""}</span>
      <span class="spacer"></span>
      <button class="slim" data-perm="inventory.write" id="infra-edit">Edit</button>
      <button class="slim danger" data-perm="inventory.write" id="infra-rm">Remove</button>
    </div>
    ${s.errors.map((e) => `<div class="status-err small" style="margin-bottom:8px">⚠ ${esc(e)}</div>`).join("")}
    <div class="panel table-wrap">${s.zones.length ? `<table>
      <thead><tr><th>Zone</th><th>KVM hosts</th><th>VMs</th><th>Backed up as</th><th></th></tr></thead>
      <tbody>${s.zones.map((z) => `<tr>
        <td><b>${esc(z.name)}</b></td>
        <td>${z.hosts}</td>
        <td>${z.vms}</td>
        <td>${z.cluster ? `cluster ${esc(z.cluster)}` : `<span class="muted">not set up</span>`}</td>
        <td class="row-actions"><div class="actions">${z.cluster
          ? `<button class="slim" data-open="c" data-name="${esc(z.cluster)}">Open ›</button>`
          : `<button class="slim primary" data-perm="inventory.write" data-setup="${esc(s.name)}" data-zone="${esc(z.name)}">Set up…</button>`}</div></td>
      </tr>`).join("")}</tbody></table>` : `<div class="empty">no zones read</div>`}</div>
    <div class="note-line">A zone that is set up is a cluster: its KVM hosts and VMs are read from
      CloudStack, and its protection rules decide which VMs are backed up.</div>`;
  $("#infra-edit", root).addEventListener("click", () => serverDialog(currentServer, s));
  $("#infra-rm", root).addEventListener("click", () => removeDialog(s.name));
}

export async function renderVirtualInfrastructure(opts = {}) {
  const allScope = isAllScope();
  const groups = await Promise.all(
    (allScope ? availableServers.map((s) => s.id) : [null]).map((id) => loadGroup(id, opts.refresh)));
  const sel = selection(groups);  // may focus another backup server
  const here = groups.find((g) => (g.server || currentServer) === currentServer);
  const simple = clusterView === "simple";

  main.innerHTML = `
    <div class="vi-layout">
      <aside class="vi-side"><div class="vi-side-inner">${sidebarHtml(groups, sel)}</div></aside>
      <div class="vi-page">
        <div class="toolbar"><h1>Virtual infrastructure</h1><span class="spacer"></span>
          ${segmentedHtml("cluster-view", simple)}
          <button id="vi-refresh">Refresh</button></div>
        ${allScope ? fanoutCtxHtml() : serverCtxHtml()}
        <div id="vi-keys">${pendingKeysBanner(here?.pending || [])}</div>
        <section id="vi-main"></section>
      </div>
    </div>`;

  // A host whose key was just confirmed can be read: read the cluster again.
  const reread = () => renderVirtualInfrastructure({ refresh: true });
  wireHostkeyButtons(reread);
  wireViewToggle("#cluster-view", clusterView, "nc-cluster-view", (v) => { setClusterView(v); route(); });
  $("#vi-refresh").addEventListener("click", (e) => {
    e.target.disabled = true;
    e.target.textContent = "Refreshing…";
    renderVirtualInfrastructure({ refresh: true });
  });
  // Sidebar and server view. Adding acts on the group's backup server without
  // focusing it: what is shown beside it stays on the active one.
  $(".vi-layout").addEventListener("click", (e) => {
    const el = e.target.closest("[data-open], [data-setup], [data-add]");
    if (!el) return;
    const d = el.dataset;
    const on = d.server || currentServer;
    if (d.setup) zoneSetupDialog(on, d.setup, d.zone);
    else if (d.add === "server") serverDialog(on, null);
    else if (d.add === "cluster") clusterAddDialog(on);
    else open(d.open, d.name, on);
  });

  const target = $("#vi-main");
  if (!sel) {
    target.innerHTML = `<div class="panel empty">Nothing to back up yet. Add a CloudStack server to back up
      its zones, or a KVM cluster to add hypervisors by hand.</div>`;
  } else if (sel.kind === "s") {
    serverView(target, here.servers.find((s) => s.name === sel.name));
  } else {
    try {
      await renderCluster(target, sel.name, sel.tab, {
        refresh: opts.refresh,
        setTab: (tab) => history.replaceState(null, "", hashFor("c", sel.name, tab)),
      });
    } catch (err) {
      target.innerHTML = `<div class="panel status-err">${esc(err.message)}</div>`;
    }
    // A zone's first read collects its hosts' keys: show the ones that came in.
    const pending = await pendingKeys();
    if ($("#vi-keys") && pending.length !== (here?.pending.length || 0)) {
      $("#vi-keys").innerHTML = pendingKeysBanner(pending);
      wireHostkeyButtons(reread);
    }
  }
  gatePerms();
}

/* Add (POST) or edit (PATCH) a CloudStack server on backup server `on`. Blank
 * keys on edit keep the stored ones; the API refuses a new URL without both. */
function serverDialog(on, s) {
  const isNew = !s;
  const keep = isNew ? "" : ` placeholder="unchanged"`;
  const backdrop = openModal(isNew ? "Add CloudStack server" : `Edit ${s.name}`, `
    ${isNew
      ? `<label class="field"><span>Name</span>
          <input type="text" id="i-name" placeholder="cloudstack" autocomplete="off"></label>`
      : `<label class="field"><span>Name (fixed)</span><span class="mono">${esc(s.name)}</span></label>`}
    <label class="field"><span>CloudStack API URL</span>
      <input type="text" id="i-url" class="mono" placeholder="https://cloud.example/client/api" value="${esc(s?.url || "")}"></label>
    <p class="muted small">The Read-Only Admin role is enough to back up. To restore into CloudStack, use an Admin-type role that allows
      <span class="mono">listVirtualMachines, listSystemVms, listRouters, listHosts, listStoragePools, listZones, listVolumes,
      queryAsyncJobResult, importVolume, detachVolume, attachVolume, deployVirtualMachine, deleteVolume, listDomains,
      listAccounts, listProjects, listNetworks, listServiceOfferings, listTemplates</span>
      and ends with a rule that denies <span class="mono">*</span>.</p>
    <label class="field"><span>API key</span>
      <input type="password" id="i-api" class="mono" autocomplete="off"${keep}></label>
    <label class="field"><span>Secret key</span>
      <input type="password" id="i-secret" class="mono" autocomplete="off"${keep}></label>
    <label class="field"><span>CA certificate (PEM, optional: trusted instead of the system store)</span>
      <textarea class="json-edit" style="min-height:90px" id="i-ca">${esc(s?.ca_cert || "")}</textarea></label>
    <div class="form-error" id="i-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>${isNew ? "Add" : "Save"}</button>
    </div>`);
  wireForm(backdrop, async () => {
    const name = isNew ? $("#i-name", backdrop).value.trim() : s.name;
    const body = {
      url: $("#i-url", backdrop).value.trim(),
      ca_cert: $("#i-ca", backdrop).value.trim() || null,
    };
    const apiKey = $("#i-api", backdrop).value.trim();
    const secretKey = $("#i-secret", backdrop).value.trim();
    if (apiKey) body.api_key = apiKey;
    if (secretKey) body.secret_key = secretKey;
    if (!name) throw new Error("name is required");
    if (isNew) {
      if (!apiKey || !secretKey) throw new Error("both keys are required");
      await apiOn(on, PATH, { method: "POST", body: { type: "cloudstack", name, ...body } });
    } else {
      await apiOn(on, `${PATH}/${enc(name)}`, { method: "PATCH", body });
    }
    backdrop.remove();
    toast(`${name} ${isNew ? "added" : "saved"}`, "success");
    open("s", name, on);
  });
}

function removeDialog(name) {
  const backdrop = openModal(`Remove ${name}`, `
    <p class="muted">Removes the server from the configuration. Refused while a cluster
    takes a zone from it: delete those clusters first.</p>
    <div class="form-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go>Remove</button>
    </div>`);
  wireForm(backdrop, async () => {
    await apiOn(currentServer, `${PATH}/${enc(name)}`, { method: "DELETE" });
    backdrop.remove();
    toast(`${name} removed`, "success");
    navigate("#/virtual-infrastructure");
  });
}

/* Set a zone up: a cluster that takes its hosts and VMs from the zone. */
function zoneSetupDialog(on, server, zone) {
  const backdrop = openModal(`Back up zone ${zone}`, `
    <p class="muted small">The zone becomes a cluster: its KVM hosts and VMs are read from
      <b>${esc(server)}</b>. The SSH host keys of its hosts are collected and wait for your confirmation.</p>
    <label class="field"><span>Cluster name</span>
      <input type="text" id="z-name" value="${esc(zone)}" autocomplete="off"></label>
    ${zoneFieldsHtml()}
    <label class="field"><span>Back up</span>
      <select id="z-mode">${modeOptionsHtml("zone")}</select></label>
    <div class="form-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Set up</button>
    </div>`);
  wireForm(backdrop, async () => {
    const name = $("#z-name", backdrop).value.trim();
    if (!name) throw new Error("a cluster name is required");
    await apiOn(on, "/clusters", { method: "POST", body: {
      name,
      cloudstack: { server, zone, ...collectZoneFields(backdrop) },
      protection: { mode: $("#z-mode", backdrop).value },
    } });
    backdrop.remove();
    toast(`zone ${zone} set up as cluster ${name}`, "success");
    open("c", name, on);
  });
}

function clusterAddDialog(on) {
  const backdrop = openModal("Add KVM cluster", `
    <p class="muted small">A cluster of KVM hosts you add by hand. Its VMs are read from those hosts.</p>
    <label class="field"><span>Name</span>
      <input type="text" id="c-name" placeholder="cluster-a" autocomplete="off"></label>
    <div class="form-error" id="c-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Add cluster</button>
    </div>`);
  wireForm(backdrop, async () => {
    const name = $("#c-name", backdrop).value.trim();
    if (!name) throw new Error("name is required");
    await apiOn(on, "/clusters", { method: "POST", body: { name } });
    backdrop.remove();
    toast(`cluster ${name} added`, "success");
    open("c", name, on, "hosts");
  });
}
