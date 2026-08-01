/* ---------------- dashboard ---------------- */

import { currentServer, liveCharts, vmNames } from "./state.js";
import {
  $,
  cachedApi,
  debounce,
  esc,
  fleet,
  fmtBytes,
  fmtPct,
  fmtTime,
  indexVmNames,
  isAllScope,
  main,
  scopeContextHtml,
  serverCtxHtml,
  sinceQ,
  sumRepoBytes,
  usageClass,
  vmCell,
} from "./core.js";
import { bySrvSeries, fmtSecs, ncChart, svgGauge } from "./charts.js";
import { openFleetStream } from "./live.js";
import { connectFleetMetricsStream } from "./metrics.js";
import { srvCell, srvHead } from "./vms.js";
import { jobsTable } from "./jobs.js";
import { onCleanup } from "./main.js";

/* Dashboard: health overview for the current scope, one code path for both.
 * Data comes from the gateway's fleet endpoints (cache / shared fan-out),
 * scoped to the active server in per-server view. All-scope adds the
 * server-liveness card; per-server adds the host CPU/memory gauges, which
 * have no fleet scalar. */
export async function renderDashboard() {
  const all = isAllScope();
  const RECENT = 12;
  const monthAgo = new Date(Date.now() - 2592000 * 1000).toISOString();
  // Fleet query string, scoped to the active server in per-server view.
  const q = (params = {}) => {
    const p = new URLSearchParams(params);
    if (!all) p.set("servers", currentServer);
    const s = p.toString();
    return s ? `?${s}` : "";
  };
  const [servers, vms, sched, jobsData, success, repos] = await Promise.all([
    all ? fleet("/servers").then((d) => d.servers || []).catch(() => []) : [],
    fleet(`/vms${q()}`).then((d) => d.vms || []).catch(() => null),
    fleet(`/schedules${q()}`).catch(() => ({ recurring: [], oneoff: [] })),
    fleet(`/jobs${q({ limit: RECENT })}`).catch(() => ({ jobs: [], as_of: {} })),
    fleet(`/metrics/success${q({ since: monthAgo })}`).then((d) => d.samples || []).catch(() => []),
    fleet(`/metrics/repositories${q({ since: monthAgo })}`).then((d) => d.repos || []).catch(() => []),
  ]);
  indexVmNames(vms || []);  // job/schedule rows label VMs by name

  // Servers card (all-scope): "stale" if ingest never reconciled it, or its
  // last reconcile errored — the same signal the connected/cached badge uses.
  const stale = servers.filter((s) => !s.reconciled_at || s.reconcile_ok === false).length;
  const up = servers.length - stale;
  const srvClass = stale ? (up === 0 ? "status-err" : "status-warn") : "";

  // Storage + days-until-full, from the repo snapshots.
  const stor = sumRepoBytes(repos, (r) => r.latest);
  const storPct = stor.total ? Math.round((100 * stor.used) / stor.total) : null;
  const daysList = repos.map((r) => r.days_until_full).filter((d) => d != null);
  const soonestFull = daysList.length ? Math.round(Math.min(...daysList)) : null;
  const fullClass = soonestFull != null ? (soonestFull < 30 ? "status-err" : soonestFull < 90 ? "status-warn" : "") : "";

  // Backup success over the recent window.
  const okSum = success.reduce((a, s) => a + (s.succeeded || 0), 0);
  const totSum = success.reduce((a, s) => a + (s.total || 0), 0);
  const successPct = totSum ? Math.round((100 * okSum) / totSum) : null;
  const successClass = totSum && okSum < totSum ? (okSum / totSum < 0.9 ? "status-err" : "status-warn") : "";

  // Scheduled VMs + soonest run.
  const scheduledN = (sched.recurring || []).length;
  const soonestRun = soonestScheduledRun(sched);

  main.innerHTML = `
    <div class="pagehead"><h1>Dashboard</h1><div class="sub">${all ? "Health across all backup servers" : "Health of the selected backup server"}</div></div>
    ${all ? scopeContextHtml(jobsData.as_of) : serverCtxHtml()}
    <div class="cards">
      ${all ? `<div class="card">
        <div class="card-label">Servers</div>
        <div class="card-value ${srvClass}">${up}<span class="muted small"> / ${servers.length}</span></div>
        <div class="card-sub">${stale ? `${stale} stale or unreachable` : "all reconciling"}</div>
      </div>` : ""}
      ${protectionCardHtml(vms)}
      ${all ? "" : `<div class="card">
        <div class="card-label">CPU</div>
        <div class="gauge-wrap" id="g-cpu">${svgGauge(0)}</div>
      </div>
      <div class="card">
        <div class="card-label">Memory</div>
        <div class="gauge-wrap" id="g-mem">${svgGauge(0)}</div>
      </div>`}
      <div class="card">
        <div class="card-label">${all ? "Fleet storage" : "Storage"}</div>
        <div class="card-value">${storPct != null ? `${storPct}% used` : "—"}</div>
        <div class="bar" style="width:180px"><div class="bar-fill ${usageClass(storPct)}" style="width:${storPct || 0}%"></div></div>
        <div class="card-sub">${stor.total ? `${fmtBytes(stor.free)} free of ${fmtBytes(stor.total)}` : "no repositories reporting"}</div>
      </div>
      <div class="card">
        <div class="card-label">Days until full</div>
        <div class="card-value ${fullClass}">${soonestFull != null ? soonestFull : "∞"}</div>
        <div class="card-sub">soonest repository</div>
      </div>
      <div class="card">
        <div class="card-label">Backup success</div>
        <div class="card-value ${successClass}">${successPct != null ? `${successPct}%` : "—"}</div>
        <div class="card-sub">${totSum ? `${okSum}/${totSum} recent backups` : "no backups recorded yet"}</div>
      </div>
      <div class="card">
        <div class="card-label">Scheduled</div>
        <div class="card-value">${scheduledN}<span class="muted small"> VM${scheduledN === 1 ? "" : "s"}</span></div>
        <div class="card-sub">${soonestRun ? `next run ${fmtTime(soonestRun)}` : "no upcoming runs"}</div>
      </div>
    </div>

    <div class="panel">
      <div class="metric-head"><h3>Trends</h3></div>
      <div class="chart-grid" id="dash-metrics"></div>
    </div>

    <div class="dash-grid">
      <div class="panel">
        <h3>Recent activity</h3><div class="panel-sub">latest ${RECENT} jobs${all ? " across all servers" : ""} · live</div>
        <div class="table-wrap" id="recent-jobs"></div>
      </div>
      <div class="panel">
        <h3>Next scheduled runs</h3><div class="panel-sub">soonest 10${all ? " across all servers" : ""}</div>
        <div class="table-wrap" id="next-runs"></div>
      </div>
    </div>`;

  // Trends: kept live by the fleet metrics relay in all-scope, by the active
  // server's metrics stream (connected at boot / server switch) otherwise.
  loadDashboardTrends(repos);
  if (all) {
    onCleanup(connectFleetMetricsStream());
  } else {
    loadDashboardStats();
    liveCharts.push({ draw: loadDashboardStats, live: true, kind: "host" });
  }

  // Next scheduled runs: recurring next_run + pending one-off run_at, soonest 10.
  const upcoming = [
    ...(sched.recurring || []).map((r) => ({ server_id: r.server_id, uuid: r.uuid, at: r.next_run })),
    ...(sched.oneoff || []).filter((o) => o.status !== "cancelled")
      .map((o) => ({ server_id: o.server_id, uuid: o.uuid, at: o.run_at })),
  ].filter((r) => r.at && Date.parse(r.at) >= Date.now()).sort((a, b) => a.at.localeCompare(b.at)).slice(0, 10);
  const nextEl = $("#next-runs");
  if (nextEl) {
    nextEl.innerHTML = upcoming.length
      ? `<table><thead><tr>${srvHead(all)}<th>VM</th><th>Next run</th></tr></thead><tbody>${upcoming.map((r) => `
          <tr class="clickable" onclick="openVm('${esc(r.server_id)}','${esc(r.uuid)}')">
            ${srvCell(all ? r.server_id : null)}
            <td>${vmCell(vmNames[r.uuid], r.uuid)}</td>
            <td class="small">${fmtTime(r.at)}</td></tr>`).join("")}</tbody></table>`
      : `<div class="empty">no upcoming runs</div>`;
  }

  // Recent activity: one live-updating list fed by the (scoped) fleet job
  // stream — deltas upsert in place by (server, id), newest-first, trimmed.
  let rows = jobsData.jobs || [];
  const paintRows = () => {
    const panel = $("#recent-jobs");
    if (panel) panel.innerHTML = jobsTable(rows, { showServer: all });
  };
  const drawRows = debounce(paintRows, 200);
  paintRows();
  onCleanup(openFleetStream(`/jobs/stream${q()}`, (ev) => {
    if (!ev.job?.id) return;
    if (ev.job.uuid && ev.job.name) vmNames[ev.job.uuid] = ev.job.name;
    const j = { ...ev.job, server_id: ev.server_id };
    const i = rows.findIndex((r) => r.server_id === j.server_id && r.id === j.id);
    if (i >= 0) rows[i] = { ...rows[i], ...j };
    else {
      rows.unshift(j);
      rows.sort((a, b) => (b.created_at || "").localeCompare(a.created_at || ""));
      if (rows.length > RECENT) rows.length = RECENT;
    }
    drawRows();
  }));
}

