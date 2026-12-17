/* ---------------- VMs ---------------- */

import { currentServer, setVmView, vmNames, vmView } from "./state.js";
import {
  $,
  api,
  cachedApi,
  currentServerInfo,
  elapsedHtml,
  esc,
  escJs,
  fetchAllVms,
  findOn,
  fleet,
  fmtBytes,
  fmtRate,
  fmtTime,
  focusServer,
  gatePerms,
  hvCells,
  isAllScope,
  loadVmNames,
  main,
  pill,
  restorePointOptions,
  scopeContextHtml,
  serverBase,
  serverLabel,
  sinceQ,
  srvChip,
  toast,
  vmCell,
} from "./core.js";
import { C_GOLD, C_GREEN, C_TERRA, backupBarLabel, fmtSecs, ncChart } from "./charts.js";
import { cronNextFires, cronShort, logView, openModal, parseCron, segmentedHtml, wireForm, wireTypedConfirm, wireViewToggle } from "./components.js";
import { jobsTable, scheduleDialog } from "./jobs.js";
import { excludeDialog } from "./protection-editor.js";
import { BUILTIN_SOURCE, collectSettings, inheritFrom, ownSettings, settingRows, settingsContext, settingsFormHtml, wireSettingsForm } from "./settings-form.js";
import { onCleanup, route } from "./main.js";

/* Backup / Edit / Remove actions for a VM row (permission-gated) — shared by
 * the cluster fold tables and the VMs page. In all-scope, `server` tags each
 * button with its owning server; the wire* handlers focus it before acting. */
function vmActionsCell(vm, server = null) {
  const srv = server ? ` data-server="${esc(server)}"` : "";
  return `<td class="row-actions" onclick="event.stopPropagation()">
    <div class="actions">
      <button class="slim primary" data-perm="backup.run"${srv} data-backup="${esc(vm.uuid)}">Schedule backup</button>
      <button class="slim" data-perm="inventory.write"${srv} data-edit-vm="${esc(vm.uuid)}">Edit</button>
      <button class="slim danger" data-perm="inventory.write"${srv} data-rm-vm="${esc(vm.uuid)}">Remove</button>
    </div></td>`;
}

export function wireBackupButtons(root = main) {
  root.querySelectorAll("[data-backup]").forEach((btn) => {
    // Opens the shared backup modal with the VM fixed; a data-server tag
    // (all-scope rows) focuses the owning server first.
    btn.addEventListener("click", () => {
      focusServer(btn.dataset.server);
      scheduleDialog({ uuid: btn.dataset.backup });
    });
  });
  gatePerms(root);  // drop action buttons the caller can't use (UX only)
}


/* Edit a VM: its name, disks and the backup settings it sets itself. Every
 * other setting is inherited from its rule or its cluster's default. */
function wireVmEditButtons(vms, root = main) {
  root.querySelectorAll("[data-edit-vm]").forEach((btn) => {
    btn.addEventListener("click", () => {
      focusServer(btn.dataset.server);
      const vm = findOn(vms, btn.dataset.server, btn.dataset.editVm);
      if (vm) vmEditDialog(vm);
    });
  });
}

/* A VM's effective settings and the level each comes from; one the VM sets
 * itself can be reverted to the inherited value. `row`: its inventory row. */
function settingsTableHtml(vm, row, backupCfg) {
  const from = {
    vm: "this VM",
    rule: `rule ${row?.rule}`,
    default: "the cluster default",
  };
  return `<table>
    <thead><tr><th>Setting</th><th>Value</th><th>From</th><th></th></tr></thead>
    <tbody>${settingRows(vm, backupCfg).map(([field, label, value]) => {
      const source = row?.sources?.[field];
      return `<tr>
        <td>${esc(label)}</td>
        <td>${esc(value)}</td>
        <td class="small ${source === "vm" ? "" : "muted"}">${esc(from[source] || BUILTIN_SOURCE)}</td>
        <td class="row-actions"><div class="actions">${source === "vm"
          ? `<button class="slim" data-perm="inventory.write" data-revert="${field}">Revert to inherited</button>` : ""}</div></td>
      </tr>`;
    }).join("")}</tbody></table>`;
}

/* Drop one setting from the VM's entry, so it is inherited again. */
async function revertSetting(vm, field) {
  const path = `/clusters/${encodeURIComponent(vm.cluster)}/vms/${encodeURIComponent(vm.uuid)}`;
  try {
    const entry = await api(path);
    delete entry[field];
    if (field === "compress") delete entry.compress_level;
    await api(path, { method: "PUT", body: entry });
    toast(`${field} is inherited again`, "success");
    route();
  } catch (err) {
    toast(err.message, "error");
  }
}

/* How a VM comes to be backed up, in a few words. */
function protectionText(row) {
  if (!row) return "";
  const by = row.rule ? `rule ${row.rule}` : "the cluster default";
  return row.listed ? `picked by hand · inherits from ${by}` : `backed up by ${by}`;
}

/* `vm`: {uuid, cluster, name}. A VM that only a rule backs up gets an entry of
 * its own on the first save (POST); one picked by hand is replaced (PUT). */
export async function vmEditDialog(vm) {
  const base = `/clusters/${encodeURIComponent(vm.cluster)}`;
  const [ctx, cluster, view] = await Promise.all([
    settingsContext(), api(base), api(`${base}/inventory`),
  ]);
  const row = view.vms.find((v) => v.uuid === vm.uuid);
  const entry = (cluster.vms || []).find((v) => v.uuid === vm.uuid);
  const rule = cluster.protection.rules.find((r) => r.name === row?.rule);
  const { values: inherited, from } = inheritFrom([
    ["the cluster default", cluster.protection.settings],
    ...(rule ? [[`rule ${rule.name}`, rule.settings]] : []),
  ]);
  const own = ownSettings(entry);
  const name = entry?.name || row?.name || vm.name;
  const backdrop = openModal(`Edit VM ${name || vm.uuid.slice(0, 8)}`, `
    <div class="form-warning" id="e-problem" hidden></div>
    <label class="field"><span>UUID (fixed)</span><span class="mono">${esc(vm.uuid)}</span></label>
    <label class="field"><span>Name</span>
      <input type="text" id="e-name" value="${esc(entry?.name || "")}" placeholder="${esc(row?.name || "")}"></label>
    <label class="field"><span>Disks (comma-separated target devs, empty = all)</span>
      <input type="text" id="e-disks" class="mono" value="${esc((entry?.disks || []).join(", "))}"></label>
    <div class="section-head"><span class="sh-title">Backup settings</span>
      <span class="muted small">${esc(protectionText(row))}</span><span style="flex:1"></span>
      <button type="button" class="link" id="e-revert-all">Revert all to inherited</button></div>
    ${settingsFormHtml("e", ctx, { own })}
    <div class="form-error" id="e-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Save</button>
    </div>`);
  const form = wireSettingsForm(backdrop, "e", ctx, {
    own, inherited, from, level: "this VM", originalCompress: row?.settings?.compress,
  });
  $("#e-revert-all", backdrop).addEventListener("click", form.revertAll);
  // Ceph RBD backups take no compress/raw options. Looked up after the dialog
  // opens (discovery can be slow); an unknown engine leaves the options on.
  api(`/vms/${encodeURIComponent(vm.uuid)}/location`).then((loc) => {
    form.hide("compress", loc.engine === "rbd");
    form.hide("raw", loc.engine === "rbd");
    const problem = $("#e-problem", backdrop);
    problem.textContent = loc.problem ? `⚠ ${loc.problem}` : "";
    problem.hidden = !loc.problem;
  }).catch(() => {});
  wireForm(backdrop, async () => {
    const body = {
      uuid: vm.uuid,
      name: $("#e-name", backdrop).value.trim() || null,
      disks: $("#e-disks", backdrop).value.split(",").map((s) => s.trim()).filter(Boolean),
      ...collectSettings(backdrop, "e"),
    };
    if (entry) await api(`${base}/vms/${encodeURIComponent(vm.uuid)}`, { method: "PUT", body });
    else await api(`${base}/vms`, { method: "POST", body });
    backdrop.remove();
    toast(`VM ${body.name || name || vm.uuid.slice(0, 8)} updated`, "success");
    route();
  });
}

/* Pick VMs by hand: discover the hypervisors' domains, check the ones to add,
 * optionally give them settings of their own, POST as one batch.
 *
 * `opts.clusters` ([{name, server}], from the VMs page) turns the target into a
 * picker; without it the cluster is fixed. Changing the pick rebuilds the whole
 * form, since the discovered domains and the inherited settings come from that
 * cluster. */
