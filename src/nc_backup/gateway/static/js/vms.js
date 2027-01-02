/* ---------------- VMs ---------------- */

import { currentServer, setVmView, vmNames, vmView } from "./state.js";
import {
  $,
  api,
  backedClusters,
  cachedApi,
  currentServerInfo,
  debounce,
  elapsedHtml,
  esc,
  escJs,
  fanoutCtxHtml,
  findOn,
  fleet,
  fmtBytes,
  fmtRate,
  fmtTime,
  focusServer,
  gatePerms,
  hvCells,
  indexVmNames,
  isAllScope,
  main,
  nameVms,
  pill,
  restorePointOptions,
  serverBase,
  serverCtxHtml,
  serverLabel,
  sinceQ,
  srvChip,
  toast,
  vmCell,
} from "./core.js";
import { C_GOLD, C_GREEN, C_TERRA, backupBarLabel, fmtSecs, ncChart } from "./charts.js";
import { cronMissed, cronShort, logView, openModal, primeCron, segmentedHtml, wireForm, wireTypedConfirm, wireViewToggle } from "./components.js";
import { jobsTable, scheduleDialog } from "./jobs.js";
import { restoreWizard } from "./restore.js";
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
    if (field === "compress") { delete entry.compress_level; delete entry.compress_chunk_size; }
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
    settingsContext(), api(base), api(`${base}/inventory?uuid=${encodeURIComponent(vm.uuid)}`),
  ]);
  const row = view.vms[0];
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
    own, inherited, from, level: "this VM",
  });
  $("#e-revert-all", backdrop).addEventListener("click", form.revertAll);
  // Ceph RBD backups take no raw option or chunk size. Looked up after the dialog opens
  // (discovery can be slow); an unknown engine leaves the option on.
  api(`/vms/${encodeURIComponent(vm.uuid)}/location`).then((loc) => {
    form.hide("raw", loc.engine === "rbd");
    form.noChunk(loc.engine === "rbd");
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
      <p class="muted small" id="a-rbd-note" hidden>Raw and the compression chunk size do not apply to Ceph RBD VMs: they are left out for those.</p>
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
     * says so when raw will be left off for a checked Ceph RBD domain. */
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
      // raw does not apply to a Ceph RBD VM (the API refuses it), nor does
      // the chunk size.
      const { raw, compress_chunk_size: chunk, ...plain } = shared;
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
function backupStrikes(vm) {  // null: the schedule's runs are unknown
  if (!vm.schedule) return 0;
  if (!vm.last_backup_ok_at) return 3;  // scheduled, never a good backup
  return cronMissed(vm.schedule, vm.last_backup_ok_at);
}

/* What backupStrikes and the schedule labels read, for these VMs. */
const vmCron = (vms) => primeCron(vms.flatMap((vm) =>
  [{ expr: vm.schedule }, { expr: vm.schedule, after: vm.last_backup_ok_at }]));
const STRIKE_CLASS = ["", "status-warn", "status-alert", "status-err"];
/* Shown beside the time when the strikes are unknown, so it isn't read as none. */
const strikeUnknown = (n) => (n == null ? ` <span class="muted small">?</span>` : "");

/* Plain-text explanation of the color; empty when there is nothing to explain. */
function strikeLabel(vm, n) {
  if (n == null) return "missed backups unknown: the schedule could not be read";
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
  const label = strikeLabel(vm, n);
  const title = label ? ` title="${esc(label)}"` : "";
  return `${pill(job.status)} <span class="${cls} small"${title}>${fmtTime(at)}${strikeUnknown(n)}</span>`;
}

/* The VMs page's data for the current scope. `page(q, first)` gives
 * {total, vms, errors}: one page of the VMs that match, in ONE row shape so
 * both scopes render through the same table: the effective settings plus
 * `server`, live `state`, and the last/next backup hints. A server pages and
 * searches its own VMs; the gateway merges all servers' pages, and `errors`
 * names the servers that gave none. `clusters` gives the uniform
 * [{name, server}] the Add VM picker targets. */
async function loadVms() {
  const all = isAllScope();
  const servers = (path, key) => fleet(path).then((d) =>
    (d.servers || []).flatMap((r) => (r[key] || []).map((x) => ({ server: r.server_id, ...x }))));
  return {
    orphans: await (all
      ? servers("/orphans", "orphans")
      : api("/orphans").then((d) => d.orphans || [])).catch(() => []),
    clusters: async () => (all ? await servers("/inventory", "clusters") : await backedClusters())
      .map((c) => ({ name: c.name, server: c.server || null })),
    page: async (q, first) => {
      const params = new URLSearchParams({ q, offset: first, limit: VM_PAGE });
      const d = await (all ? fleet(`/vms/page?${params}`) : api(`/vms?${params}`));
      const vms = d.vms.map((vm) => ({
        ...vm,
        server: vm.server_id || null,
        last: vm.last_backup_at
          ? { status: vm.last_backup_status, ended_at: vm.last_backup_at }
          : null,
        next: vm.next_run,
      }));
      indexVmNames(vms);
      return { total: d.total, vms, errors: d.errors || {} };
    },
  };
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
    <thead><tr><th><input type="checkbox" id="vm-all" title="select this page"></th>${srvHead(allScope)}<th>VM</th>${simple ? "" : "<th>Cluster</th>"}<th>Type</th><th>Schedule</th>${simple ? "" : "<th>State</th>"}<th>Last backup</th>${simple ? "" : "<th>Next backup</th>"}<th></th></tr></thead>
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
  const { page, orphans, clusters } = await loadVms();
  const simple = vmView === "simple";
  const picked = new Map();  // vmKey -> {server, uuid}
  let rows = [];
  let first = 0;
  let seq = 0;  // drops a slow page superseded by another
  main.innerHTML = `
    <div class="toolbar"><h1>VMs</h1><span class="spacer"></span>
      ${segmentedHtml("vm-view", simple)}
      <button class="primary" data-perm="inventory.write" id="vm-add">Add VM…</button>
    </div>
    ${allScope ? fanoutCtxHtml() : serverCtxHtml()}
    <div class="callout" id="vm-errors" hidden></div>
    <div class="toolbar">
      <input type="text" id="vm-q" placeholder="Search name, UUID or cluster" autocomplete="off">
      <span class="spacer"></span>
      <span class="muted small" id="vm-count"></span>
      <button class="slim" id="vm-prev">Previous</button>
      <button class="slim" id="vm-next">Next</button>
    </div>
    <div class="toolbar" id="vm-bulk" hidden>
      <b id="vm-bulk-n"></b>
      <button class="slim primary" data-perm="backup.run" data-bulk="backup">Back up…</button>
      <button class="slim" data-perm="restore.run" data-bulk="restore">Restore…</button>
      <span class="spacer"></span>
      <button class="slim" data-bulk="clear">Clear selection</button>
    </div>
    <div class="panel table-wrap" id="vm-table"></div>
    ${orphansPanelHtml(orphans, allScope)}`;
  const table = $("#vm-table");

  const drawBulk = () => {
    const all = $("#vm-all", table);
    if (all) all.checked = rows.length > 0 && rows.every((vm) => picked.has(vmKey(vm)));
    const bulk = $("#vm-bulk");
    if (!bulk) return;  // removed: the caller may not run backups
    bulk.hidden = !picked.size;
    $("#vm-bulk-n", bulk).textContent = `${picked.size} selected`;
  };
  const draw = async () => {
    const mine = ++seq;
    const q = $("#vm-q").value.trim();
    let found;
    try {
      found = await page(q, first);
      if (!found.vms.length && found.total) {  // past the end: the list shrank
        first = Math.floor((found.total - 1) / VM_PAGE) * VM_PAGE;
        found = await page(q, first);
      }
    } catch (err) {
      if (mine === seq) table.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
      return;
    }
    await vmCron(found.vms);
    if (mine !== seq || !table.isConnected) return;
    rows = found.vms;
    const { total } = found;
    const down = Object.entries(found.errors);
    $("#vm-errors").hidden = !down.length;
    $("#vm-errors").innerHTML = `Some servers didn't respond: ${down.map(([id, why]) =>
      `<strong>${esc(serverLabel(id))}</strong> (${esc(why)})`).join(", ")}`;
    table.innerHTML = rows.length
      ? vmsTableHtml(rows, simple, allScope, picked)
      : `<div class="empty">${q ? "no VMs match" : "no VMs configured"}</div>`;
    $("#vm-count").textContent = total > VM_PAGE
      ? `${first + 1}–${first + rows.length} of ${total}` : `${total} VMs`;
    $("#vm-prev").hidden = $("#vm-next").hidden = total <= VM_PAGE;
    $("#vm-prev").disabled = first === 0;
    $("#vm-next").disabled = first + VM_PAGE >= total;
    wireBackupButtons(table);
    wireVmEditButtons(rows, table);
    wireVmRemoveButtons(rows, table);
    drawBulk();
  };

  $("#vm-q").addEventListener("input", debounce(() => { first = 0; draw(); }, 250));
  $("#vm-prev").addEventListener("click", () => { first -= VM_PAGE; draw(); });
  $("#vm-next").addEventListener("click", () => { first += VM_PAGE; draw(); });
  table.addEventListener("change", (e) => {
    const set = (vm) => (e.target.checked
      ? picked.set(vmKey(vm), { server: vm.server || currentServer, uuid: vm.uuid, name: vm.name, cluster: vm.cluster })
      : picked.delete(vmKey(vm)));
    if (e.target.id === "vm-all") {
      rows.forEach(set);
      draw();
    } else if (e.target.dataset.pick) {
      set(rows.find((vm) => vmKey(vm) === e.target.dataset.pick));
      drawBulk();
    }
  });
  $("#vm-bulk").addEventListener("click", (e) => {
    const k = e.target.dataset.bulk;
    if (k === "clear") { picked.clear(); draw(); }
    const onDone = () => { picked.clear(); draw(); };
    if (k === "backup") scheduleDialog({ targets: [...picked.values()], onDone });
    if (k === "restore") restoreWizard([...picked.values()], { onDone });
  });
  $("#vm-add")?.addEventListener("click", async () => {
    const list = await clusters().catch(() => []);
    if (list.length) vmAddDialog(list[0].name, { clusters: list });
    else toast("add a cluster first", "error");
  });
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
      restoreWizard([{ uuid, name: orphans.find((o) => o.uuid === uuid)?.name }]);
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
  const [vm, clusters] = await Promise.all([
    // Not backed up (404): shown from its backups, as an orphan.
    api(`/vms/${encodeURIComponent(uuid)}`).then(
      (vm) => { indexVmNames([vm]); return vm; },
      (err) => { if (err.status === 404) return null; throw err; }),
    backedClusters(),
  ]);
  const [storage, , chains, jobs, orphans, backupCfg, row] = await Promise.all([
    api(`/vms/${encodeURIComponent(uuid)}/storage`).catch(() => null),
    vm ? primeCron([{ expr: vm.schedule }, { expr: vm.rotation }]) : null,
    api(`/vms/${encodeURIComponent(uuid)}/backups`).then((d) => d.backups || []).catch(() => []),
    api(`/jobs?uuid=${encodeURIComponent(uuid)}&limit=15`).then((d) => d.jobs || []).catch(() => []),
    vm ? Promise.resolve([]) : api("/orphans").then((d) => d.orphans || []).catch(() => []),
    vm ? api("/config/backup").catch(() => null) : Promise.resolve(null),
    // How the VM comes to be backed up, and where each setting comes from.
    vm ? api(`/clusters/${encodeURIComponent(vm.cluster)}/inventory?uuid=${encodeURIComponent(uuid)}`)
      .then((d) => d.vms[0]).catch(() => null) : Promise.resolve(null),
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
          <dt>Storage used</dt><dd>${fmtBytes(storage?.total_used_bytes)}</dd>
          <dt>Last backup</dt><dd id="vm-last-backup" class="muted">—</dd>
          <dt>Last verify</dt><dd id="vm-last-verify" class="muted">—</dd>
          <dt>Success rate</dt><dd id="vm-success" class="muted">—</dd>
          <dt>Compression</dt><dd id="vm-compression" class="muted">—</dd>
          ${orphan ? "" : `<dt>Location</dt><dd id="vm-location" class="muted">unknown — <button type="button" class="link" id="locate-link">locate</button></dd>`}
        </dl>
        <div class="actions" style="align-self:flex-start">
          <button class="primary" data-perm="backup.run" data-backup="${esc(uuid)}" ${vm ? "" : "disabled"}>Schedule backup</button>
          <button data-perm="restore.run" id="restore-btn" ${canRestore ? "" : "disabled"}>Restore…</button>
          <button data-perm="inventory.write" data-edit-vm="${esc(uuid)}" ${vm ? "" : "disabled"}>Edit…</button>
          ${vm ? `<button class="danger" data-perm="inventory.write" data-rm-vm="${esc(uuid)}">Remove…</button>` : ""}
          ${orphan ? `<button class="danger" data-perm="catalog.purge" id="prune-btn">Prune all backups…</button>` : ""}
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
      ${chains.length ? chains.map((c) => chainRow(uuid, c, !orphan)).join("") : `<div class="empty">no backups on disk</div>`}
    </div>

    <h2>Trends</h2>
    <div class="panel chart-grid" id="vm-metrics"><div class="empty">loading…</div></div>

    <h2>Jobs</h2>
    <div class="panel">${jobsTable(jobs)}</div>`;

  loadVmCharts(uuid);
  loadVmHealth(uuid, vm?.schedule);
  wireBackupButtons();
  $("#locate-link")?.addEventListener("click", async () => {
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
    restoreWizard([{ uuid, name: vm?.name || orphan?.name, cluster: vm?.cluster }]);
  });
  $("#prune-btn")?.addEventListener("click", () => pruneOrphanDialog(uuid, orphan?.name));

  wireVmEditButtons(vm ? [vm] : []);
  wireVmRemoveButtons(vm ? [vm] : []);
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

function chainRow(uuid, chain, browsable) {
  return `<details class="chain" data-rotation="${esc(chain.rotation)}" data-chain="${esc(chain.chain)}">
    <summary>
      <span class="mono">${esc(chain.rotation)} / <b>${esc(chain.chain)}</b></span>
      ${chain.engine === "rbd" ? `<span class="pill pill-neutral" title="Ceph RBD backup">rbd</span>` : ""}
      <span class="muted small">${chain.points} point${chain.points === 1 ? "" : "s"}</span>
      <span class="muted small">${fmtBytes(chain.size_bytes)}</span>
      <span class="muted small">modified ${fmtTime(chain.modified)}</span>
      <span style="flex:1"></span>
      ${browsable ? `<button class="slim" data-perm="mount.run" data-browse-chain>Browse files…</button>` : ""}
      <button class="slim" data-perm="backup.run" data-verify-chain>Verify</button>
      <button class="slim danger" data-perm="catalog.delete" data-del-chain>Delete…</button>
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
  await nameVms([job]);  // so a deep-linked mount can still show the VM name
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
 * still backs the VM up, it is no longer backed up and its backups stay on
 * disk as an orphan's. */
export async function vmRemoveDialog(vm) {
  const base = `/clusters/${encodeURIComponent(vm.cluster)}`;
  // No entry of its own: a rule or the default backs it up, so exclude it.
  const listed = await api(`${base}/vms/${encodeURIComponent(vm.uuid)}`).then(() => true, () => false);
  if (!listed) return excludeDialog(base, [vm]);
  const backdrop = openModal(`Remove VM ${vm.name || vm.uuid.slice(0, 8)}`, `
    <p>Remove <b>${esc(vm.name || vm.uuid)}</b> from cluster <b>${esc(vm.cluster)}</b>?</p>
    <p class="muted small">This removes the VM's own entry and the settings it sets. If a rule
    or the cluster's default still backs the VM up, it carries on with inherited settings and its
    backups are kept. Otherwise it is no longer backed up: <b>every backup stays</b> on disk as
    an <i>orphaned backup</i> — still visible, restorable and prunable later. Refused while a job
    is running for this VM.</p>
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
    await vmCron([vm]);
    const n = backupStrikes(vm);
    backupEl.className = STRIKE_CLASS[n] || "";
    backupEl.title = strikeLabel(vm, n);
    backupEl.innerHTML = `${pill(s.last_backup_status || "?")} ${fmtTime(s.last_backup_at)}${strikeUnknown(n)}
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
