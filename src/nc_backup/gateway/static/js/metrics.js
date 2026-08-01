/* ---------------- metrics / reports page ---------------- */

import { vmNames } from "./state.js";
import {
  $,
  api,
  cachedApi,
  esc,
  fanoutCtxHtml,
  fleetCached,
  fmtBytes,
  fmtCores,
  fmtPct,
  fmtRate,
  fmtTime,
  isAllScope,
  loadVmNames,
  main,
  serverCtxHtml,
  serverLabel,
  sinceQ,
  sumRepoBytes,
  usageClass,
  vmCell,
} from "./core.js";
import { C_GOLD, C_GREEN, C_TERRA, bySrvSeries, fmtSecs, ncChart, ratePoints } from "./charts.js";
import { scheduleLiveRedraw } from "./live.js";
import { fleetBackupsLoader, fleetSuccessLoader } from "./dashboard.js";
import { onCleanup } from "./main.js";

/* Cross-server metrics: only backup-level series are mirrored to the fleet
 * cache, so the all-scope page shows those (one line per server) and points at
 * a single server for host/device/repository metrics. */
/* Fleet capacity summary card row, from the per-server repo `latest` snapshots. */
function fleetRepoSummaryHtml(repos) {
  const tot = sumRepoBytes(repos, (r) => r.latest);
  const pct = tot.total ? Math.round((100 * tot.used) / tot.total) : null;
  const days = (repos || []).map((r) => r.days_until_full).filter((d) => d != null);
  const soonest = days.length ? Math.round(Math.min(...days)) : null;
  const barClass = usageClass(pct);
  return `<div class="cards">
    <div class="card">
      <div class="card-label">Fleet storage</div>
      <div class="card-value">${pct != null ? `${pct}% used` : "—"}</div>
      <div class="bar" style="width:180px"><div class="bar-fill ${barClass}" style="width:${pct || 0}%"></div></div>
      <div class="card-sub">${tot.total ? `${fmtBytes(tot.free)} free of ${fmtBytes(tot.total)}` : "no repositories reporting"}</div>
    </div>
    <div class="card">
      <div class="card-label">Days until full</div>
      <div class="card-value">${soonest != null ? soonest : "—"}</div>
      <div class="card-sub">soonest across all repositories</div>
    </div>
  </div>`;
}

/* Live SSE relay for the all-scope Metrics page: the gateway multiplexes each
 * backend's /metrics/stream. Each event {server_id, type, data} just triggers a
 * (throttled, per-type) redraw of the matching live charts, which re-read via
 * fleetCached — so a 3s host tick doesn't fan out on every sample. */
export function connectFleetMetricsStream() {
  const src = new EventSource("/fleet/metrics/stream");
  const last = {};
  src.onmessage = (msg) => {
    let ev;
    try { ev = JSON.parse(msg.data); } catch { return; }
    const now = Date.now();
    if (now - (last[ev.type] || 0) < 8000) return;  // throttle re-fetch triggers
    last[ev.type] = now;
    scheduleLiveRedraw(ev.type);
  };
  return () => { try { src.close(); } catch { /* ignore */ } };
}