export async function vmAddDialog(clusterName, opts = {}) {
  const picks = opts.clusters?.length ? opts.clusters : null;
  let sel = picks ? Math.max(0, picks.findIndex((c) => c.name === clusterName)) : 0;
  let seq = 0;  // drops a slow discovery superseded by another pick

  const backdrop = openModal(picks ? "Add VMs" : `Add VMs to ${clusterName}`,
    `<p class="muted">loading…</p>`);

  const pickerHtml = () => (picks
    ? `<label class="field"><span>Cluster</span>
        <select id="a-cluster">${picks.map((c, i) =>
      `<option value="${i}"${i === sel ? " selected" : ""}>${esc(c.name)}${c.server ? ` · ${esc(serverLabel(c.server))}` : ""}</option>`).join("")}</select></label>`
    : "");
  const wirePicker = () => {
    const el = $("#a-cluster", backdrop);
    if (el) el.addEventListener("change", () => { sel = Number(el.value); renderBody(); });
  };

  async function renderBody() {
    const target = picks ? picks[sel] : { name: clusterName, server: null };
    const base = `/clusters/${encodeURIComponent(target.name)}`;
    const mine = ++seq;
    focusServer(target.server);  // no-op per-server
    $(".modal-body", backdrop).innerHTML =
      `${pickerHtml()}<p class="muted">discovering domains on ${esc(target.name)}…</p>`;
    wirePicker();

    const [ctx, cluster] = await Promise.all([settingsContext(), api(base).catch(() => null)]);
    let data;
    try {
      data = await api(`${base}/discover`);
    } catch (err) {
      data = { domains: [], errors: [err.message] };
    }
    if (!backdrop.isConnected || mine !== seq) return;  // closed, or superseded
    const available = (data.domains || []).filter((d) => !d.configured);
    const { values: inherited, from } = inheritFrom(
      [["the cluster default", cluster?.protection?.settings]]);

    $(".modal-body", backdrop).innerHTML = `
      ${pickerHtml()}
      ${data.errors?.length ? `<div class="form-error" style="margin:0 0 10px">${data.errors.map((e) => `⚠ ${esc(e)}`).join("<br>")}</div>` : ""}
      ${available.length ? `
        <span class="field-label">Domains not yet backed up — check to add</span>
        <div class="domain-list">
          ${available.map((d, i) => `
            <label class="check">
              <input type="checkbox" data-dom="${i}">
              <b>${esc(d.cloudstack?.name || d.name)}</b>
              ${d.cloudstack ? `<span class="mono small muted" title="libvirt domain">${esc(d.name)}</span>` : ""}
              <span class="pill ${d.state === "running" ? "pill-running" : "pill-neutral"}">${esc(d.state)}</span>
              <span class="muted small">${esc(d.hypervisor)}</span>
              <span class="mono small muted">${esc(d.uuid)}</span>
              <span class="form-warning" style="flex-basis:100%; margin:0" hidden></span>
            </label>`).join("")}
        </div>`
      : `<p class="muted small">No domains were discovered that are not backed up yet.</p>`}
      <label class="field"><span>Manual UUIDs (comma-separated, optional)</span>
        <input type="text" id="a-uuids" class="mono" autocomplete="off"></label>

      <div class="section-head"><span class="sh-title">Backup settings for the added VMs</span>
        <span class="muted small">inherited unless set here</span></div>
      ${settingsFormHtml("a", ctx, { own: {} })}
      <p class="muted small" id="a-rbd-note" hidden>Compress and raw do not apply to Ceph RBD VMs: they stay off for those.</p>
      <div class="form-error" id="a-error"></div>
      <div class="modal-actions">
        <button data-cancel>Cancel</button>
        <button class="primary" data-go>Add selected</button>
      </div>`;
    wirePicker();
    wireSettingsForm(backdrop, "a", ctx, { own: {}, inherited, from, level: "the added VMs" });

    // Engine of a domain, looked up once per uuid; {} = unknown.
    const engines = new Map();  // uuid -> {engine, problem}, or its pending lookup
    const lookup = (d) => {
      if (!engines.has(d.uuid)) {
        engines.set(d.uuid, api(`${base}/domains/${encodeURIComponent(d.uuid)}/engine`)
          .catch(() => ({})).then((e) => { engines.set(d.uuid, e); return e; }));
      }
      return engines.get(d.uuid);
    };
    const boxes = available.map((_, i) => $(`[data-dom="${i}"]`, backdrop));
    const checkedDomains = () => available.filter((_, i) => boxes[i].checked);
    /* Unchecks and disables domains that can't be backed up, showing why, and
     * says so when compress/raw will be left off for a checked Ceph RBD domain. */
    const vetChecked = async () => {
      await Promise.all(checkedDomains().map(lookup));
      if (mine !== seq) return;
      available.forEach((d, i) => {
        const problem = engines.get(d.uuid)?.problem;
        if (!problem) return;
        boxes[i].checked = false;
        boxes[i].disabled = true;
        const warn = $(".form-warning", boxes[i].parentElement);
        warn.textContent = `⚠ ${problem}`;
        warn.hidden = false;
      });
      $("#a-rbd-note", backdrop).hidden =
        !checkedDomains().some((d) => engines.get(d.uuid)?.engine === "rbd");
    };
    boxes.forEach((box) => box.addEventListener("change", vetChecked));

    wireForm(backdrop, async () => {
      const shared = collectSettings(backdrop, "a");
      await vetChecked();
      const manual = $("#a-uuids", backdrop).value.split(",").map((s) => s.trim()).filter(Boolean);
      const picked = [...checkedDomains(), ...manual.map((uuid) => ({ uuid, name: null }))];
      if (!picked.length) throw new Error("check at least one domain or enter a UUID");
      // compress and raw do not apply to a Ceph RBD VM (the API refuses them).
      const { compress, compress_level, raw, ...plain } = shared;
      const batch = await Promise.all(picked.map(async (d) => ({
        uuid: d.uuid, name: d.cloudstack?.name || d.name,
        ...((await lookup(d)).engine === "rbd" ? plain : shared),
      })));
      await api(`${base}/vms`, { method: "POST", body: batch });
      backdrop.remove();
      toast(`${batch.length} VM${batch.length === 1 ? "" : "s"} added to ${target.name}`, "success");
      route();
    });
  }
  renderBody();
}

/* Scheduled backups that have come and gone since the last *good* one (cap 3).
 * `last_backup_at` moves on every terminal job, so age alone can't see a VM
 * failing nightly; anchoring on the last succeeded/skipped run can. No
 * schedule → no cadence to miss → no color. */
function backupStrikes(vm) {
  if (!vm.schedule) return 0;
  if (!vm.last_backup_ok_at) return 3;  // scheduled, never a good backup
  let c;
  try { c = parseCron(vm.schedule); } catch { return 0; }
  const now = Date.now();
  return cronNextFires(c, 3, new Date(vm.last_backup_ok_at))
    .filter((t) => t.getTime() <= now).length;
}
const STRIKE_CLASS = ["", "status-warn", "status-alert", "status-err"];

/* Plain-text explanation of the color; empty when there is nothing to explain. */
function strikeLabel(vm, n) {
  if (!n) return "";
  const since = vm.last_backup_ok_at
    ? `since the last good backup (${fmtTime(vm.last_backup_ok_at)})`
    : "— no successful backup on record";
  return `${n}${n > 2 ? "+" : ""} scheduled backup${n === 1 ? "" : "s"} missed ${since}`;
}

/* Last-backup status cell: outcome pill + when it ended, colored by strikes. */
function lastBackupCell(vm) {
  const job = vm.last;
  if (!job) return `<span class="muted">never</span>`;
  const at = job.ended_at || job.started_at;
  const n = backupStrikes(vm);
  const cls = STRIKE_CLASS[n] || "muted";
  const title = n ? ` title="${esc(strikeLabel(vm, n))}"` : "";
  return `${pill(job.status)} <span class="${cls} small"${title}>${fmtTime(at)}</span>`;
}

/* VM rows for the current scope, normalized to ONE shape so both scopes render
 * through the same table: the config entry (type/schedule/rotation) plus
 * `server`, live `state`, and the last/next backup hints. Per-server reads the
 * active server; all-scope reads every server through the shared fan-out. The
 * only rendered difference is the leading Server column. `clusters` is the
 * uniform [{name, server}] the Add VM picker targets. */
async function loadVms() {
  if (!isAllScope()) {
    const [{ clusters, vms }, orphans, status] = await Promise.all([
      fetchAllVms(),
      api("/orphans").then((d) => d.orphans || []).catch(() => []),
      api("/status").catch(() => null),
    ]);
    const discovered = await discoverByVm([...new Set(vms.map((v) => v.cluster))]);
    const nextRuns = status?.scheduler?.next_runs || {};
    return {
      clusters: clusters.map((c) => ({ name: c.name, server: null })),
      asOf: null,
      vms: vms.map((vm) => ({ ...vm, ...discovered[vm.uuid], next: nextRuns[vm.uuid] })),
      orphans,
    };
  }
  const [cfg, state, orphanResults, sched] = await Promise.all([
    fleet("/inventory").then((d) => d.servers || []),
    fleet("/vms").then((d) => d).catch(() => ({ vms: [], as_of: {} })),
    fleet("/orphans").then((d) => d.servers || []).catch(() => []),
    fleet("/schedules").catch(() => ({})),
  ]);
  const key = (server, uuid) => `${server}\u0000${uuid}`;
  const cached = new Map((state.vms || []).map((v) => [key(v.server_id, v.uuid), v]));
  const nextRuns = new Map(
    (sched.recurring || []).map((r) => [key(r.server_id, r.uuid), r.next_run])
  );
  const vms = cfg.flatMap((r) =>
    (r.clusters || []).flatMap((c) =>
      (c.vms || []).map((vm) => {
        const live = cached.get(key(r.server_id, vm.uuid));
        return {
          ...vm,
          cluster: c.name,
          server: r.server_id,
          hypervisor: live?.hypervisor,
          state: live?.state,
          last: live?.last_backup_at
            ? { status: live.last_backup_status, ended_at: live.last_backup_at }
            : null,
          last_backup_ok_at: live?.last_backup_ok_at,
          next: nextRuns.get(key(r.server_id, vm.uuid)),
        };
      })
    )
  );
  return {
    clusters: cfg.flatMap((r) =>
      (r.clusters || []).map((c) => ({ name: c.name, server: r.server_id }))),
    asOf: state.as_of,
    vms,
    orphans: orphanResults.flatMap((r) =>
      (r.orphans || []).map((o) => ({ server: r.server_id, ...o }))
    ),
  };
}

