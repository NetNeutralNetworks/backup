/* ---------------- jobs ---------------- */

import { availableServers, currentServer, liveListeners, vmNames } from "./state.js";
import {
  $,
  api,
  apiOn,
  cachedApi,
  debounce,
  elapsedHtml,
  esc,
  escJs,
  fleet,
  fmtBytes,
  fmtCores,
  fmtRate,
  fmtTime,
  gatePerms,
  isAllScope,
  focusServer,
  nameVms,
  main,
  pill,
  scopeContextHtml,
  serverBase,
  serverCtxHtml,
  serverLabel,
  srvChip,
  toast,
  vmCell,
} from "./core.js";
import { C_BLUE, C_GOLD, C_GREEN, C_TERRA, ncChart, ratePoints } from "./charts.js";
import { describeCron, logView, openModal, parseCron, serverOptionsHtml, wireForm } from "./components.js";
import { addLiveChart, openFleetStream, upsertJobEvent } from "./live.js";
import { renderMountJob } from "./vms.js";
import { onCleanup } from "./main.js";

const ENGINE_NAMES = { virtnbd: "virtnbdbackup", rbd: "Ceph RBD" };
const LIVE = ["queued", "running", "cancelling"];
const jobKey = (job) => `${job.server_id || ""}|${job.id}`;

/* `opts.picked`, a Map of jobKey → job, adds a column to select live jobs. */
export function jobsTable(jobs, opts = {}) {
  if (!jobs?.length) return `<div class="empty">no jobs</div>`;
  const showServer = !!opts.showServer;
  const picked = opts.picked;
  const live = jobs.filter((j) => LIVE.includes(j.status));
  const pickCell = (job) => (!picked ? "" : `<td onclick="event.stopPropagation()">${LIVE.includes(job.status)
    ? `<input type="checkbox" data-pick="${esc(jobKey(job))}"${picked.has(jobKey(job)) ? " checked" : ""}>` : ""}</td>`);
  // A row opens the job-detail view; in all-scope it drills into the owning
  // server (openJob repoints the active server, then navigates).
  const rowAttrs = (job) =>
    showServer
      ? ` class="clickable" onclick="openJob('${escJs(job.server_id)}','${escJs(job.id)}')"`
      : ` class="clickable" onclick="location.hash='#/jobs/${escJs(job.id)}'"`;
  return `<table>
    <thead><tr>${!picked ? "" : `<th><input type="checkbox" id="job-all" title="select the live jobs"${live.length && live.every((j) => picked.has(jobKey(j))) ? " checked" : ""}${live.length ? "" : " disabled"}></th>`}${showServer ? "<th>Server</th>" : ""}<th>Job</th><th>Kind</th><th>Level</th><th>Engine</th><th>VM</th><th>Status</th><th>Started</th><th>Duration</th></tr></thead>
    <tbody>${jobs.map((job) => `
      <tr${rowAttrs(job)}>
        ${pickCell(job)}
        ${showServer ? `<td class="small">${srvChip(job.server_id)}</td>` : ""}
        <td class="mono small">${esc(job.id.slice(0, 8))}</td>
        <td>${esc(job.kind)}</td>
        <td>${esc(job.level || "—")}</td>
        <td>${esc(ENGINE_NAMES[job.engine] || "—")}</td>
        <td>${vmCell(vmNames[job.uuid], job.uuid)}</td>
        <td>${pill(job.status)}</td>
        <td class="small">${fmtTime(job.started_at || job.created_at)}</td>
        <td class="small">${elapsedHtml(job.started_at, job.ended_at)}</td>
      </tr>`).join("")}</tbody></table>`;
}

/* Active (mapping/ready) mounts, pinned up top in their own panel so a live
 * browse session is obvious; each row opens the same job-detail page. They're
 * de-duplicated out of the jobs table below (a mount is one job row now). */
function mountsTable(mounts, showServer = false) {
  return `<table>
    <thead><tr>${showServer ? "<th>Server</th>" : ""}<th>Mount</th><th>Status</th><th>VM</th><th>Chain</th><th>Disk / point</th><th>Device</th><th>Opened</th></tr></thead>
    <tbody>${mounts.map((m) => `
      <tr class="clickable" onclick="openJob('${escJs(m.server_id || "")}','${escJs(m.id)}')">
        ${showServer ? `<td class="small">${srvChip(m.server_id)}</td>` : ""}
        <td class="mono small">${esc(m.id.slice(0, 8))}</td>
        <td>${esc(m.status)}</td>
        <td>${vmCell(vmNames[m.uuid], m.uuid)}</td>
        <td class="mono small">${esc(m.rotation)}/${esc(m.chain)}</td>
        <td class="small">${esc(m.disk)} · ${esc(m.point || "latest")}</td>
        <td class="mono small">${esc(m.device)}</td>
        <td class="small">${fmtTime(m.created_at)}</td>
      </tr>`).join("")}</tbody></table>`;
}

