/* ---------------- virtual infrastructure ---------------- */

import { availableServers, currentServer } from "./state.js";
import {
  $,
  apiOn,
  esc,
  escJs,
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
import { openModal, serverOptionsHtml, wireForm } from "./components.js";
import { vmAddDialog } from "./vms.js";
import { route } from "./main.js";

const enc = encodeURIComponent;
const PATH = "/virtual-infrastructure";
// The kinds of virtual infrastructure, by config `type`.
const TYPES = { cloudstack: "CloudStack" };

/* [{server, items: [{...config, vms, as_of, errors}], error}] for the scope;
 * per-server yields one group with `server: null`. */
async function loadVirtualInfrastructure(refresh) {
  const ids = isAllScope() ? availableServers.map((s) => s.id) : [null];
  const q = refresh ? "?refresh=true" : "";
  return Promise.all(ids.map(async (id) => {
    const on = id || currentServer;
    try {
      const data = await apiOn(on, PATH);
      const items = await Promise.all((data.virtual_infrastructure || []).map(async (s) => {
        const vms = await apiOn(on, `${PATH}/${enc(s.name)}/vms${q}`)
          .catch((err) => ({ vms: [], errors: [err.message] }));
        return { ...s, ...vms };
      }));
      return { server: id, items };
    } catch (err) {
      return { server: id, items: [], error: err.message };
    }
  }));
}

function vmRow(vm, server) {
  const other = vm.display_name && vm.display_name !== vm.name
    ? ` <span class="muted small">(${esc(vm.display_name)})</span>` : "";
  const where = vm.hypervisor ? `${vm.cluster} · ${vm.hypervisor}` : `${vm.cluster ? `${vm.cluster} · ` : ""}no libvirt domain`;
  const backup = vm.configured
    ? `<button class="slim" onclick="openVm('${escJs(server || "")}','${escJs(vm.id)}')">Open</button>`
    : vm.cluster
      ? `<button class="slim" data-perm="inventory.write" data-server="${esc(server || "")}" data-add-cs-vm="${esc(vm.cluster)}">Add…</button>`
      : "";
  return `<tr>
    <td>${esc(vm.name)}${other}<br><span class="mono small muted">${esc(vm.id)}</span></td>
    <td class="small">${esc(vm.state || "—")}</td>
    <td class="small">${esc(vm.zone || "—")}</td>
    <td class="small">${esc(vm.host || "—")}</td>
    <td class="small">${esc(vm.project ? `${vm.project} (project)` : vm.account || "—")}</td>
    <td class="small"><span class="mono">${esc(vm.instance_name || "—")}</span><br><span class="muted">${esc(where)}</span></td>
    <td class="row-actions"><div class="actions">${backup}</div></td>
  </tr>`;
}

function serverPanel(server, s) {
  const tag = ` data-server="${esc(server || "")}"`;
  const errors = (s.errors || []).map((e) => `<div class="status-err small">⚠ ${esc(e)}</div>`).join("");
  const vms = s.vms || [];
  return `<details class="cluster panel" open>
    <summary>
      <span class="fold-caret">▸</span>
      <h2>☁ ${esc(s.name)}</h2>
      ${server ? srvChip(server) : ""}
      <span class="muted small">· ${esc(TYPES[s.type] || s.type)} · <span class="mono">${esc(s.url)}</span> · ${vms.length} VM${vms.length === 1 ? "" : "s"}${s.as_of ? ` · read ${fmtTime(s.as_of)}` : ""}</span>
      <span class="spacer"></span>
      <button class="slim" data-perm="inventory.write"${tag} data-edit-infra="${esc(s.name)}">Edit</button>
      <button class="slim danger" data-perm="inventory.write"${tag} data-rm-infra="${esc(s.name)}">Remove</button>
    </summary>
    ${errors}
    ${vms.length
      ? `<div class="table-wrap"><table><thead><tr><th>VM</th><th>State</th><th>Zone</th><th>Host</th><th>Account</th><th>Libvirt domain</th><th></th></tr></thead>
        <tbody>${vms.map((vm) => vmRow(vm, server)).join("")}</tbody></table></div>`
      : `<div class="empty">no VMs</div>`}
  </details>`;
}

export async function renderVirtualInfrastructure(opts = {}) {
  const allScope = isAllScope();
  const groups = await loadVirtualInfrastructure(opts.refresh);
  const blocks = groups.flatMap((g) => g.error
    ? [`<div class="panel status-err small">${g.server ? srvChip(g.server) + " — " : ""}${esc(g.error)}</div>`]
    : g.items.map((s) => serverPanel(g.server, s)));

  main.innerHTML = `
    <div class="toolbar"><h1>Virtual infrastructure</h1><span class="spacer"></span>
      <button id="infra-refresh">Refresh</button>
      <button class="primary" data-perm="inventory.write" id="infra-add">Add virtual infrastructure…</button></div>
    ${allScope ? fanoutCtxHtml() : serverCtxHtml()}
    <div class="note-line" style="margin-bottom:14px">VMs are matched to libvirt domains by UUID: a CloudStack VM's id is its domain's UUID.</div>
    ${blocks.length ? blocks.join("") : `<div class="panel empty">no virtual infrastructure configured</div>`}`;

  const find = (server, name) => groups.find((g) => (g.server || null) === (server || null))
    ?.items.find((s) => s.name === name);
  const noFold = (btn, fn) => btn.addEventListener("click", (e) => {
    e.preventDefault(); e.stopPropagation(); focusServer(btn.dataset.server); fn();
  });
  $("#infra-refresh").addEventListener("click", (e) => {
    e.target.disabled = true;
    e.target.textContent = "Refreshing…";
    renderVirtualInfrastructure({ refresh: true });
  });
  $("#infra-add")?.addEventListener("click", () => serverDialog(null, { pickServer: allScope }));
  main.querySelectorAll("[data-edit-infra]").forEach((btn) =>
    noFold(btn, () => serverDialog(find(btn.dataset.server, btn.dataset.editInfra))));
  main.querySelectorAll("[data-rm-infra]").forEach((btn) =>
    noFold(btn, () => removeDialog(btn.dataset.rmInfra)));
  main.querySelectorAll("[data-add-cs-vm]").forEach((btn) =>
    btn.addEventListener("click", () => { focusServer(btn.dataset.server); vmAddDialog(btn.dataset.addCsVm); }));
  gatePerms();
}

/* Add (POST) or edit (PATCH) a virtual infrastructure; CloudStack is the only
 * type. Blank keys on edit keep the stored ones; the API refuses a new URL
 * without both keys. */
function serverDialog(s, opts = {}) {
  const isNew = !s;
  const pick = isNew && opts.pickServer && availableServers.length > 1;
  const keep = isNew ? "" : ` placeholder="unchanged"`;
  const backdrop = openModal(isNew ? "Add virtual infrastructure" : `Edit ${s.name}`, `
    ${pick ? `<label class="field"><span>Backup server</span>
      <select id="i-server">${serverOptionsHtml()}</select></label>` : ""}
    ${isNew
      ? `<label class="field"><span>Name</span>
          <input type="text" id="i-name" placeholder="cloudstack" autocomplete="off"></label>`
      : `<label class="field"><span>Name (fixed)</span><span class="mono">${esc(s.name)}</span></label>`}
    ${isNew
      ? `<label class="field"><span>Type</span>
          <select id="i-type">${Object.entries(TYPES).map(([v, l]) => `<option value="${esc(v)}">${esc(l)}</option>`).join("")}</select></label>`
      : `<label class="field"><span>Type</span><span>${esc(TYPES[s.type] || s.type)}</span></label>`}
    <label class="field"><span>CloudStack API URL</span>
      <input type="text" id="i-url" class="mono" placeholder="https://cloud.example/client/api" value="${esc(s?.url || "")}"></label>
    <p class="muted small">Use the keys of an account with the Read-Only Admin role: nc-backup only reads.</p>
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
    if (pick) focusServer($("#i-server", backdrop).value);
    if (isNew) {
      if (!apiKey || !secretKey) throw new Error("both keys are required");
      const type = $("#i-type", backdrop).value;
      await apiOn(currentServer, PATH, { method: "POST", body: { type, name, ...body } });
    } else {
      await apiOn(currentServer, `${PATH}/${enc(name)}`, { method: "PATCH", body });
    }
    backdrop.remove();
    toast(`${name} ${isNew ? "added" : "saved"}`, "success");
    route();
  });
}

function removeDialog(name) {
  const backdrop = openModal(`Remove ${name}`, `
    <p class="muted">Removes it from the configuration. Its VMs stay
    configured and keep being backed up.</p>
    <div class="form-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go>Remove</button>
    </div>`);
  wireForm(backdrop, async () => {
    await apiOn(currentServer, `${PATH}/${enc(name)}`, { method: "DELETE" });
    backdrop.remove();
    toast(`${name} removed`, "success");
    route();
  });
}
