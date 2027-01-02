/* The restore wizard: source, target, storage, network, review. One VM or
 * several take the same steps; every step lists each VM with its own choices. */

import { currentServer } from "./state.js";
import { $, apiOn, backedClusters, esc, fmtBytes, fmtTime, toast } from "./core.js";
import { openModal } from "./components.js";

const STEPS = ["Source", "Target", "Storage", "Network", "Review"];
const enc = encodeURIComponent;

const opt = (value, label, chosen, disabled = false) =>
  `<option value="${esc(value)}"${value === chosen ? " selected" : ""}${disabled ? " disabled" : ""}>${esc(label)}</option>`;
/* A choice still to make: shown first, selected, and no value of its own. */
const choose = (label) => `<option value="" selected disabled>${esc(label)}</option>`;

/* `targets`: [{server, uuid, name, cluster}]; `cluster` is the VM's own, none
 * for an orphan. `onDone` runs once restores are queued. */
export async function restoreWizard(targets, { onDone } = {}) {
  const batch = targets.length > 1;
  const asked = new Map();  // what the servers were asked, once per wizard
  const once = (key, load) => {
    if (!asked.has(key)) {
      asked.set(key, load().catch((err) => { asked.delete(key); throw err; }));
    }
    return asked.get(key);
  };
  const ask = (server, path) => once(`${server}|${path}`, () => apiOn(server, path));

  const all = await Promise.all(targets.map(async (t) => {
    const server = t.server || currentServer;
    const [chains, clusters] = await Promise.all([
      apiOn(server, `/vms/${enc(t.uuid)}/backups`).then((d) => d.backups || [], () => []),
      backedClusters(server).catch(() => []),
    ]);
    const home = clusters.find((c) => c.name === t.cluster);
    return {
      server, uuid: t.uuid, label: t.name || t.uuid.slice(0, 8), home: home?.name || "",
      chains, clusters,
      point: "", result: "vm", start: false, off: new Set(),
      target: home ? targetOf(home) : "", zone: "", host: "", handover: "volumes",
      name: "", domain: "", who: "", offering: "", template: "",
      pools: {}, nics: null, check: null,
    };
  }));
  let vms = all.filter((v) => v.chains.length);
  const without = all.filter((v) => !v.chains.length);
  if (!vms.length) {
    toast(batch ? "none of these VMs has a backup" : "this VM has no backup", "error");
    return;
  }

  /* ---- what a VM's choices come to ---- */
  const chainOf = (v) => {
    const [rotation, chain] = v.point.split("|");
    return v.chains.find((c) => c.rotation === rotation && c.chain === chain) || v.chains[0];
  };
  const untilOf = (v) => v.point.split("|")[2] || "";
  const clusterOf = (v) => {
    const at = v.target.indexOf(":");
    const name = v.target.slice(at + 1);
    if (v.target.startsWith("kvm:")) return v.clusters.find((c) => c.name === name);
    return v.clusters.find((c) => c.cloudstack?.server === name && c.name === (v.zone || v.home));
  };
  const isZone = (v) => v.target.startsWith("cs:");
  const modeOf = (v) => {
    if (v.result === "vm") return isZone(v) ? "new_vm" : "define";
    if (v.result === "replace") return isZone(v) ? "replace" : "define";
    return isZone(v) ? v.handover : "files_only";
  };
  const everyDisk = (v) => ["define", "new_vm"].includes(modeOf(v));
  const restored = (v) => (chainOf(v)?.disks || []).filter((d) => everyDisk(v) || !v.off.has(d));
  const kindOf = (v) => (chainOf(v)?.engine === "rbd" ? "rbd" : "file");
  const onePool = (v) => kindOf(v) === "file" && modeOf(v) === "define";
  const named = (v) => ["new_vm", "volumes"].includes(modeOf(v))
    || (modeOf(v) === "define" && v.result !== "replace");
  const owned = (v) => ["new_vm", "volumes"].includes(modeOf(v));
  /* A new VM of one CloudStack does not describe: every choice is to make. */
  const unknown = (v) => modeOf(v) === "new_vm" && !v.src?.cloudstack;
  const base = (v) => `/clusters/${enc(clusterOf(v).name)}`;

  const poolsOf = (v, host, kind) =>
    ask(v.server, `${base(v)}/hypervisors/${enc(host)}/pools?kind=${kind}`).then((r) => r.pools || []);
  /* The host a restore runs on, to ask it for pools and networks: the one
   * chosen, where the VM last ran, else the first with a pool for the chain. */
  const hostOf = (v) => {
    const cluster = clusterOf(v);
    return once(`host|${v.server}|${v.uuid}|${cluster.name}|${v.host}|${kindOf(v)}`, async () => {
      if (v.host) return v.host;
      const names = cluster.hypervisors.map((h) => h.name);
      if (cluster.name === v.home) {
        try {
          const host = cluster.cloudstack
            ? (await apiOn(v.server, `${base(v)}/inventory?uuid=${enc(v.uuid)}`)).vms[0]?.hypervisor
            : (await apiOn(v.server, `/vms/${enc(v.uuid)}/location`)).hypervisor;
          if (names.includes(host)) return host;
        } catch { /* a host with storage */ }
      }
      for (const name of names) {
        try {
          if ((await poolsOf(v, name, kindOf(v))).some((p) => p.active)) return name;
        } catch { /* the next host */ }
      }
      return names[0] || "";
    });
  };
  const sourceOf = (v) => {
    const chain = chainOf(v);
    const q = new URLSearchParams();
    if (untilOf(v)) q.set("until", untilOf(v));
    if (chain.repository) q.set("repository", chain.repository);
    if (clusterOf(v)) q.set("target_cluster", clusterOf(v).name);
    return ask(v.server, `/vms/${enc(v.uuid)}/backups/${enc(chain.rotation)}/${enc(chain.chain)}/source?${q}`);
  };
  /* Who owns what is restored, as the lookups and the request take it. */
  const whoOf = (v) => {
    const spec = v.src?.cloudstack;
    return v.who || (spec?.project ? `p:${spec.project}` : spec?.account ? `a:${spec.account}` : "");
  };
  const ownerOf = (v) => {
    const domain = v.domain || v.src?.cloudstack?.domain || "";
    const who = whoOf(v);
    if (who.startsWith("p:")) return { project: who.slice(2) };
    return who && domain ? { domain, account: who.slice(2) } : null;
  };
  const ownerChanged = (v) => {
    const spec = v.src?.cloudstack;
    const now = ownerOf(v);
    if (!now) return false;
    return now.project ? now.project !== spec?.project
      : now.account !== spec?.account || now.domain !== spec?.domain || Boolean(spec?.project);
  };

  /* The original owner of another domain's list is no choice there. */
  const whoListed = (v) => !v.owners || !whoOf(v)
    || v.owners.accounts.some((a) => `a:${a.name}` === whoOf(v))
    || v.owners.projects.some((p) => `p:${p.id}` === whoOf(v));

  /* ---- the request ---- */
  const bodyOf = async (v) => {
    const chain = chainOf(v);
    const cluster = clusterOf(v);
    const mode = modeOf(v);
    const body = { mode, target_cluster: cluster.name, rotation: chain.rotation, chain: chain.chain };
    if (chain.repository) body.repository = chain.repository;
    if (untilOf(v)) body.until = untilOf(v);
    if (v.result === "replace" && mode === "define") body.redefine = true;
    // Away from where it ran the server would take the first host.
    if (v.host || cluster.name !== v.home) body.target_hypervisor = await hostOf(v);
    const disks = restored(v);
    if (!everyDisk(v) && disks.length < chain.disks.length) body.disks = disks;
    const pools = Object.fromEntries(disks.map((d) => [d, v.pools[d]]).filter(([, p]) => p));
    const distinct = new Set(Object.values(pools));
    if (distinct.size === 1 && Object.keys(pools).length === disks.length) [body.pool] = distinct;
    else if (distinct.size) body.pools = pools;
    if (named(v) && v.name.trim()) body.name = v.name.trim();
    if (owned(v) && ownerChanged(v)) body.owner = ownerOf(v);
    if (mode === "new_vm" && v.offering) body.offering = v.offering;
    if (mode === "new_vm" && v.template) body.template = v.template;
    if (v.result === "vm" && v.start) body.start = true;
    if (v.result === "vm" && v.nics) {
      body.nics = v.nics.map((n, nic) => ({ ...n, nic })).filter((n) => n.to !== "out").map((n) => {
        const entry = { nic: n.nic, keep_mac: n.mac };
        const [kind, name] = [n.to.slice(0, n.to.indexOf(":")), n.to.slice(n.to.indexOf(":") + 1)];
        if (kind === "bridge") entry.bridge = name;
        else if (kind === "network") entry.network = name;
        if (isZone(v) && n.ip === "keep") entry.ip = v.was[n.nic].ip;
        if (isZone(v) && n.ip === "enter") entry.ip = n.ipText.trim();
        return entry;
      });
    }
    return body;
  };

  /* ---- the window ---- */
  let step = 0;
  const backdrop = openModal(batch ? `Restore ${all.length} VMs` : `Restore ${vms[0].label}`, `
    <ol class="wz-steps"></ol>
    <div class="wz-body"></div>
    <div class="form-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <span class="spacer"></span>
      <button data-back>Back</button>
      <button class="primary" data-next></button>
    </div>`);
  backdrop.firstElementChild.classList.add("wide");
  const bodyEl = $(".wz-body", backdrop);
  const errEl = $(".form-error", backdrop);
  const vmHead = (v, rows = 1, under = "") =>
    `<th scope="row"${rows > 1 ? ` rowspan="${rows}"` : ""}>${esc(v.label)}${
      under ? `<div class="muted small">${esc(under)}</div>` : ""}</th>`;
  const sel = (i, f, options, extra = "") =>
    `<select data-i="${i}" data-f="${f}"${extra}>${options}</select>`;
  const field = (label, control) => `<label class="field"><span>${label}</span>${control}</label>`;
  /* A batch's bar over a step, made with Apply: `from` what a VM has now,
   * `all` what every VM that has it and can take it gets instead. */
  const allBar = (html) => (batch ? `<div class="toolbar wz-all">${html}
    <button class="slim" data-apply>Apply</button></div>` : "");
  const pairs = (map) => [...map].map(([value, label]) => opt(value, label, null));
  const fromSel = (f, options, any = "") =>
    `<select data-from="${f}">${any ? opt("*", any, "*") : ""}${options.join("")}</select>`;
  const allSel = (f, options, keep = "") =>
    `<select data-all="${f}">${keep ? opt("", keep, "") : ""}${options.join("")}</select>`;
  const KEEP = "Keep each choice";

  /* Step 1: what to restore. */
  const pointOptions = (v) => {
    const newest = v.chains[0];
    return opt("", `Latest backup · ${fmtTime(newest.modified)}`, v.point)
      + v.chains.map((c) => {
        const key = `${c.rotation}|${c.chain}|`;
        const times = c.restore_point_times || {};
        return `<optgroup label="${esc(c.rotation)} / ${esc(c.chain)}">${
          opt(key, "whole chain", v.point)
          + (c.restore_points || []).map((p, n) =>
            opt(key + p, `point ${n}${times[p] ? ` · ${fmtTime(times[p])}` : ""}`, v.point)).join("")
        }</optgroup>`;
      }).join("");
  };
  const resultOptions = (v, chosen) => opt("vm", "New VM", chosen)
    + opt("disks", "Disks only", chosen)
    + (!batch && v.home ? opt("replace", "Replace the original", chosen) : "");
  const sourceHtml = () => `
    <p class="muted small">${batch
    ? "Each VM comes back as a new VM, started only if chosen. A batch writes over no VM or disk."
    : "A new VM leaves the original as it is, and is started only if chosen."}</p>
    ${allBar(`For every VM, set the restore point ${allSel("point", [opt("latest", "Latest backup", null)], KEEP)}
      and the result ${allSel("result", [resultOptions({}, null)], KEEP)}
      and a new VM ${allSel("start", [opt("1", "started", null), opt("0", "not started", null)], KEEP)}`)}
    <table><thead><tr><th>VM</th><th>Restore point</th><th>Result</th><th>Start</th><th>Disks</th></tr></thead><tbody>
    ${vms.map((v, i) => `<tr>${vmHead(v)}
      <td>${sel(i, "point", pointOptions(v))}</td>
      <td>${sel(i, "result", resultOptions(v, v.result))}</td>
      <td><label class="check${v.result === "vm" ? "" : " muted"}"><input type="checkbox" data-i="${i}" data-start${
    v.start ? " checked" : ""}${v.result === "vm" ? "" : " disabled"}> Start VM</label></td>
      <td>${everyDisk(v) ? `<span class="muted">all ${chainOf(v).disks.length}</span>`
    : chainOf(v).disks.map((d) => `<label class="check"><input type="checkbox" data-i="${i}" data-disk="${esc(d)}"${v.off.has(d) ? "" : " checked"}> <span class="mono">${esc(d)}</span></label>`).join("")}</td>
    </tr>`).join("")}
    ${without.map((v) => `<tr class="muted">${vmHead(v)}<td>no backups</td><td></td><td></td><td>left out</td></tr>`).join("")}
    </tbody></table>`;

  /* Step 2: where it goes. */
  const placesOf = (v) => [
    ...[...new Set(v.clusters.map((c) => c.cloudstack?.server).filter(Boolean))]
      .map((s) => [`cs:${s}`, `CloudStack: ${s}`]),
    ...v.clusters.filter((c) => !c.cloudstack).map((c) => [`kvm:${c.name}`, `KVM cluster: ${c.name}`]),
  ];
  const zonesOf = (v) => (isZone(v) ? v.clusters.filter((c) => c.cloudstack?.server === v.target.slice(3)) : []);
  /* A zone or host for all is offered once they share where they go. */
  const allTargetHtml = () => {
    const same = (get) => new Set(vms.map((v) => `${v.server}|${get(v)}`)).size === 1;
    const zones = same((v) => v.target) ? zonesOf(vms[0]) : [];
    const cluster = same((v) => clusterOf(v)?.name) && clusterOf(vms[0]);
    const places = new Map(vms.flatMap(placesOf));
    const now = new Map(vms.filter((v) => v.target).map((v) => [v.target, places.get(v.target)]));
    return allBar(`On every VM, replace ${fromSel("target", pairs(now), "any target")}
      with ${allSel("target", pairs(places))}${
      zones.length > 1 ? ` and set the zone ${allSel("zone", zones.map((c) => opt(c.name, c.cloudstack.zone, null)), KEEP)}` : ""}${
      cluster ? ` and the host ${allSel("host", cluster.hypervisors.map((h) => opt(h.name, h.name, null)), KEEP)}` : ""}`);
  };
  const targetHtml = () => allTargetHtml() + vms.map((v, i) => {
    const cluster = clusterOf(v);
    const zones = zonesOf(v);
    const ownZone = zones.find((c) => c.name === v.home);
    // The original is replaced where it is.
    const fixed = v.result === "replace" ? " disabled" : "";
    const fields = [field("KVM cluster or CloudStack", sel(i, "target",
      (v.target ? "" : choose("Choose where it goes")) + placesOf(v).map(([value, label]) => opt(value, label, v.target)).join(""), fixed))];
    if (isZone(v)) {
      fields.push(field("Zone", sel(i, "zone",
        (ownZone ? opt("", `Auto: ${ownZone.cloudstack.zone}, where it last ran`, v.zone)
          : v.zone ? "" : choose("Choose a zone"))
        + zones.map((c) => opt(c.name, c.cloudstack.zone, v.zone)).join(""), fixed)));
    }
    if (cluster) {
      fields.push(field("Host", sel(i, "host",
        opt("", cluster.name === v.home ? "Auto: where it last ran" : "Auto: a host with storage for it", v.host)
        + cluster.hypervisors.map((h) => opt(h.name, h.name, v.host)).join(""))));
    }
    if (cluster && named(v)) {
      fields.push(field("Name", `<input type="text" data-i="${i}" data-t="name" value="${esc(v.name)}"
        placeholder="${esc(v.label)}-restored-&lt;date and time&gt;" maxlength="${isZone(v) ? 63 : 128}">`));
    }
    if (cluster && isZone(v) && v.result === "disks") {
      fields.push(field("Disks become", sel(i, "handover",
        opt("volumes", "CloudStack volumes, not attached", v.handover)
        + opt("files_only", "files only, not imported", v.handover))));
    }
    if (cluster && isZone(v) && owned(v)) {
      const spec = v.src?.cloudstack;
      const who = whoOf(v);
      const tag = (id, is) => (is ? " (original)" : "");
      fields.push(field("Domain", sel(i, "domain",
        (v.domain || spec?.domain ? "" : unknown(v) ? choose("Choose a domain") : opt("", "of the API key", ""))
        + (v.domains || []).map((d) => opt(d.id, d.path + tag(d.id, d.id === spec?.domain), v.domain || spec?.domain || "")).join(""))));
      fields.push(field("Account or project", sel(i, "who",
        (!who ? (unknown(v) ? choose("Choose an account or project") : opt("", "of the API key", "")) : whoListed(v) ? ""
          : ownerChanged(v) ? choose("Choose an account or project") : opt(who, "As the original", who))
        + (v.owners?.accounts || []).map((a) => opt(`a:${a.name}`,
          `Account: ${a.name}${tag(a.name, !spec?.project && a.name === spec?.account && (v.domain || spec?.domain) === spec?.domain)}`, who)).join("")
        + (v.owners?.projects || []).map((p) => opt(`p:${p.id}`,
          `Project: ${p.name}${tag(p.id, p.id === spec?.project)}`, who)).join(""))));
      if (modeOf(v) === "new_vm") {
        const size = (o) => (o.custom ? "custom size" : `${o.cpu ?? "?"} vCPU, ${fmtBytes((o.memory || 0) * 1048576)}`);
        // A custom offering's size is given with the original only.
        fields.push(field("Compute offering", sel(i, "offering",
          (spec ? opt("", "As the original", v.offering) : v.offering ? "" : choose("Choose a compute offering"))
          + (v.offerings || []).filter((o) => o.id !== spec?.offering)
            .map((o) => opt(o.id, `${o.name} · ${size(o)}`, v.offering, o.custom)).join(""))));
        fields.push(field("Template", sel(i, "template",
          (spec ? opt("", "As the original", v.template)
            : v.template ? "" : choose(ownerOf(v) ? "Choose a template" : "Choose its owner first"))
          + (v.templates || []).filter((t) => t.id !== spec?.template)
            .map((t) => opt(t.id, `${t.name}${t.os ? ` · ${t.os}` : ""}`, v.template)).join(""))));
      }
    }
    return `<div class="wz-vm"><div class="wz-name"><b>${esc(v.label)}</b>
        <span class="muted small">${esc(v.home || "no longer configured")}</span></div>
      <div><div class="wz-grid">${fields.join("")}</div>
        ${v.note ? `<div class="form-warning">${esc(v.note)}</div>` : ""}</div></div>`;
  }).join("");
  const loadTarget = async (v) => {
    v.note = "";
    if (!clusterOf(v)) return;
    // Without a saved definition the disks can still be restored.
    v.src = await sourceOf(v).catch(() => null);
    if (!isZone(v)) return;
    const lists = `${base(v)}/cloudstack`;
    try {
      [v.domains, v.offerings] = await Promise.all([
        ask(v.server, `${lists}/domains`).then((r) => r.domains),
        ask(v.server, `${lists}/offerings`).then((r) => r.offerings),
      ]);
      const domain = v.domain || v.src?.cloudstack?.domain;
      v.owners = domain ? await ask(v.server, `${lists}/owners?domain=${enc(domain)}`) : null;
    } catch (err) {
      v.note = `CloudStack's owners and offerings can't be listed: ${err.message}`;
    }
    v.templates = [];
    if (modeOf(v) === "new_vm" && (ownerOf(v) || !unknown(v))) {
      try {
        const q = new URLSearchParams(ownerOf(v) || {});
        v.templates = (await ask(v.server, `${lists}/templates?${q}`)).templates;
      } catch (err) {
        // The original's template needs no list.
        if (unknown(v)) v.note = `CloudStack's templates can't be listed: ${err.message}`;
      }
    }
    if (v.note) return;
    if (unknown(v)) {
      v.note = v.src
        ? "CloudStack does not describe this VM: choose its owner, a compute offering and a template. The template gives the new VM its OS type; its disk is not used."
        : "No VM definition is saved with this backup: restore its disks only.";
    } else if (ownerChanged(v) || clusterOf(v).name !== v.home) {
      v.note = "The network step asks for its networks again. Another owner gets its own security groups and SSH keys.";
    }
  };

  /* Step 3: where the disks go. */
  const diskRows = (v) => (onePool(v) ? [restored(v)] : restored(v).map((d) => [d]));
  const loadStorage = async (v) => {
    v.note = "";
    v.hostName = await hostOf(v);
    if (!v.hostName) throw new Error(`${v.label}: cluster '${clusterOf(v).name}' has no host`);
    const kind = kindOf(v);
    [v.poolList, v.otherPools] = await Promise.all([
      poolsOf(v, v.hostName, kind),
      poolsOf(v, v.hostName, kind === "rbd" ? "file" : "rbd").catch(() => []),
    ]);
    const active = v.poolList.filter((p) => p.active);
    const saved = Object.fromEntries((v.src?.disks || []).map((d) => [d.dev, d]));
    for (const dev of restored(v)) {
      const was = saved[dev];
      const known = v.pools[dev] !== undefined
        && (v.pools[dev] === "" ? kind === "rbd" : active.some((p) => p.name === v.pools[dev]));
      if (known) continue;
      if (kind === "rbd") {
        // "" is the disk's own Ceph pool, where this host has it.
        v.pools[dev] = active.some((p) => p.path === was?.ceph_pool) ? "" : undefined;
      } else {
        const inside = active.filter((p) => was?.path?.startsWith(`${p.path}/`))
          .sort((a, b) => b.path.length - a.path.length)[0];
        v.pools[dev] = (inside || (active.length === 1 ? active[0] : null))?.name;
      }
    }
    if (onePool(v)) restored(v).forEach((d) => { v.pools[d] = v.pools[restored(v)[0]]; });
  };
  const poolOptions = (v, dev) => {
    const chosen = v.pools[dev];
    const was = (v.src?.disks || []).find((d) => d.dev === dev);
    const own = kindOf(v) === "rbd" && v.poolList.some((p) => p.active && p.path === was?.ceph_pool);
    return (chosen === undefined ? choose("Choose a pool") : "")
      + (own ? opt("", `Its own pool (${was.ceph_pool})`, chosen) : "")
      + v.poolList.map((p) => opt(p.name,
        `${p.title || p.name} · ${fmtBytes(p.available_bytes)} free${p.active ? "" : " (inactive)"}`,
        chosen, !p.active)).join("")
      + v.otherPools.map((p) => opt(`other:${p.name}`, `${p.title || p.name}: needs conversion`, null, true)).join("");
  };
  /* A disk's pool as the bar and the review name it; "" is its own Ceph pool. */
  const poolKey = (pool) => (pool === undefined ? "?" : pool || "own");
  const poolName = (v, pool) => (pool === undefined ? "not chosen"
    : pool ? v.poolList.find((p) => p.name === pool)?.title || pool : "its own pool");
  const storageHtml = () => `
    <p class="muted small">Each disk starts on the pool it was on where the target host has it.
      ${vms.some(onePool) ? "The file disks of a new VM on a KVM cluster go to one pool." : ""}</p>
    ${allBar(`On every VM, replace ${fromSel("pool", pairs(new Map(vms.flatMap((v) =>
    restored(v).map((d) => [poolKey(v.pools[d]), poolName(v, v.pools[d])])))), "any pool")}
      with ${allSel("pool", pairs(new Map(vms.flatMap((v) =>
    v.poolList.filter((p) => p.active).map((p) => [p.name, p.title || p.name])))))}`)}
    <table><thead><tr><th>VM</th><th>Disk</th><th>Was on</th><th>Restore to</th></tr></thead><tbody>
    ${vms.map((v, i) => {
    const saved = Object.fromEntries((v.src?.disks || []).map((d) => [d.dev, d]));
    const rows = diskRows(v);
    return rows.map((devs, n) => {
      const was = devs.map((d) => saved[d]).filter(Boolean)
        .map((d) => esc(d.ceph_pool ? `${d.ceph_pool}/${d.image}` : d.path || "")).join("<br>");
      return `<tr>${n ? "" : vmHead(v, rows.length, `on ${v.hostName}`)}
        <td class="mono">${esc(devs.join(", "))}</td>
        <td class="mono small">${was}</td>
        <td>${sel(i, "pool", poolOptions(v, devs[0]), ` data-dev="${esc(devs[0])}"`)}</td></tr>`;
    }).join("");
  }).join("")}
    </tbody></table>
    ${vms.filter((v) => !v.poolList.some((p) => p.active) && restored(v).some((d) => v.pools[d] === undefined))
    .map((v) => `<div class="form-warning">${esc(v.label)}: host ${esc(v.hostName)} has no ${
      kindOf(v) === "rbd" ? "Ceph RBD" : "file"} pool for these disks, and a restore does not convert them. Choose another host or target.</div>`).join("")}`;

  /* Step 4: what the NICs connect to. */
  const loadNetwork = async (v) => {
    v.note = "";
    if (v.result !== "vm") { v.nics = null; return; }
    let targets;
    if (isZone(v)) {
      const spec = v.src?.cloudstack;
      // Of a VM CloudStack does not describe: its NICs as libvirt had them.
      v.was = !spec ? v.src?.nics || [] : spec.nics?.length ? spec.nics
        : (spec.networks || []).map((network) => ({ network }));
      const owner = ownerOf(v);
      const q = owner ? new URLSearchParams(owner) : "";
      v.nets = (await ask(v.server, `${base(v)}/cloudstack/networks?${q}`)).networks
        .map((n) => ({ value: `network:${n.id}`, label: `${n.name}${n.cidr ? ` · ${n.cidr}` : ""}` }));
      targets = v.was.map((n) => (spec ? `network:${n.network}` : ""));
    } else {
      v.was = v.src?.nics || [];
      const host = await hostOf(v);
      const found = (await ask(v.server, `${base(v)}/hypervisors/${enc(host)}/networks`)).networks;
      v.nets = found.map((n) => (n.kind === "network"
        ? { value: `network:${n.name}`, label: `libvirt network: ${n.name}` }
        : { value: `bridge:${n.name}`, label: `${n.kind === "ovs" ? "Open vSwitch" : "Bridge"}: ${n.name}` }));
      // A NIC that is neither on a bridge nor a libvirt network stays as saved.
      targets = v.was.map((n) => (["bridge", "network"].includes(n.kind) ? `${n.kind}:${n.source}` : "same"));
    }
    const has = (to) => to === "same" || to === "out" || v.nets.some((n) => n.value === to);
    const kept = v.nics?.length === v.was.length ? v.nics : [];
    v.same = targets;
    v.nics = v.was.map((n, k) => {
      const old = { ip: "", ipText: "", mac: false, ...kept[k] };
      const to = old.to && has(old.to) ? old.to : has(targets[k]) ? targets[k] : "";
      return { ...old, to, ip: old.ip === "keep" && to !== targets[k] ? "" : old.ip };
    });
  };
  const wasLabel = (v, n) => (isZone(v) && v.src?.cloudstack ? n.network_name || n.network : `${n.kind} ${n.source || ""}`);
  const nicRow = (v, i, k) => {
    const n = v.nics[k];
    const was = v.was[k];
    const options = (n.to ? "" : choose("Choose a network"))
      + (v.same[k] === "same" ? opt("same", `As it was (${wasLabel(v, was)})`, n.to) : "")
      + v.nets.map((net) => opt(net.value, net.label + (net.value === v.same[k] ? " (original)" : ""), n.to)).join("")
      + opt("out", "Leave this NIC out", n.to);
    const at = ` data-nic="${k}"`;
    const ip = !isZone(v) ? `<span class="muted">set in the guest</span>`
      : sel(i, "ip", opt("", "New address", n.ip)
        + (was.ip ? opt("keep", `Keep ${was.ip}`, n.ip) : "") + opt("enter", "Enter one", n.ip), at)
        + (n.ip === "enter" ? `<input type="text" data-i="${i}" data-t="ipText"${at} value="${esc(n.ipText)}" placeholder="address">` : "");
    return `<td>${k + 1}${k === 0 && isZone(v) ? ` <span class="muted small">default</span>` : ""}</td>
      <td>${esc(wasLabel(v, was))}${was.ip ? `<div class="muted small">${esc(was.ip)}</div>` : ""}</td>
      <td>${sel(i, "to", options, at + (n.to ? "" : ` class="wz-ask"`))}</td>
      <td>${n.to === "out" ? "" : ip}</td>
      <td>${n.to === "out" ? "" : sel(i, "mac", opt("", "New", n.mac ? "1" : "")
    + (was.mac ? opt("1", `Keep ${was.mac}`, n.mac ? "1" : "") : ""), at)}</td>`;
  };
  const networkHtml = () => {
    const sources = [...new Set(vms.flatMap((v) => (v.nics ? v.was.map((n) => wasLabel(v, n)) : [])))];
    const places = new Map(vms.flatMap((v) => (v.nics ? v.nets.map((n) => [n.value, n.label]) : [])));
    return `
    <p class="muted small">Each NIC keeps what it was on where the target has it. Addresses are new unless kept${
    vms.some((v) => v.nics && !isZone(v)) ? "; a KVM cluster gives no IP address" : ""}.</p>
    ${sources.length ? allBar(`On every VM, replace ${fromSel("to", sources.map((s) => opt(s, s, null)))}
      with ${allSel("to", pairs(places))}`) : ""}
    <table><thead><tr><th>VM</th><th>NIC</th><th>Was on</th><th>Connect to</th><th>IP address</th><th>MAC</th></tr></thead><tbody>
    ${vms.map((v, i) => (v.nics?.length
    ? v.nics.map((_, k) => `<tr>${k ? "" : vmHead(v, v.nics.length)}${nicRow(v, i, k)}</tr>`).join("")
    : `<tr>${vmHead(v)}<td colspan="5" class="muted">${v.nics ? "no NICs"
      : v.result === "replace" ? "the VM keeps its NICs" : "no VM is made: nothing to connect"}</td></tr>`)).join("")}
    </tbody></table>`;
  };

  /* Step 5: review, with the server's own check of each restore. */
  const loadReview = async (v) => {
    v.check = null;
    try {
      v.body = await bodyOf(v);
      v.check = await apiOn(v.server, `/vms/${enc(v.uuid)}/restore/check`, { method: "POST", body: v.body });
    } catch (err) {
      v.check = { ok: false, error: err.message };
    }
  };
  const RESULT = {
    define: "new VM", new_vm: "new CloudStack VM", volumes: "CloudStack volumes",
    files_only: "disks only", replace: "the VM's disks replaced",
  };
  const reviewHtml = () => `
    <table><thead><tr><th>VM</th><th>From</th><th>Goes to</th><th>Storage</th><th>Networks</th><th>Check</th></tr></thead><tbody>
    ${vms.map((v, i) => {
    const chain = chainOf(v);
    const b = v.body || {};
    const pools = [...new Set(restored(v).map((d) => poolName(v, v.pools[d])))];
    const owner = b.owner && (b.owner.account || v.owners?.projects.find((p) => p.id === b.owner.project)?.name || "project");
    const nets = (b.nics ? v.nics : []).map((n, k) => (n.to === "out" ? `NIC ${k + 1} left out`
      : v.nets.find((x) => x.value === n.to)?.label || wasLabel(v, v.was[k])));
    const point = (chain.restore_points || []).indexOf(untilOf(v));
    return `<tr>${vmHead(v)}
      <td>${point < 0 ? "latest" : `point ${point}`}<div class="muted small">${esc(chain.rotation)} / ${esc(chain.chain)} · ${restored(v).length} disk(s)</div></td>
      <td>${esc(b.redefine ? "the original definition" : RESULT[b.mode] || "")}${b.name ? ` <b>${esc(b.name)}</b>` : ""}${b.start ? ", started" : ""}
        <div class="muted small">${esc(b.target_cluster || "")} · ${esc(v.check?.hypervisor || b.target_hypervisor || "host auto")}${
    owner ? ` · ${esc(owner)}` : ""}</div></td>
      <td>${esc(pools.join(", "))}</td>
      <td>${b.nics ? nets.map(esc).join("<br>") || "none" : `<span class="muted">${v.result === "replace" ? "the VM's own" : "no VM is made"}</span>`}</td>
      <td>${v.check?.ok ? `<span class="pill pill-succeeded">ready</span>`
    : `<span class="pill pill-failed">refused</span><div class="form-error">${esc(v.check?.error || "")}</div>
         ${batch ? `<button class="slim" data-leave="${i}">Leave out</button>` : ""}`}</td></tr>`;
  }).join("")}
    </tbody></table>
    <p class="muted small">${batch ? "One restore job per VM is queued." : ""}
      ${without.length ? `${without.length} VM(s) without backups are left out.` : ""}</p>`;

  const VIEWS = [
    { html: sourceHtml },
    { load: loadTarget, html: targetHtml },
    { load: loadStorage, html: storageHtml },
    { load: loadNetwork, html: networkHtml },
    { load: loadReview, html: reviewHtml },
  ];
  /* What stops Next on the current step. */
  const problem = () => {
    for (const v of vms) {
      if (step === 0 && !restored(v).length) return `${v.label}: select at least one disk`;
      if (step === 1 && !clusterOf(v)) return `${v.label}: choose where it goes`;
      if (step === 1 && unknown(v)) {
        const missing = !v.src ? "no VM definition is saved with this backup: restore its disks only"
          : !ownerOf(v) ? "choose a domain and an account or project"
            : !v.offering ? "choose a compute offering" : !v.template ? "choose a template" : "";
        if (missing) return `${v.label}: ${missing}`;
      }
      if (step === 1 && isZone(v) && owned(v) && !whoListed(v) && ownerChanged(v)) return `${v.label}: choose an account or project`;
      if (step === 2 && restored(v).some((d) => v.pools[d] === undefined)) return `${v.label}: choose a pool for each disk`;
      if (step === 3 && v.nics?.some((n) => !n.to)) return `${v.label}: choose a network for each NIC, or leave it out`;
      if (step === 3 && v.nics?.some((n) => n.to !== "out" && n.ip === "enter" && !n.ipText.trim())) return `${v.label}: enter the IP address`;
      if (step === 4 && !v.check?.ok) return batch ? `${v.label} is refused: fix it or leave it out` : "the restore is refused";
    }
    return "";
  };
  let drawn = 0;  // drops a step superseded by a newer choice
  const draw = async () => {
    const mine = ++drawn;
    errEl.textContent = "";
    // A step already taken is a way back to it.
    $(".wz-steps", backdrop).innerHTML = STEPS.map((name, n) => {
      const label = `<span>${n + 1}</span>${name}`;
      return n < step ? `<li class="done"><button type="button" data-step="${n}">${label}</button></li>`
        : `<li${n === step ? ' class="now" aria-current="step"' : ""}>${label}</li>`;
    }).join("");
    const view = VIEWS[step];
    $("[data-back]", backdrop).hidden = step === 0;
    const next = $("[data-next]", backdrop);
    next.textContent = step === 4 ? (batch ? `Queue ${vms.length} restores` : "Start restore") : `Next: ${STEPS[step + 1].toLowerCase()}`;
    if (view.load) {
      next.disabled = true;
      if (!bodyEl.childElementCount) bodyEl.innerHTML = `<div class="empty">asking the servers…</div>`;
      try {
        await Promise.all(vms.map(view.load));
      } catch (err) {
        if (mine === drawn) errEl.textContent = err.message;
        return;
      }
      if (mine !== drawn || !backdrop.isConnected) return;
    }
    bodyEl.innerHTML = view.html();
    next.disabled = step === 4 && Boolean(problem());
    if (step === 4) errEl.textContent = problem();
  };

  /* A choice that changes what the later steps offer drops theirs. */
  const moved = (v) => {
    v.host = ""; v.domain = ""; v.who = ""; v.offering = ""; v.template = ""; v.pools = {}; v.nics = null;
  };
  const set = (v, f, value, el) => {
    if (f === "pool") {
      (onePool(v) ? restored(v) : [el.dataset.dev]).forEach((d) => { v.pools[d] = value; });
    } else if (["to", "ip", "mac"].includes(f)) {
      const nic = v.nics[Number(el.dataset.nic)];
      nic[f] = f === "mac" ? value === "1" : value;
      if (f === "to" && nic.ip === "keep" && value !== v.same[Number(el.dataset.nic)]) nic.ip = "";
    } else {
      v[f] = value;
      if (f === "target") { v.zone = ""; moved(v); }
      if (f === "result" && value === "replace") {
        v.target = targetOf(v.clusters.find((c) => c.name === v.home));
        v.zone = "";
        moved(v);
      }
      if (f === "zone") moved(v);
      if (f === "host") { v.pools = {}; v.nics = null; }
      if (f === "domain") v.who = "";
      // A template is its owner's to use.
      if (f === "domain" || f === "who") v.template = "";
      if (f === "point") v.off.clear();
      if (f === "result" && value !== "vm") v.start = false;
    }
  };
  bodyEl.addEventListener("change", (e) => {
    const el = e.target;
    if (el.dataset.t) return;  // text: read on input
    if (el.dataset.disk) {
      const v = vms[Number(el.dataset.i)];
      if (el.checked) v.off.delete(el.dataset.disk); else v.off.add(el.dataset.disk);
      return;
    } else if (el.dataset.start !== undefined) {
      vms[Number(el.dataset.i)].start = el.checked;
      return;
    } else if (el.dataset.f) {
      set(vms[Number(el.dataset.i)], el.dataset.f, el.value, el);
    } else {
      return;
    }
    draw();
  });
  bodyEl.addEventListener("input", (e) => {
    const el = e.target;
    if (!el.dataset.t) return;
    const v = vms[Number(el.dataset.i)];
    if (el.dataset.t === "name") v.name = el.value;
    else v.nics[Number(el.dataset.nic)].ipText = el.value;
  });
  bodyEl.addEventListener("click", (e) => {
    const el = e.target;
    if (el.dataset.leave !== undefined) {
      vms = vms.filter((_, i) => i !== Number(el.dataset.leave));
      if (!vms.length) { backdrop.remove(); return; }
      bodyEl.innerHTML = reviewHtml();
      $("[data-next]", backdrop).disabled = Boolean(problem());
      $("[data-next]", backdrop).textContent = `Queue ${vms.length} restores`;
      errEl.textContent = problem();
    } else if (el.dataset.apply !== undefined) {
      const is = (from, has) => from === "*" || from === has;
      const apply = {
        point: (v) => set(v, "point", ""),
        result: (v, to) => set(v, "result", to),
        start: (v, to) => { if (v.result === "vm") v.start = to === "1"; },
        target: (v, to, from) => {
          if (is(from, v.target) && placesOf(v).some(([place]) => place === to)) set(v, "target", to);
        },
        zone: (v, to) => { if (zonesOf(v).some((c) => c.name === to)) set(v, "zone", to); },
        host: (v, to) => { if (clusterOf(v)?.hypervisors.some((h) => h.name === to)) set(v, "host", to); },
        pool: (v, to, from) => {
          if (!v.poolList.some((p) => p.active && p.name === to)) return;
          restored(v).forEach((d) => { if (is(from, poolKey(v.pools[d]))) v.pools[d] = to; });
        },
        to: (v, to, from) => v.nics?.forEach((n, k) => {
          if (is(from, wasLabel(v, v.was[k])) && v.nets.some((x) => x.value === to)) n.to = to;
        }),
      };
      bodyEl.querySelectorAll("[data-all]").forEach(({ value, dataset: { all } }) => {
        const from = $(`[data-from="${all}"]`, bodyEl)?.value;
        if (value) vms.forEach((v) => apply[all](v, value, from));
      });
      draw();
    }
  });
  $("[data-cancel]", backdrop).onclick = () => backdrop.remove();
  $("[data-back]", backdrop).onclick = () => { step -= 1; draw(); };
  $(".wz-steps", backdrop).addEventListener("click", (e) => {
    const back = e.target.closest("[data-step]");
    if (back) { step = Number(back.dataset.step); draw(); }
  });
  $("[data-next]", backdrop).onclick = async () => {
    const why = problem();
    if (why) { errEl.textContent = why; return; }
    if (step < 4) { step += 1; draw(); return; }
    const next = $("[data-next]", backdrop);
    next.disabled = true;
    try {
      if (!batch) {
        const [v] = vms;
        const job = await apiOn(v.server, `/vms/${enc(v.uuid)}/restore`, { method: "POST", body: v.body });
        toast(`restore queued (${job.id.slice(0, 8)})`, "success");
        location.hash = `#/jobs/${job.id}`;
      } else {
        const servers = [...new Set(vms.map((v) => v.server))];
        await Promise.all(servers.map((server) => apiOn(server, "/restores/batch", {
          method: "POST",
          body: { restores: vms.filter((v) => v.server === server).map((v) => ({ uuid: v.uuid, ...v.body })) },
        })));
        toast(`${vms.length} restores queued`, "success");
        location.hash = "#/jobs";
      }
      backdrop.remove();
      onDone?.();
    } catch (err) {
      errEl.textContent = err.message;
      next.disabled = false;
    }
  };
  draw();
}

function targetOf(cluster) {
  return cluster.cloudstack ? `cs:${cluster.cloudstack.server}` : `kvm:${cluster.name}`;
}