/* uuid -> {state, hypervisor, last, last_backup_ok_at} per cluster discovery,
 * plus `name` for a CloudStack VM: its name in CloudStack. */
async function discoverByVm(clusterNames) {
  const lists = await Promise.all(
    clusterNames.map((n) =>
      api(`/clusters/${encodeURIComponent(n)}/discover`).catch(() => ({ domains: [] }))
    )
  );
  const map = {};
  for (const dl of lists)
    for (const d of dl.domains || [])
      map[d.uuid] = {
        ...(d.cloudstack ? { name: d.cloudstack.name } : {}),
        state: d.state,
        hypervisor: d.hypervisor,
        last: d.last_backup_status
          ? { status: d.last_backup_status, ended_at: d.last_backup_at }
          : null,
        last_backup_ok_at: d.last_backup_ok_at,
      };
  return map;
}

/* A leading Server cell, present only in all-scope. */
export function srvCell(server) {
  return server ? `<td class="small">${srvChip(server)}</td>` : "";
}
export function srvHead(allScope) {
  return allScope ? "<th>Server</th>" : "";
}

const VM_PAGE = 100;  // rows drawn at once
const vmKey = (vm) => `${vm.server || ""}|${vm.uuid}`;

/* The VMs table. Identical in both scopes bar the Server column; `simple`
 * drops the columns only an operator editing schedules needs. `picked` holds
 * the keys of the selected VMs. */
function vmsTableHtml(vms, simple, allScope, picked) {
  const cols = allScope ? `<col style="width:130px">` : "";
  return `<table class="fixed-cols">
    <colgroup><col style="width:28px">${cols}<col>${simple ? "" : `<col style="width:150px">`}<col style="width:80px"><col style="width:150px">${simple ? "" : `<col style="width:110px">`}<col style="width:180px">${simple ? "" : `<col style="width:150px">`}<col style="width:220px"></colgroup>
    <thead><tr><th><input type="checkbox" id="vm-all" title="select all found"></th>${srvHead(allScope)}<th>VM</th>${simple ? "" : "<th>Cluster</th>"}<th>Type</th><th>Schedule</th>${simple ? "" : "<th>State</th>"}<th>Last backup</th>${simple ? "" : "<th>Next backup</th>"}<th></th></tr></thead>
    <tbody>${vms.map((vm) => `
      <tr class="clickable" onclick="openVm('${escJs(vm.server || "")}','${escJs(vm.uuid)}')">
        <td onclick="event.stopPropagation()"><input type="checkbox" data-pick="${esc(vmKey(vm))}"${picked.has(vmKey(vm)) ? " checked" : ""}></td>
        ${srvCell(vm.server)}
        <td>${simple ? esc(vm.name || vm.uuid) : vmCell(vm.name, vm.uuid)}</td>
        ${simple ? "" : `<td class="small">${esc(vm.cluster || "—")}</td>`}
        <td>${esc(vm.type)}</td>
        <td class="mono small" title="${esc(vm.schedule || "manual")}">${simple ? esc(cronShort(vm.schedule)) : esc(vm.schedule || "manual")}</td>
        ${simple ? "" : `<td class="small">${esc(vm.state || "—")}</td>`}
        <td>${lastBackupCell(vm)}</td>
        ${simple ? "" : `<td class="small">${vm.next ? fmtTime(vm.next) : "—"}</td>`}
        ${vmActionsCell(vm, vm.server)}
      </tr>`).join("")}</tbody></table>`;
}

/* Orphaned backups — same table in both scopes bar the Server column. */
function orphansPanelHtml(orphans, allScope) {
  if (!orphans.length) return "";
  return `
    <h2>Orphaned backups (${orphans.length})</h2>
    <p class="muted small">Backups of VMs that were removed from a server's config — still
    restorable and prunable.</p>
    <div class="panel table-wrap">
      <table>
        <thead><tr>${srvHead(allScope)}<th>VM</th><th>Last cluster</th><th>Deleted</th><th>Chains</th><th>Size</th><th></th></tr></thead>
        <tbody>${orphans.map((o) => `
          <tr class="clickable" onclick="openVm('${escJs(o.server || "")}','${escJs(o.uuid)}')">
            ${srvCell(o.server)}
            <td>${vmCell(o.name, o.uuid)}</td>
            <td>${esc(o.cluster || "—")}</td>
            <td class="small">${fmtTime(o.deleted_at)}</td>
            <td>${o.chains}</td>
            <td>${fmtBytes(o.size_bytes)}</td>
            <td class="row-actions" onclick="event.stopPropagation()">
              <div class="actions">
                <button class="slim" data-perm="restore.run" data-server="${esc(o.server || "")}" data-restore-orphan="${esc(o.uuid)}">Restore</button>
                <button class="slim danger" data-perm="catalog.purge" data-server="${esc(o.server || "")}" data-prune="${esc(o.uuid)}">Prune…</button>
              </div>
            </td>
          </tr>`).join("")}</tbody></table>
    </div>`;
}

/* Open a VM's detail, focusing its owning server first (no-op per-server). */
window.openVm = (server, uuid) => {
  focusServer(server);
  location.hash = `#/vms/${encodeURIComponent(uuid)}`;
};

/* The VMs page: searched, drawn a page at a time, and with a selection that
 * holds across pages and searches, to back up several VMs in one go. */
export async function renderVms() {
  const allScope = isAllScope();
  const { vms, orphans, asOf, clusters } = await loadVms();
  const simple = vmView === "simple";
  const picked = new Set();
  let found = vms;
  let page = 0;
  main.innerHTML = `
    <div class="toolbar"><h1>VMs</h1><span class="spacer"></span>
      ${segmentedHtml("vm-view", simple)}
      <button class="primary" data-perm="inventory.write" id="vm-add"
        ${clusters.length ? "" : `disabled title="add a cluster first"`}>Add VM…</button>
    </div>
    ${scopeContextHtml(asOf)}
    <div class="toolbar">
      <input type="text" id="vm-q" placeholder="Search name, UUID or cluster" autocomplete="off">
      <span class="spacer"></span>
      <span class="muted small" id="vm-count"></span>
      <button class="slim" id="vm-prev">Previous</button>
      <button class="slim" id="vm-next">Next</button>
    </div>
    <div class="toolbar" id="vm-bulk" data-perm="backup.run" hidden>
      <b id="vm-bulk-n"></b>
      <button class="slim primary" data-bulk="backup">Back up…</button>
      <span class="spacer"></span>
      <button class="slim" data-bulk="clear">Clear selection</button>
    </div>
    <div class="panel table-wrap" id="vm-table"></div>
    ${orphansPanelHtml(orphans, allScope)}`;
  const table = $("#vm-table");

  const drawBulk = () => {
    const all = $("#vm-all", table);
    if (all) all.checked = found.length > 0 && found.every((vm) => picked.has(vmKey(vm)));
    const bulk = $("#vm-bulk");
    if (!bulk) return;  // removed: the caller may not run backups
    bulk.hidden = !picked.size;
    $("#vm-bulk-n", bulk).textContent = `${picked.size} selected`;
  };
  const draw = () => {
    const q = $("#vm-q").value.trim().toLowerCase();
    found = q
      ? vms.filter((vm) => `${vm.name || ""} ${vm.uuid} ${vm.cluster || ""}`.toLowerCase().includes(q))
      : vms;
    page = Math.max(0, Math.min(page, Math.ceil(found.length / VM_PAGE) - 1));
    const first = page * VM_PAGE;
    const rows = found.slice(first, first + VM_PAGE);
    table.innerHTML = rows.length
      ? vmsTableHtml(rows, simple, allScope, picked)
      : `<div class="empty">${vms.length ? "no VMs match" : "no VMs configured"}</div>`;
    $("#vm-count").textContent = found.length > VM_PAGE
      ? `${first + 1}–${first + rows.length} of ${found.length}` : `${found.length} VMs`;
    $("#vm-prev").hidden = $("#vm-next").hidden = found.length <= VM_PAGE;
    $("#vm-prev").disabled = page === 0;
    $("#vm-next").disabled = first + VM_PAGE >= found.length;
    wireBackupButtons(table);
    wireVmEditButtons(vms, table);
    wireVmRemoveButtons(vms, table);
    drawBulk();
  };

  $("#vm-q").addEventListener("input", () => { page = 0; draw(); });
  $("#vm-prev").addEventListener("click", () => { page -= 1; draw(); });
  $("#vm-next").addEventListener("click", () => { page += 1; draw(); });
  table.addEventListener("change", (e) => {
    const set = (key) => (e.target.checked ? picked.add(key) : picked.delete(key));
    if (e.target.id === "vm-all") {
      found.forEach((vm) => set(vmKey(vm)));
      draw();
    } else if (e.target.dataset.pick) {
      set(e.target.dataset.pick);
      drawBulk();
    }
  });
  $("#vm-bulk").addEventListener("click", (e) => {
    const k = e.target.dataset.bulk;
    if (k === "clear") { picked.clear(); draw(); }
    if (k === "backup") {
      scheduleDialog({
        targets: vms.filter((vm) => picked.has(vmKey(vm)))
          .map((vm) => ({ server: vm.server || currentServer, uuid: vm.uuid })),
        onDone: () => { picked.clear(); draw(); },
      });
    }
  });
  $("#vm-add")?.addEventListener("click", () =>
    vmAddDialog(clusters[0].name, { clusters }));
  draw();
  wireOrphanButtons(orphans);
  wireViewToggle("#vm-view", vmView, "nc-vm-view", (v) => { setVmView(v); renderVms(); });
}

/* Restore/Prune buttons on orphan rows. A `data-server` tag (all-scope rows)
 * focuses the owning server first, so the dialogs' own api() calls land on it. */