/* "VMs protected" KPI card, shared by both dashboard scopes. `vmRows` are
 * fleet-cache /vms rows (per-server scope passes its own server's rows);
 * null means the cache couldn't be read — show "—" rather than a false 0. */
function protectionCardHtml(vmRows) {
  if (vmRows == null) return `<div class="card">
      <div class="card-label">VMs protected</div>
      <div class="card-value">—</div>
      <div class="card-sub">protection status unavailable</div>
    </div>`;
  const atRisk = vmRows.filter((v) =>
    !v.last_backup_at || v.last_backup_status === "failed" || v.last_backup_status === "interrupted").length;
  const protectedN = vmRows.length - atRisk;
  return `<div class="card">
      <div class="card-label">VMs protected</div>
      <div class="card-value ${atRisk ? "status-warn" : ""}">${protectedN}<span class="muted small"> / ${vmRows.length}</span></div>
      <div class="card-sub">${atRisk ? `${atRisk} at risk` : "all have a recent backup"}</div>
    </div>`;
}

/* Soonest upcoming run across a schedules payload: min of recurring `next_run`
 * and pending one-off `run_at`. Returns an ISO string or null. */
function soonestScheduledRun(sched) {
  const times = [
    ...(sched.recurring || []).map((r) => r.next_run),
    ...(sched.oneoff || []).filter((o) => o.status !== "cancelled").map((o) => o.run_at),
  ].filter(Boolean).filter((t) => Date.parse(t) >= Date.now());
  return times.length ? times.sort()[0] : null;
}

