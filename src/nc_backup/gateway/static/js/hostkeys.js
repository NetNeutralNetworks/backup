/* ---------------- SSH host keys ---------------- */

import { currentServer } from "./state.js";
import { api, apiOn, esc, main, toast } from "./core.js";
import { route } from "./main.js";

/* Keys a scan collected on `server` that no one has confirmed yet. */
export function pendingKeys(server = currentServer) {
  return apiOn(server, "/hostkeys/pending").then((d) => d.pending || []).catch(() => []);
}

/* Pending SSH host keys: keys a scan collected that no one has confirmed yet.
 * Backups to those hosts fail until an admin confirms (or rejects) each
 * fingerprint, so they are shown loudly. */
export function pendingKeysBanner(pending) {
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

/* Collect a cluster's hypervisor host keys for review (trusts nothing); new
 * ones then show in the banner above to confirm. */
export async function scanHostkeys(cluster) {
  try {
    const r = await api("/hostkeys/scan", { method: "POST", body: { cluster } });
    // A local hypervisor has no ssh host (and no error worth showing).
    const failed = (r.results || []).filter((x) => x.error && x.host);
    if (failed.length) toast(failed.map((x) => `${x.hypervisor}: ${x.error}`).join("; "), "error");
    if (r.changed_total) toast(`${r.changed_total} host key(s) CHANGED — check before confirming`, "error");
    else if (r.pending_total) toast(`${r.pending_total} host key(s) to confirm`, "info");
    else if (!failed.length) toast("no new host keys", "success");
  } catch (err) {
    toast(err.message, "error");
  }
  route();
}

/* `after` runs once a key was confirmed or rejected. */
export function wireHostkeyButtons(after) {
  const post = (action, body, ok) => async () => {
    try {
      await api(`/hostkeys/${action}`, { method: "POST", body });
      toast(ok, action === "confirm" ? "success" : "info");
      after();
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
