/* ---------------- fleet config (settings across all servers) ----------------
 * Drift view + write fan-out over the gateway's /fleet/config: one row per
 * allowlisted path, per-row explicit "set on all" opt-in, a confirm modal and
 * a per-server result table. Admin-only (the gateway enforces; the nav item is
 * hidden for everyone else). Secret fields render as password inputs but have
 * no reveal here — there is no single server to reveal from, and no
 * fleet-wide reveal exists by design. */

import { availableServers } from "./state.js";
import { $, callerPerms, esc, fleet, main } from "./core.js";
import {
  collectSchemaField,
  configSchema,
  schemaFieldHtml,
  schemaNodeAt,
  stripOmitted,
  wireSchemaForm,
  wireSecretFields,
} from "./config.js";
import { openModal, wireForm } from "./components.js";

function valueHtml(row) {
  const secrets = row.secret_fields.map((s) => {
    const per = Object.entries(s.set).map(([sid, isSet]) =>
      `${esc(sid)}: ${isSet ? "set" : "not set"}`).join(", ");
    return `<div class="muted small">${esc(s.path.split(".").pop())} — ${per} (never compared)</div>`;
  }).join("");
  if (row.agree) {
    return `<span class="mono">${esc(JSON.stringify(row.common))}</span>${secrets}`;
  }
  const per = Object.entries(row.values).map(([sid, v]) =>
    `<div><span class="muted">${esc(sid)}:</span> <span class="mono">${esc(JSON.stringify(v))}</span></div>`).join("");
  const missing = row.missing.length
    ? `<div class="muted small">missing on: ${esc(row.missing.join(", "))}</div>` : "";
  return per + missing + secrets;
}

/* Nest a dotted-path value into a merge-patch body. */
function assign(body, path, value) {
  const parts = path.split(".");
  let node = body;
  for (const p of parts.slice(0, -1)) node = node[p] ??= {};
  node[parts.at(-1)] = value;
}

function resultHtml(result) {
  const pill = {
    applied: "pill-succeeded",
    rejected: "pill-failed",
    unreachable: "pill-failed",
    unknown: "pill-pending",
  };
  const rows = Object.entries(result.servers).map(([sid, s]) => `<tr>
      <td class="mono">${esc(sid)}</td>
      <td><span class="pill ${pill[s.outcome] || "pill-neutral"}">${esc(s.outcome)}</span></td>
      <td>${s.verified === undefined ? "—" : s.verified ? "yes" : "no"}</td>
      <td class="small">${esc(s.error || "")}</td>
    </tr>`).join("");
  return `<p>Outcome: <b>${esc(result.outcome)}</b>${result.outcome === "aborted"
    ? " — nothing was written on any server" : ""}</p>
    <table><thead><tr><th>Server</th><th>Outcome</th><th>Verified</th><th>Detail</th></tr></thead>
    <tbody>${rows}</tbody></table>`;
}