/* Live host CPU/memory gauges + aggregate repository totals on the dashboard. */
/* Host CPU/memory gauges (per-server dashboard), redrawn on each host tick. */
async function loadDashboardStats() {
  const cpuEl = document.getElementById("g-cpu");
  const memEl = document.getElementById("g-mem");
  if (!cpuEl && !memEl) return;
  const since = new Date(Date.now() - 600000).toISOString();
  const host = await cachedApi(`/metrics/host?since=${encodeURIComponent(since)}`)
    .catch(() => ({ samples: [] }));
  const last = (host.samples || []).slice(-1)[0];
  if (last && cpuEl && last.cpu_percent != null) cpuEl.innerHTML = svgGauge(last.cpu_percent);
  if (last && memEl && last.mem_total_bytes) {
    memEl.innerHTML = svgGauge(100 * last.mem_used_bytes / last.mem_total_bytes,
      { center: fmtBytes(last.mem_used_bytes) });
  }
}

/* Bucket width for success-rate series: ~1 bucket per minute of window, ≥1h. */
function successBucket(since) {
  const secs = since ? Math.round((Date.now() - Date.parse(since)) / 1000) : null;
  return secs ? Math.max(3600, Math.round(secs / 60)) : 86400;
}

/* All-scope trend loaders (fleet cache), shared by the dashboard and the
 * Metrics page: one series per server. */