export async function renderJobs() {
  main.innerHTML = `<h1>Jobs</h1>
    <div id="jobs-ctx"></div>
    <div id="mounts-section"></div>
    <div class="toolbar">
      <select id="f-status">
        <option value="">all statuses</option>
        ${["queued", "running", "succeeded", "skipped", "failed", "cancelled", "interrupted", "mapping", "ready", "closed"].map((s) => `<option>${s}</option>`).join("")}
      </select>
      <select id="f-type">
        <option value="">all kinds</option><option>backup</option><option>restore</option><option>mount</option>
      </select>
      <span class="spacer"></span>
      <span class="muted small" id="jobs-count"></span>
    </div>
    <div class="toolbar" id="jobs-bulk" data-perm="job.cancel" hidden>
      <b id="jobs-bulk-n"></b>
      <button class="slim danger" data-bulk="cancel">Cancel jobs…</button>
      <span class="spacer"></span>
      <button class="slim" data-bulk="clear">Clear selection</button>
    </div>
    <div class="panel" id="jobs-panel"></div>`;
  gatePerms(main);

  // One state for both scopes; live SSE deltas are applied in place so a job
  // event re-renders from memory instead of re-fetching the whole collection.
  let jobRows = [];
  let mountRows = [];
  let jobsAsOf = null;
  const picked = new Map();  // jobKey -> job; only live jobs stay picked

  function renderJobsBody() {
    const showServer = isAllScope();
    // Active (mapping/ready) mounts stay pinned up top in their own panel;
    // since a mount is a persisted job row now, it also comes back in `jobs`, so
    // drop the active ones from the table below to avoid listing them twice.
    const active = mountRows.filter((m) => m.status === "mapping" || m.status === "ready");
    const activeIds = new Set(active.map((m) => `${m.server_id || ""} ${m.id}`));
    const tableJobs = jobRows.filter(
      (j) => !activeIds.has(`${j.server_id || ""} ${j.id}`)
    );
    $("#jobs-ctx").innerHTML = scopeContextHtml(jobsAsOf);
    const sec = $("#mounts-section");
    if (sec) {
      sec.innerHTML = active.length
        ? `<h2 style="margin-top:0">Active mounts <span class="muted small">— file-restore browse sessions</span></h2>
           <div class="panel">${mountsTable(active, showServer)}</div>`
        : "";
    }
    const panel = $("#jobs-panel");
    if (panel) {
      const shown = new Map(tableJobs.map((j) => [jobKey(j), j]));
      for (const k of picked.keys()) {
        if (!LIVE.includes(shown.get(k)?.status)) picked.delete(k);
      }
      panel.innerHTML = jobsTable(tableJobs, { showServer, picked });
      $("#jobs-count").textContent = `${tableJobs.length} item${tableJobs.length === 1 ? "" : "s"}`;
    }
    const bulk = $("#jobs-bulk");
    if (bulk) {  // removed: the caller may not cancel jobs
      bulk.hidden = !picked.size;
      $("#jobs-bulk-n", bulk).textContent = `${picked.size} selected`;
    }
  }

  $("#jobs-panel").addEventListener("change", (e) => {
    const set = (job) => (e.target.checked ? picked.set(jobKey(job), job) : picked.delete(jobKey(job)));
    if (e.target.id === "job-all") jobRows.filter((j) => LIVE.includes(j.status)).forEach(set);
    else if (e.target.dataset.pick) set(jobRows.find((j) => jobKey(j) === e.target.dataset.pick));
    renderJobsBody();
  });
  $("#jobs-bulk")?.addEventListener("click", async (e) => {
    const k = e.target.dataset.bulk;
    if (k === "clear") { picked.clear(); renderJobsBody(); }
    if (k !== "cancel") return;
    const jobs = [...picked.values()];
    if (!confirm(`Cancel ${jobs.length} job${jobs.length === 1 ? "" : "s"}?`)) return;
    const results = await Promise.allSettled(jobs.map((j) =>
      apiOn(j.server_id || currentServer, `/jobs/${encodeURIComponent(j.id)}/cancel`, { method: "POST" })));
    const failed = results.filter((r) => r.status === "rejected");
    picked.clear();
    if (failed.length) toast(`${failed.length} of ${jobs.length} not cancelled: ${failed[0].reason.message}`, "error");
    else toast(`cancellation requested for ${jobs.length} job${jobs.length === 1 ? "" : "s"}`);
    refresh();
  });

  async function refresh() {
    const params = new URLSearchParams({ limit: "100" });
    const status = $("#f-status").value;
    const type = $("#f-type").value;
    if (status) params.set("status", status);
    if (type) params.set("kind", type);
    if (isAllScope()) {
      let data;
      try {
        data = await fleet(`/jobs?${params}`);
      } catch (err) {
        toast(err.message, "error");
        data = { jobs: [], as_of: {} };
      }
      jobRows = data.jobs || [];
      jobsAsOf = data.as_of;
      mountRows = await fleet("/mounts")
        .then((d) => (d.servers || []).flatMap((r) =>
          (r.mounts || []).map((m) => ({ server_id: r.server_id, ...m }))))
        .catch(() => []);
    } else {
      // The job history (server-side filtered) already includes finished mounts,
      // persisted as kind "mount"; only currently-active mounts need the live feed.
      [jobRows, mountRows] = await Promise.all([
        api(`/jobs?${params}`).then((d) => d.jobs || []).catch((err) => { toast(err.message, "error"); return []; }),
        api("/mounts").then((d) => d.mounts || []).catch(() => []),
      ]);
      jobsAsOf = null;
    }
    await nameVms([...jobRows, ...mountRows]);
    renderJobsBody();
  }

  // Apply one fleet job event in place: upsert by (server, id), newest-first,
  // trimmed to the page size. With a status/kind filter active the list is a
  // server-side filtered query — fall back to a (debounced) refetch there.
  const renderSoon = debounce(renderJobsBody, 250);
  function applyFleetEvent(ev) {
    if ($("#f-status").value || $("#f-type").value) { refreshSoon(); return; }
    upsertJobEvent(jobRows, ev, 100);
    renderSoon();
  }

  const refreshSoon = debounce(refresh, 400);  // coalesce bursts from many servers
  $("#f-status").onchange = refresh;
  $("#f-type").onchange = refresh;
  if (isAllScope()) {
    // Live push across every server via the gateway broker (not just the active
    // one). Names arrive on the event, so keep the uuid→name hint current too.
    onCleanup(openFleetStream("/jobs/stream", (ev) => {
      if (ev.job?.uuid && ev.job.name) vmNames[ev.job.uuid] = ev.job.name;
      if (ev.job?.id) applyFleetEvent(ev);
    }));
  } else {
    const listener = () => refresh();
    liveListeners.add(listener);
    onCleanup(() => liveListeners.delete(listener));
  }
  await refresh();
}

