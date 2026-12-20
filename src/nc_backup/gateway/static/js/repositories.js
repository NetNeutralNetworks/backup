/* ---------------- repositories ---------------- */

import { availableServers } from "./state.js";
import {
  $,
  api,
  cachedApi,
  esc,
  escJs,
  fanoutCtxHtml,
  fleet,
  fmtBytes,
  fmtRate,
  fmtTime,
  focusServer,
  gatePerms,
  isAllScope,
  main,
  serverCtxHtml,
  sinceQ,
  srvChip,
  toast,
  usageClass,
  vmCell,
  vmShort,
} from "./core.js";
import { C_TERRA, ncChart, ratePoints } from "./charts.js";
import { openModal, serverOptionsHtml, wireForm } from "./components.js";
import { route } from "./main.js";

/* Usage bar + used/free line for a repository. */
function repoUsage(r) {
  const pct = r.total_bytes ? Math.round((r.used_bytes / r.total_bytes) * 100) : 0;
  const cls = usageClass(pct);
  return `<div class="card-value">${fmtBytes(r.total_bytes)}</div>
    <div class="bar" style="width:200px"><div class="bar-fill ${cls}" style="width:${pct}%"></div></div>
    <div class="card-sub">${fmtBytes(r.used_bytes)} used (${pct}%) · ${fmtBytes(r.free_bytes)} free</div>`;
}

/* One VM table for a repository's detail page (a VM appears in each repo it has
 * data in). */
function repoVmTable(r) {
  const rows = [...(r.vms || [])].sort((a, b) => (b.used_bytes || 0) - (a.used_bytes || 0));
  const maxUsed = Math.max(1, ...rows.map((v) => v.used_bytes || 0));
  const clusterCell = (v) =>
    v.orphan ? `orphan${v.cluster ? ` · was ${v.cluster}` : ""}` : (v.cluster || "");
  return `<div class="panel">${rows.length ? `<table>
    <thead><tr><th>VM</th><th>Cluster</th><th>Chains</th><th>Points</th><th>Newest backup</th><th>Used</th></tr></thead>
    <tbody>${rows.map((v) => `
      <tr class="clickable" data-vm="${esc(v.uuid)}" onclick="location.hash='#/vms/${escJs(v.uuid)}'">
        <td>${vmCell(v.name, v.uuid)}</td>
        <td>${esc(clusterCell(v))}</td>
        <td>${v.chains}</td>
        <td>${v.points}</td>
        <td class="small">${fmtTime(v.newest)}</td>
        <td><div class="usage-cell">
          <div class="bar"><div class="bar-fill" style="width:${Math.round(((v.used_bytes || 0) / maxUsed) * 100)}%"></div></div>
          <span>${fmtBytes(v.used_bytes || 0)}</span>
        </div></td>
      </tr>`).join("")}</tbody></table>` : `<div class="empty">no backups in this repository</div>`}</div>`;
}

/* Open a repository's detail on its owning server (no-op per-server). */
window.openRepo = (server, name) => {
  focusServer(server);
  location.hash = `#/repositories/${encodeURIComponent(name)}`;
};

/* Repository cards for the current scope, normalized to one shape: the repo
 * config + usage tagged with its owning server. Repositories aren't in the
 * fleet cache, so all-scope is a live shared fan-out; per-server is one call.
 * Errors come back as `{server, error}` rows and render as an error card. */
async function loadRepositories(refresh) {
  const q = refresh ? "?refresh=true" : "";
  if (!isAllScope()) {
    const repos = await api(`/repositories${q}`)
      .then((d) => d.repositories || [])
      .catch(() => []);
    return repos;
  }
  const results = await fleet(`/repositories${q}`).then((d) => d.servers || []);
  return results.flatMap((r) =>
    r.error
      ? [{ server: r.server_id, error: r.error }]
      : (r.repositories || []).map((repo) => ({ server: r.server_id, ...repo }))
  );
}