export async function fleetSuccessLoader(since) {
  const d = await fleet(`/metrics/success?bucket=${successBucket(since)}${sinceQ(since, "&")}`);
  return bySrvSeries(d.samples, (s) => ({ x: Date.parse(s.ts), y: s.total ? Math.round((100 * s.succeeded) / s.total) : null }));
}
export function fleetBackupsLoader(field, limit = 1000) {
  return async (since) => {
    const d = await fleet(`/metrics/backups?kind=backup&limit=${limit}${sinceQ(since, "&")}`);
    return bySrvSeries(d.samples, (s) => ({ x: Date.parse(s.ts), y: s[field] }));
  };
}

/* Dashboard trend charts: backup success rate, repository usage growth, and
 * backup duration — real trends over days, not the momentary throughput.
 * `repos` are fleet /metrics/repositories rows (used for the stacked bands). */
function loadDashboardTrends(repos) {
  const el = document.getElementById("dash-metrics");
  if (!el) return;
  el.innerHTML = "";

  // All-scope: overlay one series per server from the fleet cache (host/repo
  // volume metrics aren't mirrored, so only backup-level trends aggregate).
  if (isAllScope()) {
    ncChart(el, fleetSuccessLoader, { title: "Backup success rate", defaultRange: 2592000, fmtY: fmtPct });
    ncChart(el, fleetBackupsLoader("duration_seconds", 500), { title: "Backup duration", defaultRange: 2592000, fmtY: fmtSecs });
    return;
  }

  // Backup success rate over time (bucketed server-side from jobs.db).
  ncChart(el, async (since) => {
    const q = `?bucket=${successBucket(since)}${sinceQ(since, "&")}`;
    const d = await cachedApi(`/metrics/success/series${q}`).catch(() => ({ samples: [] }));
    return [{
      label: "success rate",
      points: (d.samples || []).filter((s) => s.total)
        .map((s) => ({ x: Date.parse(s.ts), y: Math.round((100 * s.succeeded) / s.total) })),
    }];
  }, { title: "Backup success rate", defaultRange: 2592000, fmtY: fmtPct, live: true, kind: "summary" });

  // Repository usage growth — one stacked band per repository (one bulk call).
  const list = repos || [];
  ncChart(el, async (since) => {
    const d = await cachedApi(`/metrics/repositories/series${sinceQ(since)}`)
      .catch(() => ({ repositories: [] }));
    const byName = new Map((d.repositories || []).map((r) => [r.repository, r.samples || []]));
    return list.map((r) => ({
      key: r.repository,
      label: r.repository,
      points: (byName.get(r.repository) || []).map((s) => ({ x: Date.parse(s.ts), y: s.used_bytes })),
    })).filter((s) => s.points.length);
  }, {
    title: "Repository usage", defaultRange: 2592000, fmtY: fmtBytes,
    type: "stacked", connectGaps: true, live: true, kind: "repository"
  });

  // Backup duration trend across all VMs.
  ncChart(el, async (since) => {
    const d = await cachedApi(`/metrics/backups?kind=backup&limit=200${sinceQ(since, "&")}`)
      .catch(() => ({ samples: [] }));
    const pts = (d.samples || []).filter((s) => s.duration_seconds != null)
      .map((s) => ({ x: Date.parse(s.ts), y: s.duration_seconds }))
      .sort((a, b) => a.x - b.x);
    return [{ label: "duration", points: pts }];
  }, { title: "Backup duration", defaultRange: 2592000, fmtY: fmtSecs, live: true, kind: "summary" });
}