const VM_PICKS = 50;  // VMs the schedule dialog lists at once

/* ---------------- scheduled jobs ---------------- */

/* Humanize a raw cron string; fall back to the literal on a parse error. */
function cronText(expr) {
  if (!expr) return "—";
  try { return describeCron(parseCron(expr)); } catch { return expr; }
}

/* Tag one server's /schedules payload with the server id, so the all-scope
 * (fan-out) view can show a Server column and act on the right backend. */
function tagSchedules(serverId, data) {
  return {
    recurring: (data.recurring || []).map((r) => ({ server_id: serverId, ...r })),
    oneoff: (data.oneoff || []).map((o) => ({ server_id: serverId, ...o })),
  };
}

/* Date → "YYYY-MM-DDTHH:MM" in local time, for a datetime-local input value. */
function toLocalInput(d) {
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
}

export async function renderSchedules() {
  main.innerHTML = `<h1>Scheduled</h1>
    <div id="sched-ctx"></div>
    <div class="toolbar">
      <button class="primary" data-perm="backup.run" id="sched-add">Schedule backup</button>
      <span class="spacer"></span>
      <span class="muted small" id="sched-count"></span>
    </div>
    <div id="sched-body"><p class="muted">Loading…</p></div>`;

  $("#sched-add").onclick = () => scheduleDialog({ onDone: refresh });
  gatePerms(main);  // hide the button without backup.run (UX only; backend enforces)

  async function load() {
    if (isAllScope()) {
      // One gateway-cache read; rows already carry server_id. The ingest loop
      // re-pulls a server's schedules on its job events, so this stays fresh
      // without fanning out to every backend.
      const d = await fleet("/schedules");
      // A server with no reconciled cache yet contributes nothing to the rows —
      // flag it rather than silently showing partial data.
      const errors = Object.entries(d.as_of || {})
        .filter(([, t]) => !t)
        .map(([server]) => ({ server, error: "no cached data yet" }));
      return { recurring: d.recurring || [], oneoff: d.oneoff || [],
               asOf: d.as_of, errors, showServer: true };
    }
    const t = tagSchedules(currentServer, await api("/schedules"));
    return { ...t, errors: [], showServer: false };
  }

  async function refresh() {
    let d;
    try { d = await load(); }
    catch (err) { const b = $("#sched-body"); if (b) b.innerHTML = `<div class="empty">${esc(err.message)}</div>`; return; }
    await nameVms([...d.recurring, ...d.oneoff]);
    const ctx = $("#sched-ctx");
    if (!ctx) return;  // navigated away mid-fetch
    ctx.innerHTML = isAllScope() ? scopeContextHtml(d.asOf) : serverCtxHtml();
    const recurring = d.recurring.slice().sort((a, b) =>
      (a.next_run || "9999").localeCompare(b.next_run || "9999"));  // soonest first, nulls last
    const rank = (s) => (s === "pending" ? 0 : 1);  // pending one-offs first
    const oneoff = d.oneoff.slice().sort((a, b) =>
      rank(a.status) - rank(b.status) || (a.run_at || "").localeCompare(b.run_at || ""));
    $("#sched-body").innerHTML = schedulesBody(recurring, oneoff, d);
    $("#sched-count").textContent =
      `${oneoff.filter((o) => o.status === "pending").length} pending · ${recurring.length} recurring`;
    $("#sched-body").querySelectorAll("[data-cancel-oneoff]").forEach((btn) => {
      btn.onclick = () => cancelOneoff(btn.dataset.server, btn.dataset.cancelOneoff, refresh);
    });
    gatePerms($("#sched-body"));
  }

  // A one-off firing flips its status and adds a job — refresh on live job
  // events (coalesced). All-scope uses the fleet stream; else the active server.
  const soon = debounce(refresh, 500);
  if (isAllScope()) {
    onCleanup(openFleetStream("/jobs/stream", soon));
  } else {
    liveListeners.add(soon); onCleanup(() => liveListeners.delete(soon));
  }
  await refresh();
}