export async function renderRepositories(opts = {}) {
  const allScope = isAllScope();
  const repos = await loadRepositories(opts.refresh);

  // Mutations always target the repository's own server, so the action buttons
  // carry it; per-server rows have no `server` and focusServer() no-ops.
  const repoCard = (r) => r.error
    ? `<div class="card">${srvChip(r.server)}
        <div class="status-err small">${esc(r.error)}</div></div>`
    : `<div class="card clickable repo-card" data-repo="${esc(r.name)}" data-server="${esc(r.server || "")}">
    <div class="card-label">${r.server ? srvChip(r.server) + " " : ""}${r.default ? '<span class="repo-default" title="default">✓</span> ' : ""}${esc(r.name)}</div>
    ${repoUsage(r)}
    <div class="card-sub mono small">${esc(r.dir)}</div>
    <div class="card-actions">
      <button data-perm="config.admin" data-action="edit" data-repo="${esc(r.name)}">Edit</button>
      <button class="danger" data-perm="config.admin" data-action="remove" data-repo="${esc(r.name)}">Remove</button>
    </div>
  </div>`;

  main.innerHTML = `
    <div class="toolbar"><h1>Repositories</h1><span class="spacer"></span>
      <button id="repo-refresh-btn">Refresh</button>
      <button id="cleanup-btn">Retention cleanup…</button>
      <button class="primary" data-perm="config.admin" id="repo-add-btn">Add repository</button></div>
    ${allScope ? fanoutCtxHtml() : serverCtxHtml()}
    ${repos.length ? `<div class="cards">${repos.map(repoCard).join("")}</div>`
      : `<div class="empty">no backup repository configured</div>`}`;

  $("#cleanup-btn").addEventListener("click", cleanupDialog);
  $("#repo-refresh-btn")?.addEventListener("click", (e) => {
    e.target.disabled = true;
    e.target.textContent = "Refreshing…";
    renderRepositories({ refresh: true });
  });
  $("#repo-add-btn")?.addEventListener("click", () =>
    repositoryEditDialog(null, { pickServer: allScope }));
  main.querySelectorAll(".repo-card").forEach((card) => {
    card.addEventListener("click", (e) => {
      const server = card.dataset.server;
      const btn = e.target.closest("[data-action]");
      if (btn) {  // Edit/Remove — don't navigate
        e.stopPropagation();
        focusServer(server);
        const r = repos.find((x) => x.name === btn.dataset.repo
          && (!server || !x.server || x.server === server));
        if (btn.dataset.action === "edit") repositoryEditDialog(r);
        else repositoryRemoveDialog(r);
        return;
      }
      openRepo(server, card.dataset.repo);
    });
  });
  gatePerms();  // repository writes need config.admin (UX only)
}

export async function renderRepositoryDetail(name) {
  const r = await api(
    `/repositories/${encodeURIComponent(name)}?vms=true`
  ).catch(() => null);
  if (!r) {
    main.innerHTML = `<div class="toolbar"><a href="#/repositories" class="muted">← Repositories</a></div>
      <div class="empty">unknown repository '${esc(name)}'</div>`;
    return;
  }
  const actions = `
    <button data-perm="config.admin" id="repo-edit-btn">Edit</button>
    ${r.default ? "" : `<button data-perm="config.admin" id="repo-default-btn">Set as default</button>`}
    <button class="danger" data-perm="config.admin" id="repo-remove-btn">Remove</button>`;
  main.innerHTML = `
    <div class="toolbar">
      <a href="#/repositories" class="muted" style="margin-right:12px">← Repositories</a>
      <h1>${r.default ? '<span class="repo-default" title="default">✓</span> ' : ""}${esc(r.name)}</h1>
      ${r.vms_as_of ? `<span class="muted small" style="margin-left:12px">per-VM as of ${fmtTime(r.vms_as_of)}</span>` : ""}
      <span class="spacer"></span>${actions}</div>
    <div class="cards"><div class="card">
      ${repoUsage(r)}
      <div class="card-sub mono small">${esc(r.dir)}</div>
      <div class="card-sub">max concurrent backups: ${r.max_concurrent}</div>
    </div></div>
    <h2>Trends</h2>
    <div class="panel chart-grid" id="repo-metrics"><div class="empty">loading…</div></div>
    <h2>VMs <span class="muted small">— hover a row to highlight its usage above</span></h2>
    ${repoVmTable(r)}`;
  loadRepoChart(r.name, r.vms);
  main.querySelectorAll("[data-vm]").forEach((row) => {
    row.addEventListener("mouseenter", () => highlightRepoSeries(row.dataset.vm));
    row.addEventListener("mouseleave", () => highlightRepoSeries(null));
  });
  $("#repo-edit-btn")?.addEventListener("click", () => repositoryEditDialog(r));
  $("#repo-remove-btn")?.addEventListener("click", () => repositoryRemoveDialog(r));
  $("#repo-default-btn")?.addEventListener("click", () => setDefaultRepository(r.name));
  gatePerms();
}

/* Add (POST) or edit (PUT) a repository. On edit the name is fixed (it keys the
 * URL and VMs reference it); dir + max_concurrent are editable. Admin only.
 * opts.pickServer (all-scope add): choose the backup server it lands on. */