function wireOrphanButtons(orphans, root = main) {
  root.querySelectorAll("[data-restore-orphan]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      focusServer(btn.dataset.server);
      const uuid = btn.dataset.restoreOrphan;
      const [chains, { clusters }] = await Promise.all([
        api(`/backups?uuid=${encodeURIComponent(uuid)}`).then((d) => d.backups || []).catch(() => []),
        fetchAllVms(),  // restore targets come from the owning server's config
      ]);
      restoreDialog(uuid, chains, { orphan: true, clusters });
    });
  });
  root.querySelectorAll("[data-prune]").forEach((btn) => {
    btn.addEventListener("click", () => {
      focusServer(btn.dataset.server);
      const orphan = findOn(orphans, btn.dataset.server, btn.dataset.prune);
      pruneOrphanDialog(btn.dataset.prune, orphan?.name);
    });
  });
  gatePerms(root);  // drop restore/prune buttons the caller can't use (UX only)
}

/* ---------------- VM detail ---------------- */

export async function renderVmDetail(uuid) {
  const { clusters, vms } = await fetchAllVms();
  const vm = vms.find((v) => v.uuid === uuid);
  const [storage, chains, jobs, orphans, backupCfg, row] = await Promise.all([
    api(`/vms/${encodeURIComponent(uuid)}/storage`).catch(() => null),
    api(`/backups?uuid=${encodeURIComponent(uuid)}`).then((d) => d.backups || []).catch(() => []),
    api(`/jobs?uuid=${encodeURIComponent(uuid)}&limit=15`).then((d) => d.jobs || []).catch(() => []),
    vm ? Promise.resolve([]) : api("/orphans").then((d) => d.orphans || []).catch(() => []),
    vm ? api("/config/backup").catch(() => null) : Promise.resolve(null),
    // How the VM comes to be backed up, and where each setting comes from.
    vm ? api(`/clusters/${encodeURIComponent(vm.cluster)}/inventory`)
      .then((d) => d.vms.find((v) => v.uuid === uuid)).catch(() => null) : Promise.resolve(null),
  ]);
  const cluster = clusters.find((c) => c.name === vm?.cluster);
  const orphan = vm ? null : orphans.find((o) => o.uuid === uuid) || null;
  const canRestore = Boolean(vm) || (orphan && chains.length);

  main.innerHTML = `
    <h1><span class="crumb"><a href="#/vms" style="color:inherit">VMs</a> / </span>${esc(vm?.name || orphan?.name || uuid)}
      ${orphan ? `<span class="pill pill-cancelling">orphaned</span>` : ""}</h1>
    <div class="panel">
      <div class="toolbar" style="margin-bottom:0">
        <dl class="kv" style="flex:1">
          <dt>UUID</dt><dd class="mono">${esc(uuid)}</dd>
          <dt>Backup server</dt><dd>${esc(currentServerInfo()?.label || currentServer || "—")}
            ${currentServerInfo()?.url ? `<span class="muted mono small">${esc(currentServerInfo().url)}</span>` : ""}</dd>
          ${orphan ? `
          <dt>Last cluster</dt><dd>${esc(orphan.cluster || "unknown")}</dd>
          <dt>Deleted</dt><dd>${fmtTime(orphan.deleted_at)}</dd>` : `
          <dt>Cluster</dt><dd>${esc(vm?.cluster || "not in config")}</dd>
          <dt>Protection</dt><dd>${esc(protectionText(row)) || "—"}</dd>`}
          <dt>Storage used</dt><dd>${fmtBytes(storage?.used_bytes)}</dd>
          <dt>Last backup</dt><dd id="vm-last-backup" class="muted">—</dd>
          <dt>Last verify</dt><dd id="vm-last-verify" class="muted">—</dd>
          <dt>Success rate</dt><dd id="vm-success" class="muted">—</dd>
          <dt>Compression</dt><dd id="vm-compression" class="muted">—</dd>
          ${orphan ? "" : `<dt>Location</dt><dd id="vm-location" class="muted">unknown — <a href="#" id="locate-link">locate</a></dd>`}
        </dl>
        <div class="actions" style="align-self:flex-start">
          <button class="primary" data-backup="${esc(uuid)}" ${vm ? "" : "disabled"}>Schedule backup</button>
          <button id="restore-btn" ${canRestore ? "" : "disabled"}>Restore…</button>
          <button data-edit-vm="${esc(uuid)}" ${vm ? "" : "disabled"}>Edit…</button>
          ${vm ? `<button class="danger" data-rm-vm="${esc(uuid)}">Remove…</button>` : ""}
          ${orphan ? `<button class="danger" id="prune-btn">Prune all backups…</button>` : ""}
        </div>
      </div>
    </div>

    ${cluster?.hypervisors?.length ? `
    <h2>Connection <span class="muted small">— how ${esc(currentServerInfo()?.label || "the backup server")} reaches this VM's cluster</span></h2>
    <div class="panel">
      <table>
        <thead><tr><th>Hypervisor</th><th>FQDN</th><th>Connection URI</th><th>NBD</th></tr></thead>
        <tbody>${cluster.hypervisors.map((hv) => `<tr>
          <td>${esc(hv.name)}</td>
          ${hvCells(hv)}
        </tr>`).join("")}</tbody>
      </table>
    </div>` : ""}

    ${vm ? `<h2>Backup settings</h2>
    <div class="panel table-wrap">${settingsTableHtml(vm, row, backupCfg)}</div>` : ""}

    <h2>Backups (${chains.length} chain${chains.length === 1 ? "" : "s"})</h2>
    <div class="panel" id="chains-panel">
      ${chains.length ? chains.map((c) => chainRow(uuid, c)).join("") : `<div class="empty">no backups on disk</div>`}
    </div>

    <h2>Trends</h2>
    <div class="panel chart-grid" id="vm-metrics"><div class="empty">loading…</div></div>

    <h2>Jobs</h2>
    <div class="panel">${jobsTable(jobs)}</div>`;

  loadVmCharts(uuid);
  loadVmHealth(uuid, vm?.schedule);
  wireBackupButtons();
  $("#locate-link")?.addEventListener("click", async (e) => {
    e.preventDefault();
    const target = $("#vm-location");
    target.textContent = "locating…";
    try {
      const loc = await api(`/vms/${encodeURIComponent(uuid)}/location`);
      target.innerHTML = `<b>${esc(loc.hypervisor)}</b> · ${esc(loc.name)} · ${esc(loc.state)}`;
      target.classList.remove("muted");
    } catch (err) {
      target.textContent = `locate failed: ${err.message}`;
    }
  });
  $("#restore-btn")?.addEventListener("click", () => {
    if (orphan) {
      restoreDialog(uuid, chains, { orphan: true, clusters });
    } else {
      restoreDialog(uuid, chains, { clusters, defaultCluster: vm.cluster });
    }
  });
  $("#prune-btn")?.addEventListener("click", () => pruneOrphanDialog(uuid, orphan?.name));

  wireVmEditButtons(vms);
  wireVmRemoveButtons(vms);
  main.querySelectorAll("[data-revert]").forEach((btn) =>
    btn.addEventListener("click", () => revertSetting(vm, btn.dataset.revert)));
  gatePerms();

  // chain delete from the summary row (don't toggle the <details>)
  main.querySelectorAll("[data-del-chain]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const node = btn.closest("details.chain");
      deleteChainDialog(uuid, node.dataset.rotation, node.dataset.chain);
    });
  });

  // verify a chain in place (virtnbdrestore -o verify), then follow the job
  main.querySelectorAll("[data-verify-chain]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.preventDefault();
      e.stopPropagation();
      const node = btn.closest("details.chain");
      try {
        const job = await api(`/vms/${encodeURIComponent(uuid)}/verify`, {
          method: "POST",
          body: { rotation: node.dataset.rotation, chain: node.dataset.chain },
        });
        toast(`verify queued (${job.id.slice(0, 8)})`, "success");
        location.hash = `#/jobs/${job.id}`;
      } catch (err) {
        toast(err.message, "error");
      }
    });
  });

  // open a read-only mount of a chain to browse/download files
  main.querySelectorAll("[data-browse-chain]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const node = btn.closest("details.chain");
      mountDialog(uuid, node.dataset.rotation, node.dataset.chain);
    });
  });

  // expandable chain details + delete
  main.querySelectorAll("details.chain").forEach((node) => {
    node.addEventListener("toggle", async () => {
      const body = $(".chain-body", node);
      if (!node.open || body.dataset.loaded) return;
      body.dataset.loaded = "1";
      try {
        const detail = await api(`/vms/${encodeURIComponent(uuid)}/backups/${encodeURIComponent(node.dataset.rotation)}/${encodeURIComponent(node.dataset.chain)}`);
        body.innerHTML = `
          <table class="small"><thead><tr><th>File</th><th>Size</th></tr></thead>
          <tbody>${detail.files.map((f) => `<tr><td class="mono">${esc(f.name)}</td><td>${fmtBytes(f.size_bytes)}</td></tr>`).join("")}</tbody></table>
          ${detail.dump ? `<h2 class="muted small">${detail.engine === "rbd" ? "rbd diff records" : "virtnbdrestore dump"}</h2><pre class="json">${esc(JSON.stringify(detail.dump, null, 2))}</pre>` : ""}
          <button class="slim danger" style="margin-top:8px" data-del>Delete chain…</button>`;
        $("[data-del]", body).onclick = () => deleteChainDialog(uuid, node.dataset.rotation, node.dataset.chain);
      } catch (err) {
        body.innerHTML = `<span class="muted">${esc(err.message)}</span>`;
      }
    });
  });
}