export async function renderFleetConfig() {
  const [data, , perms] = await Promise.all([
    fleet("/config"), configSchema(), callerPerms(),
  ]);

  function render() {
    const errors = Object.entries(data.errors || {}).map(([sid, err]) =>
      `<div class="form-warning">${esc(sid)}: ${esc(err)}</div>`).join("");
    const tableRows = data.rows.map((row) => {
      const leaf = row.path.split(".").pop();
      const node = schemaNodeAt(row.path);
      return `<tr>
        <td class="mono">${esc(row.path)}</td>
        <td>${row.agree ? `<span class="pill pill-succeeded">agree</span>` : `<span class="pill pill-pending">drift</span>`}</td>
        <td>${valueHtml(row)}</td>
        <td>
          <label class="check"><input type="checkbox" data-set-path="${esc(row.path)}"> set on all</label>
          <div data-input-for="${esc(row.path)}" hidden>
            ${node ? schemaFieldHtml(leaf, node, row.agree ? row.common : undefined, row.path) : ""}
          </div>
        </td>
      </tr>`;
    }).join("");
    const servers = availableServers.map((s) =>
      `<label class="check"><input type="checkbox" data-server="${esc(s.id)}" checked> ${esc(s.label)}</label>`).join(" ");
    main.innerHTML = `<div class="pagehead"><h1>Fleet settings</h1>
      <div class="sub">Notification and retention settings compared across every server; tick a row to set it everywhere. Writes validate on every server first — any failure aborts the whole request.</div></div>
      ${errors}
      <div class="panel">
        <table><thead><tr><th>Setting</th><th>Status</th><th>Values</th><th>Set on all</th></tr></thead>
        <tbody>${tableRows}</tbody></table>
        <div class="toolbar" style="margin-top:14px">
          <span class="muted small">Servers:</span> ${servers}
          <span class="spacer"></span>
          <div class="form-error" id="fc-error"></div>
          <button class="primary" id="fc-apply">Apply to selected servers…</button>
        </div>
      </div>`;
    const panel = $("#main .panel");
    wireSchemaForm(panel);
    wireSecretFields(panel, null); // no reveal in fleet scope, by design
    panel.querySelectorAll("[data-set-path]").forEach((box) => {
      box.addEventListener("change", () => {
        panel.querySelector(`[data-input-for="${box.dataset.setPath}"]`).hidden = !box.checked;
      });
    });
    $("#fc-apply").onclick = () => confirmAndApply(panel);
  }

  function collect(panel) {
    const body = {};
    const paths = [];
    for (const box of panel.querySelectorAll("[data-set-path]:checked")) {
      const path = box.dataset.setPath;
      const value = collectSchemaField(schemaNodeAt(path), panel, path);
      if (value === null) {
        throw new Error(`${path}: empty/none is not settable fleet-wide (null would reinstall the server default)`);
      }
      assign(body, path, value);
      paths.push(path);
    }
    const { body: cleaned } = stripOmitted(body);
    return { body: cleaned, paths };
  }

  function confirmAndApply(panel) {
    const err = $("#fc-error");
    err.textContent = "";
    let collected;
    try { collected = collect(panel); }
    catch (e) { err.textContent = e.message; return; }
    if (!collected.paths.length) { err.textContent = "tick at least one setting"; return; }
    const servers = [...panel.querySelectorAll("[data-server]:checked")].map((b) => b.dataset.server);
    if (!servers.length) { err.textContent = "select at least one server"; return; }
    // Paths and server ids only — never echo values (a typed secret stays in
    // its input).
    const backdrop = openModal("Apply fleet settings", `
      <p>Set <b>${collected.paths.map((p) => esc(p)).join("</b>, <b>")}</b>
      on <b>${servers.map((s) => esc(s)).join("</b>, <b>")}</b>?</p>
      <p class="muted small">Every server validates the change first; any failure aborts the whole write.</p>
      <div class="form-error"></div>
      <div class="modal-actions">
        <button data-cancel>Cancel</button>
        <button class="primary" data-go>Apply</button>
      </div>`);
    wireForm(backdrop, async () => {
      // Raw fetch rather than fleet(): 207 (partial) and 409 (aborted) carry
      // the same per-server result body that 200 does, and must render as a
      // result table, not a thrown error string.
      const resp = await fetch(
        `/fleet/config?servers=${servers.map(encodeURIComponent).join(",")}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(collected.body),
        },
      );
      const payload = await resp.json().catch(() => null);
      if (!payload || !payload.outcome) {
        const d = payload?.detail;
        throw new Error(
          typeof d === "string" ? d
            : Array.isArray(d)
              ? d.map((e) => `${(e.loc || []).join(".")}: ${e.msg}`).join("\n")
              : `${resp.status} ${resp.statusText}`,
        );
      }
      backdrop.remove();
      const done = openModal("Fleet write result", `${resultHtml(payload)}
        <div class="modal-actions"><button data-cancel>Close</button></div>`);
      wireForm(done, null);
      const refreshed = await fleet("/config");
      data.rows = refreshed.rows;
      data.errors = refreshed.errors;
      render();
    });
  }

  if (!perms.admin) {
    main.innerHTML = `<h1>Fleet settings</h1>
      <div class="panel muted">Requires the <span class="mono">config.admin</span> permission.</div>`;
    return;
  }
  render();
}