function repositoryEditDialog(repo, opts = {}) {
  const isNew = !repo;
  const pick = isNew && opts.pickServer && availableServers.length > 1;
  const backdrop = openModal(isNew ? "Add repository" : `Edit repository ${repo.name}`, `
    ${pick
      ? `<label class="field"><span>Server</span>
          <select id="r-server">${serverOptionsHtml()}</select></label>`
      : ""}
    ${isNew
      ? `<label class="field"><span>Name</span>
          <input type="text" id="r-name" class="mono" placeholder="primary" autocomplete="off"></label>`
      : `<label class="field"><span>Name (fixed)</span><span class="mono">${esc(repo.name)}</span></label>`}
    <label class="field"><span>Directory (absolute path)</span>
      <input type="text" id="r-dir" class="mono" placeholder="/mnt/backup" value="${esc(repo?.dir || "")}"></label>
    <label class="field"><span>Max concurrent backups</span>
      <input type="number" id="r-max" step="1" min="1" value="${esc(repo?.max_concurrent ?? 4)}"></label>
    <div class="form-error" id="r-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>${isNew ? "Add repository" : "Save"}</button>
    </div>`);
  wireForm(backdrop, async () => {
    const name = isNew ? $("#r-name", backdrop).value.trim() : repo.name;
    const dir = $("#r-dir", backdrop).value.trim();
    const maxRaw = $("#r-max", backdrop).value;
    if (!name) throw new Error("name is required");
    if (!dir) throw new Error("directory is required");
    const body = { name, dir, max_concurrent: Number(maxRaw) };
    if (pick) focusServer($("#r-server", backdrop).value);
    if (isNew) await api("/repositories", { method: "POST", body });
    else await api(`/repositories/${encodeURIComponent(name)}`, { method: "PUT", body });
    backdrop.remove();
    toast(`repository ${name} ${isNew ? "added" : "saved"}`, "success");
    route();
  });
}

function repositoryRemoveDialog(repo) {
  const backdrop = openModal(`Remove repository ${repo.name}`, `
    <p class="muted">Removes the repository from the configuration. On-disk backups
    under <span class="mono">${esc(repo.dir)}</span> are <b>not</b> deleted, but they
    become unmanaged (not browsable or restorable) until re-added.</p>
    <div class="form-error" id="r-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go>Remove</button>
    </div>`);
  wireForm(backdrop, async () => {
    await api(`/repositories/${encodeURIComponent(repo.name)}`, { method: "DELETE" });
    backdrop.remove();
    toast(`repository ${repo.name} removed`, "success");
    location.hash = "#/repositories";
    route();  // in case we were already on the list
  });
}

async function setDefaultRepository(name) {
  try {
    await api(`/repositories/${encodeURIComponent(name)}/default`, { method: "PUT" });
    toast(`default repository set to ${name}`, "success");
    route();
  } catch (err) {
    toast(err.message, "error");
  }
}

/* Retention cleanup: show the dry run first, delete only on confirmation. */
async function cleanupDialog() {
  const backdrop = openModal("Retention cleanup", `<p class="muted">computing dry run…</p>`);
  let preview;
  try {
    preview = await api("/cleanup", { method: "POST" }); // dry run by default
  } catch (err) {
    $(".modal-body", backdrop).innerHTML = `<div class="form-error">${esc(err.message)}</div>
      <div class="modal-actions"><button data-cancel>Close</button></div>`;
    wireForm(backdrop);
    return;
  }
  if (!backdrop.isConnected) return;
  const total = preview.vms.reduce((n, v) => n + v.chains.length, 0);
  $(".modal-body", backdrop).innerHTML = `
    <p class="muted small">Applies each VM's effective retention (override else the backup
    default) to whole chains. The newest functional chain of a VM is never deleted.
    Orphans are untouched — prune those individually.</p>
    ${total ? `
      <span class="field-label">Would delete ${total} chain${total === 1 ? "" : "s"}:</span>
      <div class="domain-list">
        ${preview.vms.map((v) => `
          <div style="margin-bottom:8px">
            <b>${esc(v.name || v.uuid.slice(0, 8))}</b>
            <span class="muted small">(${esc(v.cluster)} · keep ${v.policy.count} ${esc(v.policy.unit)})</span><br>
            ${v.chains.map((c) => `<span class="mono small">${esc(c.rotation)}/${esc(c.chain)} · ${fmtBytes(c.size_bytes)}</span>`).join("<br>")}
          </div>`).join("")}
      </div>`
      : `<p>Nothing to delete — all chains are within retention.</p>`}
    <div class="form-error" id="cl-error"></div>
    <div class="modal-actions">
      <button data-cancel>Close</button>
      <button class="danger" data-go ${total ? "" : "disabled"}>Delete ${total} chain${total === 1 ? "" : "s"}</button>
    </div>`;
  wireForm(backdrop, async () => {
    const result = await api("/cleanup?force=true", { method: "POST" });
    backdrop.remove();
    const deleted = result.vms.reduce((n, v) => n + v.chains.length, 0);
    const busy = result.skipped_busy.length;
    toast(`retention cleanup: ${deleted} chain${deleted === 1 ? "" : "s"} deleted${busy ? `, ${busy} VM(s) skipped (busy)` : ""}`, "success");
    route();
  });
}