async function renderMetricsAll() {
  main.innerHTML = `
    <div class="pagehead"><h1>Metrics</h1><div class="sub">Across all backup servers.</div></div>
    ${fanoutCtxHtml()}
    <div class="callout">Per-device disk, network and filesystem metrics are per-server —
      <strong>open a server</strong> for those.</div>
    <div id="m-repo-summary"></div>
    <h2>Backup activity</h2>
    <div class="panel chart-grid" id="m-fleet"></div>
    <h2>Backup servers <span class="muted small">— host &amp; service, live per server</span></h2>
    <div class="panel chart-grid" id="m-host-all"></div>
    <h2>Repository usage over time</h2>
    <div class="panel chart-grid" id="m-repos-all"></div>`;

  // --- Backup activity (cache-backed) ---
  const el = $("#m-fleet");
  ncChart(el, fleetSuccessLoader, { title: "Backup success rate", defaultRange: 2592000, fmtY: fmtPct });
  ncChart(el, fleetBackupsLoader("duration_seconds"), { title: "Backup duration", defaultRange: 2592000, fmtY: fmtSecs });
  ncChart(el, fleetBackupsLoader("stored_bytes"), { title: "Stored data per backup", defaultRange: 2592000, fmtY: fmtBytes });

  // --- Host + service (live fan-out, per-server overlays) ---
  const hostEl = $("#m-host-all");
  const hostField = (field) => (since) =>
    fleetCached(`/metrics/host${sinceQ(since)}`).then((d) =>
      bySrvSeries(d.samples, (s) => ({ x: Date.parse(s.ts), y: s[field] })));
  const hostOpts = { defaultRange: 300, live: true, kind: "host" };
  ncChart(hostEl, hostField("cpu_percent"), { ...hostOpts, title: "Server CPU", fmtY: fmtPct });
  ncChart(hostEl, hostField("mem_used_bytes"), { ...hostOpts, title: "Memory used", fmtY: fmtBytes });
  ncChart(hostEl, hostField("load1"), { ...hostOpts, title: "Load (1m)", fmtY: (v) => v.toFixed(2) });
  ncChart(hostEl, hostField("swap_used_bytes"), { ...hostOpts, title: "Swap used", fmtY: fmtBytes });
  ncChart(hostEl, hostField("service_cpu_percent"), { ...hostOpts, title: "Service CPU", fmtY: fmtPct });
  ncChart(hostEl, hostField("service_rss_bytes"), { ...hostOpts, title: "Service memory (RSS)", fmtY: fmtBytes });

  // --- Repositories (live fan-out; one batched call per server) ---
  const repoEl = $("#m-repos-all");
  const loadRepos = (since) => fleetCached(`/metrics/repositories${sinceQ(since)}`, 4000).then((d) => d.repos || []);
  async function drawRepoSummary() {
    const box = $("#m-repo-summary");
    if (!box) return;
    try { box.innerHTML = fleetRepoSummaryHtml(await loadRepos(null)); } catch { /* best-effort */ }
  }
  const seed = await loadRepos(new Date(Date.now() - 604800 * 1000).toISOString()).catch(() => []);
  const names = [...new Set(seed.map((r) => r.repository))].sort();
  for (const name of names) {
    ncChart(repoEl, async (since) => {
      const repos = await loadRepos(since);
      return repos.filter((r) => r.repository === name).map((r) => ({
        key: r.server_id,
        label: serverLabel(r.server_id),
        points: (r.samples || []).map((s) => ({ x: Date.parse(s.ts), y: s.used_bytes })).sort((a, b) => a.x - b.x),
      }));
    }, { title: `Repository "${name}" — used`, defaultRange: 604800, live: true, kind: "repository", fmtY: fmtBytes });
  }
  if (!names.length) repoEl.innerHTML = `<div class="empty">no repositories reporting</div>`;
  drawRepoSummary();

  // Live via the relay + a local fallback so charts still refresh if it drops.
  onCleanup(connectFleetMetricsStream());
  const poll = setInterval(() => {
    scheduleLiveRedraw("host");
    scheduleLiveRedraw("repository");
    drawRepoSummary();
  }, 20000);
  onCleanup(() => clearInterval(poll));
}