function schedulesBody(recurring, oneoff, d) {
  const srvCol = d.showServer ? "<th>Server</th>" : "";
  const srvCell = (row) => d.showServer ? `<td class="small">${srvChip(row.server_id)}</td>` : "";
  const errs = (d.errors || []).length
    ? `<div class="callout">Some servers didn't respond: ${d.errors.map((e) => `<strong>${esc(serverLabel(e.server))}</strong> (${esc(e.error)})`).join(", ")}</div>`
    : "";
  const recRows = recurring.length ? `<table>
      <thead><tr>${srvCol}<th>VM</th><th>Cluster</th><th>Schedule</th><th>Type</th><th>Next run</th></tr></thead>
      <tbody>${recurring.map((r) => `<tr class="clickable" onclick="location.hash='#/vms/${escJs(r.uuid)}'">
        ${srvCell(r)}
        <td>${vmCell(r.name || vmNames[r.uuid], r.uuid)}</td>
        <td>${esc(r.cluster)}</td>
        <td class="small" title="${esc(r.schedule)}">${esc(cronText(r.schedule))}</td>
        <td>${esc(r.type)}</td>
        <td class="small">${r.next_run ? fmtTime(r.next_run) : "—"}</td>
      </tr>`).join("")}</tbody></table>`
    : `<div class="empty">no recurring schedules — set a VM's schedule in its configuration</div>`;
  const oneRows = oneoff.length ? `<table>
      <thead><tr>${srvCol}<th>VM</th><th>Run at</th><th>Level</th><th>Status</th><th>Requested by</th><th></th></tr></thead>
      <tbody>${oneoff.map((o) => `<tr>
        ${srvCell(o)}
        <td>${vmCell(o.name || vmNames[o.uuid], o.uuid)}</td>
        <td class="small">${fmtTime(o.run_at)}</td>
        <td>${esc(o.level || "VM default")}</td>
        <td>${o.job_id
          ? `<span class="clickable" onclick="openJob('${escJs(o.server_id)}','${escJs(o.job_id)}')">${pill(o.status)}</span>`
          : pill(o.status)}</td>
        <td class="small mono">${esc(o.requested_by || "—")}</td>
        <td>${o.status === "pending"
          ? `<button class="slim danger" data-perm="backup.run" data-server="${esc(o.server_id)}" data-cancel-oneoff="${esc(o.id)}">Cancel</button>`
          : ""}</td>
      </tr>`).join("")}</tbody></table>`
    : `<div class="empty">no one-off backups</div>`;
  return `${errs}
    <div class="panel">
      <h3>One-off backups</h3>
      <div class="panel-sub">pending and recent scheduled / immediate runs</div>
      <div class="table-wrap">${oneRows}</div>
    </div>
    <div class="panel">
      <h3>Recurring schedules</h3>
      <div class="panel-sub">VMs with a cron schedule</div>
      <div class="table-wrap">${recRows}</div>
    </div>`;
}