function chainRow(uuid, chain) {
  return `<details class="chain" data-rotation="${esc(chain.rotation)}" data-chain="${esc(chain.chain)}">
    <summary>
      <span class="mono">${esc(chain.rotation)} / <b>${esc(chain.chain)}</b></span>
      ${chain.engine === "rbd" ? `<span class="pill pill-neutral" title="Ceph RBD backup">rbd</span>` : ""}
      <span class="muted small">${chain.points} point${chain.points === 1 ? "" : "s"}</span>
      <span class="muted small">${fmtBytes(chain.size_bytes)}</span>
      <span class="muted small">modified ${fmtTime(chain.modified)}</span>
      <span style="flex:1"></span>
      <button class="slim" data-browse-chain>Browse files…</button>
      <button class="slim" data-verify-chain>Verify</button>
      <button class="slim danger" data-del-chain>Delete…</button>
    </summary>
    <div class="chain-body"><span class="muted small">loading…</span></div>
  </details>`;
}

/* Open a read-only mount of a chain: pick a disk (if several) and a restore
 * point, then map it and jump to the file browser. Reuses the chain-detail
 * endpoint (which already returns disks + restore_points). */
async function mountDialog(uuid, rotation, chain) {
  let detail;
  try {
    detail = await api(`/vms/${encodeURIComponent(uuid)}/backups/${encodeURIComponent(rotation)}/${encodeURIComponent(chain)}`);
  } catch (err) {
    return toast(err.message, "error");
  }
  const disks = detail.disks || [];
  const points = detail.restore_points || [];
  const pointTimes = detail.restore_point_times || {};
  const backdrop = openModal("Browse backup files", `
    <p>Mount <b class="mono">${esc(rotation)}/${esc(chain)}</b> read-only to browse and download files.</p>
    ${disks.length > 1 ? `<label class="field"><span>Disk</span>
      <select id="mount-disk">${disks.map((d) => `<option value="${esc(d)}">${esc(d)}</option>`).join("")}</select></label>` : ""}
    <label class="field"><span>Restore point</span>
      <select id="mount-point">${restorePointOptions(points, pointTimes)}</select></label>
    <div class="form-error" id="mount-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Open mount</button>
    </div>`);
  wireForm(backdrop, async () => {
    const go = $("[data-go]", backdrop);
    go.disabled = true;
    go.textContent = "Mapping…";
    try {
      const m = await api("/mounts", {
        method: "POST",
        body: {
          uuid, rotation, chain,
          point: $("#mount-point", backdrop).value || null,
          disk: disks.length > 1 ? $("#mount-disk", backdrop).value : null,
        },
      });
      backdrop.remove();
      location.hash = `#/jobs/${encodeURIComponent(m.id)}`;
    } catch (err) {
      go.disabled = false;
      go.textContent = "Open mount";
      throw err;  // → #mount-error via wireForm
    }
  });
}

/* A mount rendered as a job: the standard job layout (status / commands /
 * output) plus a special "ready" section — the read-only file browser — shown
 * while the mount is mapped. Reached via #/jobs/{id} like any job. A mount is a
 * first-class job row now, so a finished/failed/interrupted one still replays
 * its persisted commands + log here even after its live session is gone (after
 * an idle reap or a service restart). `job` is the /jobs/{id} record. */