export async function renderMetrics() {
  if (isAllScope()) return renderMetricsAll();
  const [repos] = await Promise.all([
    api("/repositories").then((d) => d.repositories || []).catch(() => []),
    loadVmNames(),  // so the backup table can label VMs by name
  ]);

  main.innerHTML = `
    <div class="pagehead"><h1>Metrics</h1>
      <div class="sub">Each graph has its own time range and updates live.</div></div>
    ${serverCtxHtml()}

    <h2>Backup server</h2>
    <div class="panel chart-grid" id="m-host"></div>

    <h2>Backup service</h2>
    <div class="panel chart-grid" id="m-service"></div>

    <h2>Disks, network &amp; filesystems</h2>
    <div class="panel chart-grid" id="m-devices"></div>

    <h2>Backup throughput &amp; resources</h2>
    <div class="panel chart-grid" id="m-resources"></div>

    <h2>Repository usage over time</h2>
    <div class="panel chart-grid" id="m-repos"></div>

    <h2>Backup performance <span class="muted small">— last 20 backups</span></h2>
    <div class="panel" id="m-backups"><div class="empty">loading…</div></div>`;

  // Host scalars (backup server) — 5-minute default, live via the SSE stream.
  // Host scalars gap-break (a gap = server down), never zero-fill.
  const hostEl = $("#m-host");
  const hostLoader = (fields) => async (since) => {
    const d = await cachedApi(`/metrics/host${sinceQ(since)}`);
    return fields.map((f) => ({
      label: f.label,
      color: f.color,
      points: (d.samples || []).filter((s) => s[f.field] != null)
        .map((s) => ({ x: Date.parse(s.ts), y: s[f.field] })),
    }));
  };
  const hostOpts = { defaultRange: 300, live: true, kind: "host" };
  ncChart(hostEl, hostLoader([
    { field: "cpu_percent", label: "busy" },
    { field: "iowait_percent", label: "iowait", color: C_TERRA },
  ]), { ...hostOpts, title: "Server CPU", fmtY: fmtPct });
  ncChart(hostEl, hostLoader([
    { field: "mem_used_bytes", label: "used" },
    { field: "mem_cached_bytes", label: "cache", color: C_GOLD },
  ]), { ...hostOpts, title: "Server memory", fmtY: fmtBytes });
  ncChart(hostEl, hostLoader([
    { field: "load1", label: "1m" },
    { field: "load5", label: "5m", color: C_TERRA },
    { field: "load15", label: "15m", color: C_GREEN },
  ]), { ...hostOpts, title: "Load average", fmtY: (v) => v.toFixed(2) });
  ncChart(hostEl, hostLoader([{ field: "swap_used_bytes", label: "used" }]),
    { ...hostOpts, title: "Swap (used)", fmtY: fmtBytes });
  ncChart(hostEl, hostLoader([
    { field: "procs_running", label: "running" },
    { field: "procs_blocked", label: "blocked", color: C_TERRA },
  ]), { ...hostOpts, title: "Processes", fmtY: (v) => String(Math.round(v)) });
  ncChart(hostEl, hostLoader([{ field: "ctxt_per_second", label: "ctxt/s" }]),
    { ...hostOpts, title: "Context switches", fmtY: (v) => `${Math.round(v)}/s` });
  // Per-core CPU: one series per core from the decoded core_percents list.
  ncChart(hostEl, async (since) => {
    const d = await cachedApi(`/metrics/host?cores=true${sinceQ(since, "&")}`);
    const byCore = [];
    for (const s of d.samples || []) {
      const cores = s.core_percents;
      if (!Array.isArray(cores)) continue;
      cores.forEach((v, i) => {
        (byCore[i] ||= { label: `core ${i}`, points: [] }).points.push({ x: Date.parse(s.ts), y: v });
      });
    }
    return byCore.filter(Boolean);
  }, { ...hostOpts, title: "Per-core CPU", fmtY: fmtPct });

  // Backup service (this process) — from the same host samples.
  const svcEl = $("#m-service");
  const svcOpts = { defaultRange: 3600, live: true, kind: "host" };
  ncChart(svcEl, hostLoader([{ field: "service_cpu_percent", label: "cpu" }]),
    { ...svcOpts, title: "Service CPU", fmtY: fmtPct });
  ncChart(svcEl, hostLoader([{ field: "service_rss_bytes", label: "rss" }]),
    { ...svcOpts, title: "Service memory (RSS)", fmtY: fmtBytes });
  ncChart(svcEl, hostLoader([{ field: "service_fds", label: "fds" }]),
    { ...svcOpts, title: "Open file descriptors", fmtY: (v) => String(Math.round(v)) });

  // Per-device detail (recorded on a coarser cadence than the scalars).
  const devEl = $("#m-devices");
  const deviceLoader = (path, key, field, rate) => async (since) => {
    const d = await cachedApi(`/metrics/host/${path}${sinceQ(since)}`);
    const by = {};
    for (const s of d.samples || []) (by[s[key]] ||= []).push(s);
    return Object.entries(by).map(([name, arr]) => ({
      label: name,
      points: rate
        ? ratePoints(arr, field)
        : arr.filter((s) => s[field] != null)
          .map((s) => ({ x: Date.parse(s.ts), y: s[field] })),
    })).filter((s) => s.points.length);
  };
  const devOpts = { defaultRange: 3600, live: true, kind: "host_detail" };
  ncChart(devEl, deviceLoader("disks", "device", "write_bytes", true),
    { ...devOpts, title: "Disk write (per device)", fmtY: fmtRate });
  ncChart(devEl, deviceLoader("disks", "device", "read_bytes", true),
    { ...devOpts, title: "Disk read (per device)", fmtY: fmtRate });
  ncChart(devEl, deviceLoader("nets", "iface", "rx_bytes", true),
    { ...devOpts, title: "Network in (per interface)", fmtY: fmtRate });
  ncChart(devEl, deviceLoader("nets", "iface", "tx_bytes", true),
    { ...devOpts, title: "Network out (per interface)", fmtY: fmtRate });
  ncChart(devEl, deviceLoader("fs", "mount", "used_bytes", false),
    {
      ...devOpts, defaultRange: 604800, title: "Filesystem used (per mount)",
      fmtY: fmtBytes, connectGaps: true
    });

  // Per-job throughput + CPU + memory aggregated across jobs — 24-hour default,
  // live. All zero-fill: they read 0 whenever no backup is running.
  const resEl = $("#m-resources");
  const byJobIn = async (since) => {
    const d = await cachedApi(`/metrics/throughput${sinceQ(since)}`);
    const byJob = {};
    for (const s of d.samples || []) (byJob[s.job_id] ||= []).push(s);
    return Object.values(byJob);
  };
  ncChart(resEl, async (since) => {
    let write = [], net = [];
    for (const arr of await byJobIn(since)) {
      write = write.concat(ratePoints(arr, "wchar"));
      net = net.concat(ratePoints(arr.map((x) => ({ ts: x.ts, n: (x.sock_rx || 0) + (x.sock_tx || 0) })), "n"));
    }
    write.sort((a, b) => a.x - b.x); net.sort((a, b) => a.x - b.x);
    return [{ points: write, label: "disk write" }, { points: net, label: "network", color: C_TERRA }];
  }, { title: "Throughput", defaultRange: 86400, fmtY: fmtRate, live: true, zeroFill: true, kind: "resource" });
  ncChart(resEl, async (since) => {
    let cpu = [];
    for (const arr of await byJobIn(since)) cpu = cpu.concat(ratePoints(arr, "cpu_seconds"));
    cpu.sort((a, b) => a.x - b.x);
    return [{ points: cpu, label: "cpu" }];
  }, { title: "Backup CPU", defaultRange: 86400, fmtY: fmtCores, live: true, zeroFill: true, kind: "resource" });
  ncChart(resEl, async (since) => {
    const pts = [];
    for (const arr of await byJobIn(since))
      for (const s of arr) if (s.rss_bytes != null) pts.push({ x: Date.parse(s.ts), y: s.rss_bytes });
    pts.sort((a, b) => a.x - b.x);
    return [{ points: pts, label: "rss" }];
  }, { title: "Backup memory (RSS)", defaultRange: 86400, fmtY: fmtBytes, live: true, zeroFill: true, kind: "resource" });

  // Repository usage-over-time — 1-week default, one chart per repository.
  const reposEl = $("#m-repos");
  if (!repos.length) reposEl.innerHTML = `<div class="empty">no repositories configured</div>`;
  for (const r of repos) {
    ncChart(reposEl, async (since) => {
      const d = await cachedApi(`/metrics/repositories/series?repository=${encodeURIComponent(r.name)}${sinceQ(since, "&")}`);
      return [{ label: "used", points: ((d.repositories?.[0]?.samples) || []).map((s) => ({ x: Date.parse(s.ts), y: s.used_bytes })) }];
    }, {
      title: esc(r.name), defaultRange: 604800, fmtY: fmtBytes, connectGaps: true,
      live: true, kind: "repository"
    });
  }

  // Backup performance — the last 20 backups across all VMs.
  (async () => {
    const el = $("#m-backups");
    const { samples } = await api("/metrics/backups?limit=20").catch(() => ({ samples: [] }));
    if (!samples || !samples.length) { el.innerHTML = `<div class="empty">no backup metrics recorded yet</div>`; return; }
    el.innerHTML = `<table>
      <thead><tr><th>VM</th><th>When</th><th>Level</th><th>Written</th>
        <th>Duration</th><th>Avg write</th><th>Peak write</th><th>Avg net</th>
        <th>Compression</th></tr></thead>
      <tbody>${samples.map((s) => `
        <tr class="clickable" onclick="location.hash='#/vms/${esc(s.uuid)}'">
          <td>${vmCell(vmNames[s.uuid], s.uuid)}</td>
          <td class="small">${fmtTime(s.ts)}</td>
          <td>${esc(s.level || "—")}</td>
          <td>${fmtBytes(s.disk_write_bytes)}</td>
          <td>${s.duration_seconds != null ? Math.round(s.duration_seconds) + "s" : "—"}</td>
          <td>${fmtRate(s.avg_disk_write_bps)}</td>
          <td>${fmtRate(s.peak_disk_write_bps)}</td>
          <td>${fmtRate(s.avg_net_bps)}</td>
          <td>${s.compression_ratio ? s.compression_ratio.toFixed(2) + "\u00d7" : "\u2014"}</td>
        </tr>`).join("")}</tbody></table>`;
  })();
}