// The repository usage (stacked) ECharts instance, so a table-row hover can
// highlight the matching VM band via dispatchAction (see highlightRepoSeries).
let repoUsageInst = null;

/* Repository charts: usage over time (stacked per VM) + per-device throughput
 * and IOPS for the disk backing the repository. */
function loadRepoChart(name, vms) {
  const el = document.getElementById("repo-metrics");
  if (!el) return;
  el.innerHTML = "";
  repoUsageInst = null;
  const list = vms || [];
  ncChart(el, async (since) => {
    const s = sinceQ(since, "&");
    const results = await Promise.all(list.map((v) =>
      cachedApi(`/metrics/repositories/vms?uuid=${encodeURIComponent(v.uuid)}&repository=${encodeURIComponent(name)}${s}`)
        .catch(() => ({ samples: [] }))));
    // Samples are change-deduped: each row's value persists until the next
    // one. Resample every VM onto the union time grid with carry-forward so
    // the bands are continuous over the whole window and stack correctly
    // (ECharts stacks by data index, so all series need aligned x values).
    const perVm = list.map((_, i) => (results[i].samples || [])
      .map((p) => ({ x: Date.parse(p.ts), y: p.used_bytes }))
      .sort((a, b) => a.x - b.x));
    const grid = [...new Set(perVm.flat().map((p) => p.x))].sort((a, b) => a - b);
    grid.push(Date.now()); // trailing edge: the values still hold now
    return list
      .map((v, i) => {
        const pts = perVm[i];
        if (!pts.length) return null;
        let j = 0, last = 0;
        return {
          key: v.uuid,
          label: vmShort(v.uuid),
          points: grid.map((x) => {
            while (j < pts.length && pts[j].x <= x) last = pts[j++].y;
            return { x, y: last }; // 0 before the VM's first sample
          }),
        };
      })
      .filter(Boolean);
  }, {
    title: "Usage over time (per VM)", defaultRange: 604800, fmtY: fmtBytes,
    type: "stacked", connectGaps: true, live: true, kind: "repository",
    onInit: (inst) => { repoUsageInst = inst; }
  });

  // Per-device throughput + IOPS (raw cumulative counters → client rates).
  // Hidden when the repository is on network storage (no local block device).
  const ioLoader = (fields) => async (since) => {
    const d = await cachedApi(`/metrics/repositories/io?repository=${encodeURIComponent(name)}${sinceQ(since, "&")}`)
      .catch(() => null);
    if (!d || !d.block_io || !(d.samples || []).length) return [];
    return fields.map((f) => ({ label: f.label, color: f.color, points: ratePoints(d.samples, f.field) }));
  };
  ncChart(el, ioLoader([
    { field: "read_bytes", label: "read" },
    { field: "write_bytes", label: "write", color: C_TERRA },
  ]), {
    titleHtml: "Repository throughput <span class='muted small'>(disk)</span>",
    defaultRange: 3600, fmtY: fmtRate, zeroFill: true, live: true, kind: "host_detail"
  });
  ncChart(el, ioLoader([
    { field: "reads", label: "read" },
    { field: "writes", label: "write", color: C_TERRA },
  ]), {
    titleHtml: "Repository IOPS <span class='muted small'>(disk)</span>",
    defaultRange: 3600, fmtY: (v) => `${Math.round(v)}/s`, zeroFill: true,
    live: true, kind: "host_detail"
  });
}

/* Emphasize one VM's band in the repository usage chart (null = clear). The
 * series carry the VM uuid as their id (see buildTimeOption). */
function highlightRepoSeries(uuid) {
  if (!repoUsageInst) return;
  if (uuid) repoUsageInst.dispatchAction({ type: "highlight", seriesId: uuid });
  else repoUsageInst.dispatchAction({ type: "downplay" });
}