export async function renderMountJob(job) {
  const uuid = job.uuid;
  const mountId = job.id;
  await loadVmNames();  // so a deep-linked mount can still show the VM name
  const vmName = vmNames[uuid] || uuid;

  // The in-memory mount session, if it's still around, drives live output +
  // browsing + close; once it's gone we fall back to the persisted job record
  // and on-disk log (streamed via the generic /jobs replay), so nothing 404s.
  const live = await api(`/mounts/${encodeURIComponent(mountId)}`).catch(() => null);
  const sessionAlive = Boolean(live);
  let status = live?.status || job.status;
  const isLiveStatus = (s) => s === "mapping" || s === "ready";

  main.innerHTML = `
    <h1><span class="crumb"><a href="#/jobs" style="color:inherit">Jobs</a> / </span><span class="mono">${esc(mountId.slice(0, 8))}</span></h1>
    <div class="panel">
      <div class="toolbar" style="margin-bottom:0">
        <dl class="kv" style="flex:1" id="job-kv"></dl>
        <div class="actions" style="align-self:flex-start">
          <button class="danger" id="close-mount">Close mount</button>
        </div>
      </div>
    </div>
    <div id="mount-files"></div>
    <h2>Executed commands</h2>
    <div class="log" id="mount-commands"></div>
    <h2>Output ${sessionAlive && isLiveStatus(status) ? '<span class="pill pill-running">live</span>' : ""}
      <span class="muted small">— virtnbdmap / mount</span></h2>
    <div class="log" id="mount-log"></div>`;

  const kv = $("#job-kv");
  function renderKv() {
    const err = live?.error || job.error;
    kv.innerHTML = `
      <dt>Status</dt><dd>${pill(status)}${err ? ` <span class="small" style="color:var(--err)">${esc(err)}</span>` : ""}</dd>
      <dt>Kind / level</dt><dd>mount · ${esc(job.level || "—")}</dd>
      <dt>VM</dt><dd><a href="#/vms/${esc(uuid)}" class="mono">${esc(vmName)}</a></dd>
      ${live ? `<dt>Chain</dt><dd class="mono">${esc(live.rotation)}/${esc(live.chain)}</dd>` : ""}
      ${live ? `<dt>Device</dt><dd class="mono" id="mount-device">${esc(live.device)}</dd>` : ""}
      <dt>Created</dt><dd>${fmtTime(job.created_at)}</dd>
      <dt>Started / ended</dt><dd>${fmtTime(job.started_at)} → ${fmtTime(job.ended_at)} (${elapsedHtml(job.started_at, job.ended_at)})</dd>`;
  }
  const closeBtn = $("#close-mount");
  const refreshCloseBtn = () => {
    // Closing (tearing down the device) only makes sense while the session is
    // live; a finished/interrupted mount has nothing to close.
    closeBtn.disabled = !(sessionAlive && isLiveStatus(status));
  };
  renderKv();
  refreshCloseBtn();

  const cmdNode = $("#mount-commands");
  const addCommand = (c) => {
    const d = document.createElement("div"); d.className = "cmd";
    d.textContent = `[${c.phase}] ${(c.argv || []).join(" ")}`;
    cmdNode.appendChild(d);
  };

  const { appendLine, showProgress } = logView($("#mount-log"));

  const dlBase = `${serverBase()}/api/v1/mounts/${encodeURIComponent(mountId)}/download`;

  // The file browser is a lazy-loaded checkbox tree. Folders expand in place
  // (children fetched on first open via /ls); files and folders can be checked,
  // and "Download selected" fetches the checked set as one .tar.gz (a single
  // checked file streams as-is). Checking a folder selects its whole subtree —
  // the server recurses — so the download set is the top-most checked nodes.
  function showFiles() {
    if ($("#file-tree")) return;  // already rendered
    $("#mount-files").innerHTML = `
      <div class="toolbar" style="margin-bottom:8px">
        <h2>Files</h2>
        <span class="spacer"></span>
        <span class="muted small" id="sel-count">nothing selected</span>
        <button class="slim primary" id="dl-selected" disabled>Download selected</button>
      </div>
      <div class="panel"><ul class="file-tree" id="file-tree"><li class="muted small">loading…</li></ul></div>`;

    const treeEl = $("#file-tree");
    const countEl = $("#sel-count");
    const dlBtn = $("#dl-selected");
    const roots = [];  // top-level nodes (the mounted filesystems)

    const lsUrl = (path) =>
      `/mounts/${encodeURIComponent(mountId)}/ls?path=${encodeURIComponent(path)}`;

    // A node counts toward the download set when it's fully checked and no
    // ancestor is. Folders download recursively, so an unexpanded checked folder
    // still covers everything beneath it — the set is the top-most checked nodes.
    const selectedPaths = () => {
      const out = [];
      const walk = (nodes) => {
        for (const n of nodes) {
          if (n.checked && !n.indeterminate) { out.push(n.path); continue; }
          if (n.children) walk(n.children);
        }
      };
      walk(roots);
      return out;
    };
    const refreshSelection = () => {
      const paths = selectedPaths();
      countEl.textContent = paths.length
        ? `${paths.length} item${paths.length === 1 ? "" : "s"} selected`
        : "nothing selected";
      dlBtn.disabled = paths.length === 0;
    };

    dlBtn.onclick = () => {
      const paths = selectedPaths();
      if (!paths.length) return;
      const qs = paths.map((p) => `path=${encodeURIComponent(p)}`).join("&");
      // Trigger the browser download (server sets the attachment filename).
      const a = document.createElement("a");
      a.href = `${dlBase}?${qs}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
    };

    const applyCb = (n) => {
      if (!n.cb) return;
      n.cb.checked = n.checked;
      n.cb.indeterminate = n.indeterminate;
    };
    const setSubtree = (n, val) => {
      n.checked = val; n.indeterminate = false; applyCb(n);
      if (n.children) for (const c of n.children) setSubtree(c, val);
    };
    const refreshAncestors = (n) => {
      let p = n.parent;
      while (p) {
        const kids = p.children || [];
        const all = kids.length > 0 && kids.every((c) => c.checked && !c.indeterminate);
        const none = kids.every((c) => !c.checked && !c.indeterminate);
        p.checked = all;
        p.indeterminate = !all && !none;
        applyCb(p);
        p = p.parent;
      }
    };
    const toggle = (n, val) => {
      setSubtree(n, val);
      refreshAncestors(n);
      refreshSelection();
    };

    const mkNode = (e, parent) => ({
      name: e.name, type: e.type, size: e.size, modified: e.modified,
      path: parent ? `${parent.path}/${e.name}` : e.name,
      checked: parent ? parent.checked : false, indeterminate: false,
      loaded: false, children: null, parent, cb: null,
    });

    async function loadChildren(node) {
      const data = await api(lsUrl(node.path));
      node.children = data.entries.map((e) => mkNode(e, node));
      node.loaded = true;
    }

    const renderInto = (ul, nodes) => {
      ul.innerHTML = "";
      for (const n of nodes) ul.appendChild(renderNode(n));
    };

    function renderNode(n) {
      const li = document.createElement("li");
      li.className = "tree-node";
      const row = document.createElement("div");
      row.className = "tree-row";

      const caret = document.createElement("span");
      caret.className = "tree-caret";
      caret.textContent = n.type === "dir" ? "▸" : "";

      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.className = "tree-cb";
      cb.disabled = n.type === "other";
      cb.checked = n.checked;
      cb.indeterminate = n.indeterminate;
      n.cb = cb;
      cb.addEventListener("change", () => toggle(n, cb.checked));

      const icon = n.type === "dir" ? "📁" : n.type === "file" ? "📄" : "🔗";
      const label = document.createElement("span");
      label.className = "tree-label" + (n.type === "dir" ? " clickable" : "");
      label.innerHTML = `${icon} ${esc(n.name)}` +
        (n.type === "file" && n.size != null
          ? ` <span class="muted small">${esc(fmtBytes(n.size))}</span>` : "");

      const childrenUl = document.createElement("ul");
      childrenUl.className = "tree-children";
      childrenUl.hidden = true;

      const expand = async () => {
        if (n.type !== "dir") return;
        n.expanded = !n.expanded;
        caret.textContent = n.expanded ? "▾" : "▸";
        childrenUl.hidden = !n.expanded;
        if (n.expanded && !n.loaded) {
          childrenUl.innerHTML = `<li class="muted small">loading…</li>`;
          try {
            await loadChildren(n);
            renderInto(childrenUl, n.children);
          } catch (err) {
            childrenUl.innerHTML = `<li class="empty">${esc(err.message)}</li>`;
          }
        }
      };
      caret.addEventListener("click", expand);
      if (n.type === "dir") label.addEventListener("click", expand);

      row.append(caret, cb, label);
      li.append(row, childrenUl);
      return li;
    }

    // Root entries = the mounted filesystems (ls of "").
    (async () => {
      try {
        const data = await api(lsUrl(""));
        for (const e of data.entries) roots.push(mkNode(e, null));
        if (!roots.length) { treeEl.innerHTML = `<li class="empty">no browsable files</li>`; return; }
        renderInto(treeEl, roots);
      } catch (err) {
        treeEl.innerHTML = `<li class="empty">${esc(err.message)}</li>`;
      }
    })();
  }

  async function showError() {
    if ($("#mount-error")) return;
    $("#mount-files").innerHTML = `<h2>Error</h2>
      <div class="log"><pre id="mount-error" style="color:var(--err); white-space:pre-wrap; margin:0"></pre></div>`;
    const fresh = await api(`/mounts/${encodeURIComponent(mountId)}`).catch(() => null);
    if (fresh?.device && $("#mount-device")) $("#mount-device").textContent = fresh.device;
    $("#mount-error").textContent = fresh?.error || live?.error || job.error || "mount failed";
  }

  closeBtn.onclick = async () => {
    if (!confirm("Close this mount? Any in-progress downloads will be interrupted.")) return;
    try {
      await api(`/mounts/${encodeURIComponent(mountId)}`, { method: "DELETE" });
      toast("mount closed", "success");
      route();  // re-render as a finished job: status "closed" + its persisted log
    } catch (err) {
      toast(err.message, "error");
    }
  };

  // Live mounts stream from the mount session (command/line/progress + terminal
  // status); once the session is gone we replay the persisted commands + log via
  // the same /jobs stream every finished job uses. The event shape is identical.
  const streamUrl = sessionAlive
    ? `${serverBase()}/api/v1/mounts/${encodeURIComponent(mountId)}/stream`
    : `${serverBase()}/api/v1/jobs/${encodeURIComponent(mountId)}/stream`;
  const source = new EventSource(streamUrl);
  onCleanup(() => source.close());
  source.onmessage = (msg) => {
    let ev; try { ev = JSON.parse(msg.data); } catch { return; }
    if (ev.type === "line") appendLine(ev.data);
    else if (ev.type === "progress") showProgress(ev.data);
    else if (ev.type === "command") addCommand(ev.data);
    else if (ev.type === "status") {
      status = ev.data;
      renderKv();
      refreshCloseBtn();
      if (ev.data === "ready" && sessionAlive) showFiles();
      else if (ev.data === "failed" || ev.data === "interrupted") showError();
    }
  };
  source.onerror = () => source.close();  // don't auto-reconnect (would re-replay)
}

function deleteChainDialog(uuid, rotation, chain) {
  const backdrop = openModal("Delete backup chain", `
    <p>Delete chain <b class="mono">${esc(rotation)}/${esc(chain)}</b> of
    <span class="mono">${esc(uuid)}</span> — a full backup and all its increments.</p>
    <p class="muted small">The server refuses deletion unless it is forced
    (and always refuses while a job is running for this VM).</p>
    <label class="check"><input type="checkbox" id="force-delete"> force deletion</label>
    <div class="form-error" id="del-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go>Delete chain</button>
    </div>`);
  wireForm(backdrop, async () => {
    const force = $("#force-delete", backdrop).checked;
    await api(`/vms/${encodeURIComponent(uuid)}/backups/${encodeURIComponent(rotation)}/${encodeURIComponent(chain)}?force=${force}`, { method: "DELETE" });
    backdrop.remove();
    toast(`chain ${rotation}/${chain} deleted`, "success");
    route();
  });
}

/* Remove a VM's entry from config. Unless a rule or its cluster's default
 * still backs the VM up, the server trims its backups to the newest chain,
 * which stays on disk as an orphan. */
export async function vmRemoveDialog(vm) {
  const base = `/clusters/${encodeURIComponent(vm.cluster)}`;
  // No entry of its own: a rule or the default backs it up, so exclude it.
  const listed = await api(`${base}/vms/${encodeURIComponent(vm.uuid)}`).then(() => true, () => false);
  if (!listed) return excludeDialog(base, [vm]);
  const backdrop = openModal(`Remove VM ${vm.name || vm.uuid.slice(0, 8)}`, `
    <p>Remove <b>${esc(vm.name || vm.uuid)}</b> from cluster <b>${esc(vm.cluster)}</b>?</p>
    <p class="muted small">This removes the VM's own entry and the settings it sets. If a rule
    or the cluster's default still backs the VM up, it carries on with inherited settings and its
    backups are kept. Otherwise its backups are trimmed to the <b>newest chain</b>, which stays on
    disk as an <i>orphaned backup</i> — still visible, restorable and prunable later — and all
    older chains are deleted now. Refused while a job is running for this VM.</p>
    <div class="form-error" id="vr-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go>Remove VM</button>
    </div>`);
  wireForm(backdrop, async () => {
    await api(`${base}/vms/${encodeURIComponent(vm.uuid)}`, { method: "DELETE" });
    backdrop.remove();
    toast(`VM ${vm.name || vm.uuid.slice(0, 8)} removed`, "success");
    route();
  });
}

function wireVmRemoveButtons(vms, root = main) {
  root.querySelectorAll("[data-rm-vm]").forEach((btn) => {
    btn.addEventListener("click", () => {
      focusServer(btn.dataset.server);
      const vm = findOn(vms, btn.dataset.server, btn.dataset.rmVm);
      if (vm) vmRemoveDialog(vm);
    });
  });
}

/* Prune an orphan: delete ALL of its backups incl. the {uuid} dir. Typed
 * confirmation (first 8 uuid chars) since this is irreversible. */
function pruneOrphanDialog(uuid, name) {
  const confirmation = uuid.slice(0, 8);
  const backdrop = openModal(`Prune all backups of ${name || confirmation}`, `
    <p>This permanently deletes <b>every backup</b> of
    <b>${esc(name || uuid)}</b> <span class="mono small">(${esc(uuid)})</span> —
    the orphan disappears entirely. There is no undo.</p>
    <label class="field"><span>Type <b class="mono">${esc(confirmation)}</b> to confirm</span>
      <input type="text" id="prune-confirm" class="mono" autocomplete="off"></label>
    <div class="form-error" id="prune-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go disabled>Prune everything</button>
    </div>`);
  wireTypedConfirm(backdrop, "#prune-confirm", confirmation);
  wireForm(backdrop, async () => {
    await api(`/vms/${encodeURIComponent(uuid)}/backups?force=true`, { method: "DELETE" });
    backdrop.remove();
    toast(`orphan ${name || confirmation} pruned`, "success");
    location.hash = "#/vms";
    route();
  });
}

/* opts: { clusters (all clusters, for the target selectors), defaultCluster
 * (preselected cluster name), orphan (VM not in config → a cluster must be
 * chosen explicitly) }. */
function restoreDialog(uuid, chains, opts = {}) {
  // Cluster + hypervisor are both selectable so a VM can be restored onto a
  // different cluster than its own. Default = the VM's current cluster (a
  // placeholder for orphans, which have none). "auto" (resolve the current
  // owner via discovery) is only offered on the VM's own cluster; on any other
  // cluster the VM isn't defined, so a hypervisor must be picked explicitly.
  const clusters = opts.clusters || [];
  const hypervisorsOf = (name) =>
    clusters.find((c) => c.name === name)?.hypervisors || [];
  const autoAllowed = (name) => Boolean(name) && name === opts.defaultCluster;
  const clusterOptions = (opts.orphan
    ? `<option value="">— choose a cluster —</option>` : "")
    + clusters.map((c) =>
      `<option value="${esc(c.name)}"${c.name === opts.defaultCluster ? " selected" : ""}>${esc(c.name)}</option>`
    ).join("");
  // A CloudStack zone's VMs are CloudStack's: a restore hands the disks to it
  // instead of defining a domain. Replacing disks is for the VM's own zone.
  const isZone = (name) => Boolean(clusters.find((c) => c.name === name)?.cloudstack);
  const modeOptionsFor = (clusterName) => (isZone(clusterName)
    ? `<option value="volumes">CloudStack volumes (disks imported, not attached)</option>
       <option value="replace"${autoAllowed(clusterName) ? "" : " disabled"}>replace the VM's disks (VM stopped; its own disks stay as volumes)</option>
       <option value="new_vm">new CloudStack VM (like the original, not started)</option>
       <option value="files_only">disks only (not imported into CloudStack)</option>`
    : `<option value="define">define (restore + define as new domain)</option>
       <option value="files_only">disks only (VM not defined)</option>`);
  const targetOptionsFor = (clusterName) =>
    (autoAllowed(clusterName)
      ? `<option value="">auto (current owner)</option>`
      : `<option value="">— choose a hypervisor —</option>`)
    + hypervisorsOf(clusterName).map((hv) =>
      `<option value="${esc(hv.name)}">${esc(hv.name)}</option>`).join("");
  const backdrop = openModal(opts.orphan ? "Restore orphaned VM" : "Restore VM", `
    ${opts.orphan ? `<p class="muted small">This VM is no longer in the config; pick the
      cluster and hypervisor to restore onto explicitly.</p>` : ""}
    <label class="field"><span>Restore from</span>
      <select id="r-chain">
        <option value="">latest chain</option>
        ${chains.map((c) => `<option value="${esc(c.rotation)}|${esc(c.chain)}">${esc(c.rotation)} / ${esc(c.chain)}</option>`).join("")}
      </select>
    </label>
    <label class="field" id="r-until-field"><span>Restore up to (point in time)</span>
      <select id="r-until"></select>
    </label>
    <label class="field"><span>Target cluster${opts.orphan ? " (required)" : ""}</span>
      <select id="r-cluster">${clusterOptions}</select>
    </label>
    <label class="field"><span>Target hypervisor</span>
      <select id="r-target">${targetOptionsFor(opts.orphan ? "" : opts.defaultCluster)}</select>
    </label>
    <label class="field"><span id="r-pool-label"></span>
      <select id="r-pool"></select>
    </label>
    <label class="field"><span>Mode</span>
      <select id="r-mode">${modeOptionsFor(opts.orphan ? "" : opts.defaultCluster)}</select>
    </label>
    <label class="check" id="r-redefine-row"><input type="checkbox" class="toggle" id="r-redefine"> redefine over the original domain name</label>
    <div class="field" id="r-disks-field">
      <span>Disks to restore (none checked = all)</span>
      <div id="r-disks" class="domain-list"></div>
    </div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Start restore</button>
    </div>`);
  // Point-in-time: populate the "restore up to" list from the selected chain's
  // restore points (newest-first list → "latest chain" is chains[0]). Hidden
  // for single-backup chains (no intermediate point to choose).
  const chainByKey = new Map(chains.map((c) => [`${c.rotation}|${c.chain}`, c]));
  const selectedChain = () => {
    const v = $("#r-chain", backdrop).value;
    return v ? chainByKey.get(v) : chains[0];
  };
  const populateUntil = () => {
    const chain = selectedChain();
    const points = chain?.restore_points || [];
    $("#r-until", backdrop).innerHTML = restorePointOptions(
      points,
      chain?.restore_point_times,
    );
    $("#r-until-field", backdrop).style.display = points.length ? "" : "none";
  };
  populateUntil();
  // Per-disk restore: a multi-select of the selected chain's disks, shown for
  // the modes that take a subset (a defined or new VM gets every disk).
  const perDisk = () => ["files_only", "volumes", "replace"].includes($("#r-mode", backdrop).value);
  const populateDisks = () => {
    const filesOnly = perDisk();
    const disks = selectedChain()?.disks || [];
    $("#r-redefine-row", backdrop).style.display =
      $("#r-mode", backdrop).value === "define" ? "" : "none";
    $("#r-disks", backdrop).innerHTML = disks.map((d) =>
      `<label class="check"><input type="checkbox" data-disk="${esc(d)}" checked> <span class="mono">${esc(d)}</span></label>`
    ).join("");
    $("#r-disks-field", backdrop).style.display = filesOnly && disks.length ? "" : "none";
  };
  populateDisks();
  $("#r-mode", backdrop).addEventListener("change", populateDisks);
  $("#r-chain", backdrop).addEventListener("change", () => {
    populateUntil(); populateDisks(); vetHosts(); loadPools();
  });
  // Rebuild the hypervisor list from the chosen cluster whenever it changes.
  const clusterSel = $("#r-cluster", backdrop);
  const targetSel = $("#r-target", backdrop);
  clusterSel.addEventListener("change", () => {
    targetSel.innerHTML = targetOptionsFor(clusterSel.value);
    $("#r-mode", backdrop).innerHTML = modeOptionsFor(clusterSel.value);
    populateDisks();
    vetHosts();
    loadPools();
  });
  // Storage pools live on the target hypervisor and their kind follows the
  // chain's engine, so (re)load them whenever the chain, cluster or hypervisor
  // changes. A Ceph RBD chain restores into a libvirt rbd pool — by default each
  // disk's original one; any other chain needs one of the host's file pools.
  const isRbd = () => selectedChain()?.engine === "rbd";
  const poolSel = $("#r-pool", backdrop);
  const hostPools = new Map();  // "cluster|host|kind" -> its pools, asked once
  const poolsOf = (clusterName, host, kind) => {
    const key = `${clusterName}|${host}|${kind}`;
    if (!hostPools.has(key)) {
      hostPools.set(key, api(
        `/clusters/${encodeURIComponent(clusterName)}/hypervisors/${encodeURIComponent(host)}/pools?kind=${kind}`,
      ).then((r) => r.pools || [], (err) => { hostPools.delete(key); throw err; }));
    }
    return hostPools.get(key);
  };
  /* A hypervisor is a target only with an active pool of the chain's kind
   * (the API refuses the others): those are greyed out, with the reason. */
  let hostVet = 0;  // drops a verdict superseded by a newer selection
  const vetHosts = () => {
    const mine = ++hostVet;
    const clusterName = clusterSel.value;
    const kind = isRbd() ? "rbd" : "file";
    [...targetSel.options].filter((o) => o.value).forEach(async (o) => {
      let why = "";
      try {
        const pools = await poolsOf(clusterName, o.value, kind);
        if (!pools.some((p) => p.active)) why = kind === "rbd" ? "no Ceph RBD pool" : "no storage pool";
      } catch {
        why = "pools not readable";
      }
      if (mine !== hostVet) return;
      o.disabled = Boolean(why);
      o.textContent = why ? `${o.value} — ${why}` : o.value;
      if (why && o.selected) { targetSel.value = ""; loadPools(); }
    });
  };
  let poolLoad = 0;  // drops a list superseded by a newer selection
  const loadPools = async () => {
    const mine = ++poolLoad;
    const rbd = isRbd();
    const clusterName = clusterSel.value;
    const target = targetSel.value;
    $("#r-pool-label", backdrop).textContent = rbd
      ? "Storage pool (images restore as <image>-restored-<time> in that pool)"
      : `Storage pool (images restore into <pool>/${uuid.slice(0, 8)}…)`;
    const original = rbd ? `<option value="">original pool (default)</option>` : "";
    const note = (text) =>
      `${original}<option value=""${rbd ? " disabled" : ""}>${esc(text)}</option>`;
    if (!clusterName) {
      poolSel.innerHTML = note("— choose a cluster first —");
      return;
    }
    if (!autoAllowed(clusterName) && !target) {
      poolSel.innerHTML = note("— choose a hypervisor first —");
      return;
    }
    poolSel.innerHTML = note("loading pools…");
    let html;
    try {
      // Pools live on a specific host. For the "auto (current owner)" case,
      // resolve the owning hypervisor (falling back to the cluster's first
      // host), so we can query that host's pools directly. CloudStack names a
      // zone VM's host; any other is found by discovery.
      let host = target;
      if (!host) {
        const base = `/clusters/${encodeURIComponent(clusterName)}`;
        const zone = clusters.find((c) => c.name === clusterName)?.cloudstack;
        try {
          host = zone
            ? (await api(`${base}/inventory`)).vms.find((v) => v.uuid === uuid)?.hypervisor
            : (await api(`/vms/${encodeURIComponent(uuid)}/location`)).hypervisor;
        } catch { /* the first host */ }
        const hvs = hypervisorsOf(clusterName);
        if (!hvs.some((hv) => hv.name === host)) host = hvs.length ? hvs[0].name : "";
      }
      if (!host) {
        html = note("no hypervisor to query");
      } else {
        const pools = await poolsOf(clusterName, host, rbd ? "rbd" : "file");
        // The default needs the chain's own Ceph pools on this host (the API
        // refuses it otherwise): without them a pool has to be chosen.
        const missing = (selectedChain()?.ceph_pools || [])
          .filter((ceph) => !pools.some((p) => p.active && p.path === ceph));
        const first = missing.length
          ? `<option value="" disabled selected>original pool (${esc(missing.join(", "))}) not available — choose one</option>`
          : original;
        html = pools.some((p) => p.active)
          ? first + pools.map((p) => {
            const label = `${esc(p.title || p.name)} · ${esc(p.path)} · ${fmtBytes(p.available_bytes)} free`
              + (p.active ? "" : " (inactive)");
            return `<option value="${esc(p.name)}"${p.active ? "" : " disabled"}>${label}</option>`;
          }).join("")
          : `<option value="" disabled>no eligible pools on this hypervisor</option>`;
      }
    } catch (err) {
      html = note(`could not load pools: ${err.message}`);
    }
    if (mine === poolLoad) poolSel.innerHTML = html;
  };
  vetHosts();
  loadPools();
  targetSel.addEventListener("change", loadPools);
  wireForm(backdrop, async () => {  // no .form-error here: errors surface as toasts
    const clusterName = clusterSel.value;
    if (!clusterName) throw new Error("pick a target cluster");
    if (!autoAllowed(clusterName) && !targetSel.value) throw new Error("pick a target hypervisor");
    const pool = poolSel.value;
    // A disabled choice is a note, not a pool. Else only RBD has a default.
    const chosen = poolSel.selectedOptions[0];
    if (!chosen || chosen.disabled || (!pool && !isRbd())) throw new Error("pick a storage pool");
    const [rotation, chain] = ($("#r-chain", backdrop).value || "|").split("|");
    const body = { mode: $("#r-mode", backdrop).value };
    if (body.mode === "define") body.redefine = $("#r-redefine", backdrop).checked;
    if (pool) body.pool = pool;
    if (rotation) { body.rotation = rotation; body.chain = chain; }
    const until = $("#r-until", backdrop).value;
    if (until) body.until = until;
    if (perDisk()) {
      const boxes = [...backdrop.querySelectorAll("#r-disks [data-disk]")];
      const checked = boxes.filter((b) => b.checked).map((b) => b.dataset.disk);
      if (boxes.length && !checked.length) throw new Error("select at least one disk (or switch mode)");
      // A strict subset → send it; all (or none available) → omit = all disks.
      if (checked.length && checked.length < boxes.length) body.disks = checked;
    }
    body.target_cluster = clusterName;
    const target = targetSel.value;
    if (target) body.target_hypervisor = target;
    const job = await api(`/vms/${encodeURIComponent(uuid)}/restore`, { method: "POST", body });
    backdrop.remove();
    toast(`restore queued (${job.id.slice(0, 8)})`, "success");
    location.hash = `#/jobs/${job.id}`;
  });
}