async function cancelOneoff(serverId, id, done) {
  if (!confirm("Cancel this scheduled backup?")) return;
  try {
    await apiOn(serverId, `/schedules/oneoff/${encodeURIComponent(id)}`, { method: "DELETE" });
    toast("scheduled backup cancelled", "success");
    if (done) done();
  } catch (err) { toast(err.message, "error"); }
}

/* Run-now / schedule-for-later dialog — the single backup modal, used both by
 * the Scheduled page's "Schedule backup" and by every VM's "Backup" button.
 * Posts to /schedules/oneoff on the target server: no/past run_at runs
 * immediately (returns a job), a future run_at persists a pending one-off.
 *
 * opts: { uuid?, server?, targets?, onDone? }. With `uuid` the VM is fixed (its
 * "Backup" button) — no VM/server pickers, server defaults to the active one;
 * without it the full picker is shown (server picker only when >1 server).
 * `targets` ([{server, uuid}]) backs up several VMs: one batch per server to
 * /schedules/oneoff/batch, each VM a pending one-off whatever the time. `onDone` runs
 * after a successful future schedule (e.g. re-render the Scheduled page). */
export async function scheduleDialog(opts = {}) {
  const onDone = opts.onDone;
  const targets = opts.targets || null;
  const fixedUuid = opts.uuid || null;
  const fixedServer = opts.server || currentServer;
  const multi = availableServers.length > 1 && !fixedUuid && !targets;  // choose across servers
  const serverField = multi ? `
    <label class="field"><span>Server</span>
      <select id="sd-server">${serverOptionsHtml()}</select>
    </label>` : "";
  const vmField = targets
    ? `<label class="field"><span>VMs</span><span>${targets.length} selected</span></label>`
    : fixedUuid
    ? `<label class="field"><span>VM</span><span class="mono">${esc(vmNames[fixedUuid] || fixedUuid)}</span></label>`
    : `<div class="field"><span class="field-label">VM</span>
        <input type="text" id="sd-q" placeholder="Search name, UUID or cluster" autocomplete="off" style="width:100%;margin-bottom:6px">
        <select id="sd-vm" size="6"></select></div>`;
  const backdrop = openModal("Schedule backup", `
    ${serverField}
    ${vmField}
    <label class="field"><span>When</span>
      <select id="sd-when">
        <option value="now">Now</option>
        <option value="later">At a specific time</option>
      </select></label>
    <label class="field" id="sd-at-field" style="display:none"><span>Run at</span>
      <input type="datetime-local" id="sd-at"></label>
    <label class="field"><span>Level</span>
      <select id="sd-level">
        <option value="">VM default</option>
        <option value="auto">auto</option>
        <option value="full">full</option>
        <option value="inc">inc</option>
        <option value="copy">copy</option>
      </select></label>
    <div class="form-error" id="sd-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Schedule</button>
    </div>`);

  const serverOf = () => (fixedUuid ? fixedServer : (multi ? $("#sd-server", backdrop).value : currentServer));
  const vmSel = fixedUuid || targets ? null : $("#sd-vm", backdrop);
  // The first VMs that match what is typed, asked of the chosen server.
  let asked = 0;  // drops an answer superseded by another
  async function loadVms() {
    const mine = ++asked;
    const params = new URLSearchParams({ q: $("#sd-q", backdrop).value.trim(), limit: VM_PICKS });
    let html;
    try {
      const d = await apiOn(serverOf(), `/vms?${params}`);
      const more = d.total - d.vms.length;
      html = d.vms.map((v, i) =>
        `<option value="${esc(v.uuid)}"${i ? "" : " selected"}>${esc(v.name || v.uuid)} — ${esc(v.cluster)}</option>`).join("")
        + (more > 0 ? `<option value="" disabled>${more} more: narrow the search</option>` : "")
        || `<option value="" disabled>no VMs match</option>`;
    } catch (err) { html = `<option value="" disabled>${esc(err.message)}</option>`; }
    if (mine === asked) vmSel.innerHTML = html;
  }
  if (vmSel) $("#sd-q", backdrop).oninput = debounce(loadVms, 250);
  if (multi) $("#sd-server", backdrop).onchange = loadVms;

  const whenSel = $("#sd-when", backdrop);
  const atField = $("#sd-at-field", backdrop);
  const atInput = $("#sd-at", backdrop);
  whenSel.onchange = () => {
    const later = whenSel.value === "later";
    atField.style.display = later ? "" : "none";
    if (later && !atInput.value) {
      const d = new Date(Date.now() + 3600_000);  // default +1h
      d.setSeconds(0, 0);
      atInput.value = toLocalInput(d);
      atInput.min = toLocalInput(new Date());
    }
  };

  wireForm(backdrop, async () => {
    const uuid = targets ? null : fixedUuid || vmSel.value;
    if (!targets && !uuid) throw new Error("select a VM");
    const level = $("#sd-level", backdrop).value;
    const body = {};
    if (level) body.level = level;
    if (whenSel.value === "later") {
      const when = new Date(atInput.value);
      if (!atInput.value || isNaN(when.getTime())) throw new Error("pick a valid time");
      body.run_at = when.toISOString();
    }
    if (targets) {
      const byServer = new Map();
      for (const t of targets) byServer.set(t.server, [...(byServer.get(t.server) || []), t.uuid]);
      const servers = [...byServer.keys()];
      const sent = await Promise.allSettled(servers.map((server) =>
        apiOn(server, "/schedules/oneoff/batch", {
          method: "POST", body: { ...body, uuids: byServer.get(server) },
        })));
      // Closed whatever the outcome: sending again would repeat what went through.
      backdrop.remove();
      const queued = sent.reduce((n, r) => n + (r.value?.oneoffs.length || 0), 0);
      if (queued) toast(`${queued} backup${queued === 1 ? "" : "s"} queued`, "success");
      sent.forEach((r, i) => {
        if (r.reason) toast(`${serverLabel(servers[i])}: ${r.reason.message}`, "error");
      });
      if (onDone) onDone();
      if (queued) location.hash = "#/schedules";
      return;
    }
    body.uuid = uuid;
    const res = await apiOn(serverOf(), "/schedules/oneoff", { method: "POST", body });
    backdrop.remove();
    if (res.mode === "started") {
      toast(`backup started (${res.job.id.slice(0, 8)})`, "success");
      openJob(serverOf(), res.job.id);
    } else {
      toast(`backup scheduled for ${fmtTime(res.oneoff.run_at)}`, "success");
      if (onDone) onDone();
    }
  });
  if (vmSel) await loadVms();
}