/* ---------------- metrics chart loaders ---------------- */
/* Each fills a placeholder after its page renders; a metrics failure (or metrics
 * disabled → 503) just leaves an empty note, never breaking the page. */

function loadVmCharts(uuid) {
  const el = document.getElementById("vm-metrics");
  if (!el) return;
  el.innerHTML = "";
  // backup summaries only (exclude verify rows) for the per-backup charts.
  const backupsUrl = (since) =>
    `/metrics/backups?uuid=${encodeURIComponent(uuid)}&kind=backup${sinceQ(since, "&")}`;

  // Time-series: storage + throughput.
  ncChart(el, async (since) => {
    const d = await cachedApi(`/metrics/repositories/vms?uuid=${encodeURIComponent(uuid)}${sinceQ(since, "&")}`);
    return [{ label: "used", points: (d.samples || []).map((s) => ({ x: Date.parse(s.ts), y: s.used_bytes })) }];
  }, {
    title: "Storage over time", defaultRange: 604800, fmtY: fmtBytes, connectGaps: true,
    live: true, kind: "repository"
  });
  ncChart(el, async (since) => {
    const d = await cachedApi(backupsUrl(since));
    return [{ label: "avg write", points: (d.samples || []).map((s) => ({ x: Date.parse(s.ts), y: s.avg_disk_write_bps || 0 })) }];
  }, {
    titleHtml: `Disk throughput <span class="muted small">(avg write / backup)</span>`,
    defaultRange: 604800, fmtY: fmtRate, zeroFill: true, live: true, kind: "summary"
  });
  ncChart(el, async (since) => {
    const d = await cachedApi(backupsUrl(since));
    return [{ label: "avg net", points: (d.samples || []).map((s) => ({ x: Date.parse(s.ts), y: s.avg_net_bps || 0 })) }];
  }, {
    titleHtml: `Network throughput <span class="muted small">(avg / backup)</span>`,
    defaultRange: 604800, fmtY: fmtRate, zeroFill: true, live: true, kind: "summary"
  });

  // Per-backup bars (one bar per backup, newest right).
  ncChart(el, async (since) => {
    const d = await cachedApi(`/metrics/repositories/vms?uuid=${encodeURIComponent(uuid)}${sinceQ(since, "&")}`);
    // Usage samples are recorded whenever used_bytes changes (several times
    // during one backup); keep a bar only when the charted counts change.
    const rows = [];
    for (const s of d.samples || []) {
      if (s.points == null && s.chains == null) continue;
      const prev = rows[rows.length - 1];
      if (prev && prev.points === s.points && prev.chains === s.chains) continue;
      rows.push(s);
    }
    return {
      categories: rows.map((s) => ({ label: backupBarLabel(s.ts) })),
      series: [
        { label: "restore points", data: rows.map((s) => s.points ?? null) },
        { label: "chains", color: C_TERRA, data: rows.map((s) => s.chains ?? null) },
      ],
    };
  }, {
    type: "groupedBar", title: "Restore points & chains", defaultRange: 2592000,
    fmtY: (v) => String(Math.round(v)), live: true, kind: "repository"
  });
  ncChart(el, async (since) => {
    const d = await cachedApi(backupsUrl(since));
    const rows = (d.samples || []).filter((s) => s.duration_seconds != null);
    return {
      categories: rows.map((s) => ({ label: backupBarLabel(s.ts, s.level) })),
      series: [{ label: "duration", data: rows.map((s) => s.duration_seconds) }],
    };
  }, {
    type: "bar", titleHtml: `Duration <span class="muted small">(per backup)</span>`,
    defaultRange: 2592000, fmtY: fmtSecs, live: true, kind: "summary"
  });
  ncChart(el, async (since) => {
    // All kinds: a backup's inline verify phase and standalone (manual) verify
    // jobs both carry verify_seconds; older verify rows fall back to duration.
    const d = await cachedApi(`/metrics/backups?uuid=${encodeURIComponent(uuid)}${sinceQ(since, "&")}`);
    const rows = (d.samples || [])
      .map((s) => ({ ...s, verify: s.verify_seconds ?? (s.kind === "verify" ? s.duration_seconds : null) }))
      .filter((s) => s.verify != null);
    return {
      categories: rows.map((s) => ({ label: backupBarLabel(s.ts, s.kind === "verify" ? "manual" : s.level) })),
      series: [{ label: "verify", color: C_GOLD, data: rows.map((s) => s.verify) }],
    };
  }, {
    type: "bar", titleHtml: `Verify duration <span class="muted small">(per run)</span>`,
    defaultRange: 2592000, fmtY: fmtSecs, live: true, kind: "summary"
  });
  ncChart(el, async (since) => {
    const d = await cachedApi(backupsUrl(since));
    const rows = (d.samples || []).filter((s) => s.compression_ratio != null);
    return {
      categories: rows.map((s) => ({ label: backupBarLabel(s.ts, s.level) })),
      series: [{ label: "compression", color: C_GREEN, data: rows.map((s) => s.compression_ratio) }],
    };
  }, {
    type: "bar", titleHtml: `Compression <span class="muted small">(per backup)</span>`,
    defaultRange: 2592000, fmtY: (v) => `${v.toFixed(2)}×`, live: true, kind: "summary"
  });
}