/* ---------------- job detail ---------------- */

export async function renderJobDetail(jobId) {
  let job = await api(`/jobs/${encodeURIComponent(jobId)}`);
  // A mount is a job with a special "ready" file-browser section — render it
  // through its own view (same job layout, plus browsing while it's mapped).
  if (job.kind === "mount") return renderMountJob(job);
  await nameVms([job]);
  const isLive = ["queued", "running", "cancelling"].includes(job.status);

  main.innerHTML = `
    <h1><span class="crumb"><a href="#/jobs" style="color:inherit">Jobs</a> / </span><span class="mono">${esc(job.id.slice(0, 8))}</span></h1>
    <div class="panel">
      <div class="toolbar" style="margin-bottom:0">
        <dl class="kv" style="flex:1" id="job-kv"></dl>
        <div class="actions" style="align-self:flex-start">
          <button class="danger" id="cancel-btn" ${isLive ? "" : "disabled"}>Cancel job</button>
        </div>
      </div>
    </div>
    <h2>Output ${isLive ? '<span class="pill pill-running">live</span>' : ""}</h2>
    <div class="log" id="job-log"></div>
    <div id="commands-section"></div>
    <h2>Resource usage</h2>
    <div class="panel" id="job-metrics"><div class="empty">loading…</div></div>`;

  const kv = $("#job-kv");
  function renderKv(j) {
    // Live jobs carry `name`; DB-loaded ones don't — fall back to the current
    // config name, then the bare uuid (orphan/renamed). Name over muted uuid,
    // matching vmCell.
    const vmName = j.name || vmNames[j.uuid];
    const vmField = vmName
      ? `<a href="#/vms/${esc(j.uuid)}">${esc(vmName)}</a>`
      + `<br><span class="mono small muted">${esc(j.uuid)}</span>`
      : `<a href="#/vms/${esc(j.uuid)}" class="mono">${esc(j.uuid)}</a>`;
    kv.innerHTML = `
      <dt>Status</dt><dd>${pill(j.status)}${j.error ? ` <span class="small" style="color:var(--err)">${esc(j.error)}</span>` : ""}</dd>
      <dt>Kind / level</dt><dd>${esc(j.kind)} · ${esc(j.level || "—")}</dd>
      <dt>Engine</dt><dd>${esc(ENGINE_NAMES[j.engine] || "—")}</dd>
      <dt>VM</dt><dd>${vmField}</dd>
      <dt>Backup server</dt><dd>${esc(serverLabel(currentServer))}</dd>
      <dt>Cluster / hypervisor</dt><dd>${esc(j.cluster || "—")} · ${esc(j.hypervisor || "—")}</dd>
      <dt>Created</dt><dd>${fmtTime(j.created_at)}</dd>
      <dt>Started / ended</dt><dd>${fmtTime(j.started_at)} → ${fmtTime(j.ended_at)} (${elapsedHtml(j.started_at, j.ended_at)})</dd>
      <dt>Exit code</dt><dd>${j.exit_code ?? "—"}</dd>`;
  }
  renderKv(job);

  function renderCommands(commands) {
    if (!commands?.length) return;
    $("#commands-section").innerHTML = `<h2>Executed commands</h2>
      <div class="log">${commands.map((c) => `<div class="cmd">[${esc(c.phase)}${c.duration_seconds != null ? ` · ${c.duration_seconds.toFixed(1)}s` : ""}] ${esc((c.argv || []).join(" "))}</div>`).join("")}</div>`;
  }
  renderCommands(job.commands);
  loadJobCharts(job);  // charts self-register for live redraw while running

  const { appendLine, showProgress } = logView($("#job-log"));

  $("#cancel-btn").onclick = async () => {
    try {
      await api(`/jobs/${encodeURIComponent(jobId)}/cancel`, { method: "POST" });
      toast("cancellation requested");
    } catch (err) {
      toast(err.message, "error");
    }
  };

  // Stream via SSE — replays buffered output then follows; for finished jobs
  // it replays the stored log and closes.
  const source = new EventSource(`${serverBase()}/api/v1/jobs/${encodeURIComponent(jobId)}/stream`);
  onCleanup(() => source.close());
  source.onmessage = (msg) => {
    let event;
    try { event = JSON.parse(msg.data); } catch { return; }
    if (event.type === "line") appendLine(event.data);
    else if (event.type === "progress") showProgress(event.data);
    else if (event.type === "command") appendLine(`$ ${(event.data.argv || []).join(" ")}`, "cmd");
    else if (event.type === "status") {
      appendLine(`── ${event.data} ──`, "status-line");
      api(`/jobs/${encodeURIComponent(jobId)}`).then((fresh) => {
        job = fresh;
        renderKv(fresh);
        renderCommands(fresh.commands);
        if (!["queued", "running", "cancelling"].includes(fresh.status)) $("#cancel-btn").disabled = true;
      }).catch(() => { });
    }
  };
  source.onerror = () => source.close(); // finished-job streams just end
}