/* VM-page health header: last backup/verify, success rate, compression —
 * one read-model call, no filesystem walk. Silent when metrics are off. */
async function loadVmHealth(uuid, schedule) {
  const r = await cachedApi(`/metrics/vms?uuid=${encodeURIComponent(uuid)}`).catch(() => null);
  const d = r?.vms?.[0];
  if (!d) return;
  const s = d.state || {};
  const backupEl = document.getElementById("vm-last-backup");
  if (backupEl && s.last_backup_at) {
    const vm = { schedule, last_backup_ok_at: s.last_backup_ok_at };
    const n = backupStrikes(vm);
    backupEl.className = STRIKE_CLASS[n];
    backupEl.title = strikeLabel(vm, n);
    backupEl.innerHTML = `${pill(s.last_backup_status || "?")} ${fmtTime(s.last_backup_at)}
      <span class="muted small">${esc(s.last_backup_level || "")}</span>`;
  }
  const verifyEl = document.getElementById("vm-last-verify");
  if (verifyEl && s.last_verify_at) {
    verifyEl.className = "";
    verifyEl.innerHTML = `${pill(s.last_verify_status || "?")} ${fmtTime(s.last_verify_at)}`;
  }
  const successEl = document.getElementById("vm-success");
  if (successEl && d.success && d.success.total) {
    successEl.className = d.success.succeeded < d.success.total ? "status-warn" : "";
    successEl.textContent =
      `${Math.round((100 * d.success.succeeded) / d.success.total)}% (${d.success.succeeded}/${d.success.total} recent)`;
  }
  const compEl = document.getElementById("vm-compression");
  const roll = (d.chains || [])[0];
  if (compEl && roll?.compression_ratio) {
    compEl.className = "";
    compEl.textContent = `${roll.compression_ratio.toFixed(2)}× `
      + `(${fmtBytes(roll.logical_bytes)} → ${fmtBytes(roll.stored_bytes)})`;
  }
}