// The job page's charts + tiles all read the same /metrics/jobs response;
// cachedApi collapses them to one request per redraw tick.
function fetchJobMetrics(jobId) {
  return cachedApi(`/metrics/jobs?job_id=${encodeURIComponent(jobId)}`).catch(() => null);
}

/* Per-job resource charts + summary tiles. Built once; the charts fix their X
 * domain to the run window and (for a live job) redraw as samples arrive. Short
 * runs still show the tiles and a flat-0 line over the run window. */
function loadJobCharts(job) {
  const el = document.getElementById("job-metrics");
  if (!el) return;
  const jobId = job.id;
  const isLive = ["queued", "running", "cancelling"].includes(job.status);
  const domain = () => {
    const start = job.started_at ? Date.parse(job.started_at) : Date.now() - 60000;
    const end = job.ended_at ? Date.parse(job.ended_at) : Date.now();
    return [start, end];
  };
  el.innerHTML = `<div class="cards" id="job-tiles" style="margin-bottom:12px"></div>
    <div class="chart-grid" id="job-charts"></div>`;
  const tilesEl = el.querySelector("#job-tiles");
  const chartsEl = el.querySelector("#job-charts");

  const tile = (label, value) => value == null ? "" :
    `<div class="card"><div class="card-label">${label}</div><div class="card-value">${value}</div></div>`;
  async function refreshTiles() {
    const data = await fetchJobMetrics(jobId);
    const sum = data?.summary;
    if (!tilesEl.isConnected) return;
    tilesEl.innerHTML = sum ? `
      ${tile("Written", sum.disk_write_bytes != null ? fmtBytes(sum.disk_write_bytes) : null)}
      ${tile("Avg write", sum.avg_disk_write_bps != null ? fmtRate(sum.avg_disk_write_bps) : null)}
      ${tile("Peak write", sum.peak_disk_write_bps != null ? fmtRate(sum.peak_disk_write_bps) : null)}
      ${tile("Network in", sum.net_in_bytes != null ? fmtBytes(sum.net_in_bytes) : null)}
      ${tile("Compression", sum.compression_ratio ? `${sum.compression_ratio.toFixed(2)}×` : null)}
      ${tile("Logical", sum.logical_bytes != null ? fmtBytes(sum.logical_bytes) : null)}`
      : `<div class="empty">${isLive ? "run in progress…" : "no summary for this run"}</div>`;
  }
  refreshTiles();
  if (isLive) addLiveChart({ draw: refreshTiles, live: true, kind: "summary" });

  const opts = { noRange: true, domain, live: isLive, kind: "resource" };
  // A backup job's inline verify runs as a separate subprocess whose /proc
  // counters restart at 0, so it must be its own series — one shared line would
  // compute a negative rate across the phase boundary. Split by `kind`: backup
  // phase = blue/terracotta, verify phase = green/gold. A standalone verify job
  // has only verify samples → show them as the primary (blue) line.
  const split = (s) => {
    const vf = s.filter((x) => x.kind === "verify");
    const bk = s.filter((x) => x.kind !== "verify");
    return bk.length ? { primary: bk, verify: vf } : { primary: vf, verify: [] };
  };
  ncChart(chartsEl, async () => {
    const data = await fetchJobMetrics(jobId);
    const { primary, verify } = split(data?.samples || []);
    const disk = (s, sfx, cw, cr) => data && data.block_io
      ? [{ label: "write" + sfx, color: cw, points: ratePoints(s, "write_bytes") },
      { label: "read" + sfx, color: cr, points: ratePoints(s, "read_bytes") }]
      : [{ label: "write" + sfx, color: cw, points: ratePoints(s.map((x) => ({ ts: x.ts, w: x.wchar - x.sock_tx })), "w") },
      { label: "read" + sfx, color: cr, points: ratePoints(s.map((x) => ({ ts: x.ts, r: x.rchar - x.sock_rx })), "r") }];
    return [...disk(primary, "", C_BLUE, C_TERRA),
    ...(verify.length ? disk(verify, " (verify)", C_GREEN, C_GOLD) : [])];
  }, { ...opts, title: "Disk throughput", fmtY: fmtRate, zeroFill: true });
  ncChart(chartsEl, async () => {
    const { primary, verify } = split((await fetchJobMetrics(jobId))?.samples || []);
    const net = (s, sfx, ci, co) => [
      { label: "in" + sfx, color: ci, points: ratePoints(s, "sock_rx") },
      { label: "out" + sfx, color: co, points: ratePoints(s, "sock_tx") }];
    return [...net(primary, "", C_BLUE, C_TERRA),
    ...(verify.length ? net(verify, " (verify)", C_GREEN, C_GOLD) : [])];
  }, { ...opts, title: "Network throughput", fmtY: fmtRate, zeroFill: true });
  ncChart(chartsEl, async () => {
    const { primary, verify } = split((await fetchJobMetrics(jobId))?.samples || []);
    return [{ label: "cpu", color: C_BLUE, points: ratePoints(primary, "cpu_seconds") },
    ...(verify.length ? [{ label: "cpu (verify)", color: C_GREEN, points: ratePoints(verify, "cpu_seconds") }] : [])];
  }, { ...opts, title: "CPU", fmtY: fmtCores, zeroFill: true });
  ncChart(chartsEl, async () => {
    const { primary, verify } = split((await fetchJobMetrics(jobId))?.samples || []);
    const rss = (s) => s.filter((x) => x.rss_bytes != null).map((x) => ({ x: Date.parse(x.ts), y: x.rss_bytes }));
    return [{ label: "rss", color: C_BLUE, points: rss(primary) },
    ...(verify.length ? [{ label: "rss (verify)", color: C_GREEN, points: rss(verify) }] : [])];
  }, { ...opts, title: "Memory (RSS)", fmtY: fmtBytes });
}

/* Open a job's detail on its owning server (from an all-servers list): repoint
 * the active server (scope stays "__all__") so the per-server job-detail view
 * fetches the right backend, then navigate. */
window.openJob = (server, id) => {
  focusServer(server);
  location.hash = `#/jobs/${encodeURIComponent(id)}`;
};
