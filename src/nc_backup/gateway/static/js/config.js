/* ---------------- config (schema-driven) ----------------
 * Forms are generated from the backup package's own pydantic models: the UI
 * server imports nc_backup.config.AppConfig and serves its JSON schema at
 * /ui/schema (no schema endpoint on the backup API, no duplicated schema).
 * Types, enums, nullability and the notifications-provider union all come
 * from there, so the forms can't drift from the server's validation. */

import { $, api, callerPerms, esc, main, toast } from "./core.js";

let CONFIG_SCHEMA = null;
export async function configSchema() {
  if (!CONFIG_SCHEMA) {
    const response = await fetch("/ui/schema");
    if (!response.ok) throw new Error("cannot load the config schema from the UI server");
    CONFIG_SCHEMA = await response.json();
  }
  return CONFIG_SCHEMA;
}
export const schemaDef = (name) => CONFIG_SCHEMA.$defs[name];

/* Mirrors the backend's `_non_admin_may_change`: a dotted config path is
 * editable if the caller is admin, or the path equals / sits beneath a
 * whitelisted prefix. */
function pathEditable(fullPath, perms) {
  if (perms.admin) return true;
  return perms.editablePaths.some((p) => fullPath === p || fullPath.startsWith(`${p}.`));
}

/* Whether a top-level section has any non-admin-editable field (else its tab is
 * hidden for non-admins — e.g. `api`). */
function sectionEditable(section, perms) {
  if (perms.admin) return true;
  return perms.editablePaths.some(
    (p) => p === section || p.startsWith(`${section}.`) || section.startsWith(`${p}.`),
  );
}
const resolveRef = (node) => (node && node.$ref ? schemaDef(node.$ref.split("/").pop()) : node);

/* anyOf [X, null] → {node: X, nullable: true} */
function unwrapNullable(node) {
  if (!node.anyOf) return { node, nullable: false };
  const members = node.anyOf.filter((n) => n.type !== "null");
  return {
    node: members.length === 1 ? members[0] : { anyOf: members },
    nullable: members.length !== node.anyOf.length,
  };
}

/* $ref members of an anyOf carrying a `type` discriminator — the
 * notifications provider union. New providers appear automatically. */
function unionMemberDefs(node) {
  if (!node.anyOf) return [];
  return node.anyOf
    .filter((n) => n.$ref).map((n) => n.$ref.split("/").pop())
    .filter((name) => {
      const t = schemaDef(name)?.properties?.type;
      return t !== undefined && (t.const ?? t.default) !== undefined;
    });
}
const discriminatorOf = (defName) => {
  const t = schemaDef(defName).properties.type;
  return t.const ?? t.default;
};

function schemaObjectHtml(def, value, prefix, skip = []) {
  return Object.entries(def.properties || {})
    .filter(([key]) => !skip.includes(key))
    .map(([key, node]) =>
      schemaFieldHtml(key, node, value == null ? undefined : value[key], prefix ? `${prefix}.${key}` : key))
    .join("");
}

function schemaFieldHtml(key, rawNode, value, path) {
  const union = unionMemberDefs(rawNode);
  const { node: bare, nullable } = unwrapNullable(rawNode);
  if (union.length) {
    const current = union.find((n) => discriminatorOf(n) === value?.type) || null;
    return `<div class="field"><span class="field-label">${esc(key)}</span>
      <select data-union="${esc(path)}">
        ${nullable ? `<option value="">none</option>` : ""}
        ${union.map((n) => `<option value="${esc(n)}" ${n === current ? "selected" : ""}>${esc(discriminatorOf(n))}</option>`).join("")}
      </select>
      <div data-union-fields="${esc(path)}">
        ${current ? `<fieldset class="nested">${schemaObjectHtml(schemaDef(current), value, path, ["type"])}</fieldset>` : ""}
      </div></div>`;
  }
  const node = resolveRef(bare);
  const id = `sf-${path}`;
  if (node.enum) {
    return `<label class="field"><span>${esc(key)}</span>
      <select id="${esc(id)}" data-nullable="${nullable}">
        ${nullable ? `<option value="" ${value == null ? "selected" : ""}>—</option>` : ""}
        ${node.enum.map((v) => `<option ${v === (value ?? node.default) ? "selected" : ""}>${esc(v)}</option>`).join("")}
      </select></label>`;
  }
  if (node.type === "boolean") {
    return `<label class="check"><input type="checkbox" class="toggle" id="${esc(id)}" ${(value ?? node.default) ? "checked" : ""}> ${esc(key)}</label>`;
  }
  if (node.type === "integer" || node.type === "number") {
    return `<label class="field"><span>${esc(key)}${nullable ? ' <span class="muted">(empty = null/default)</span>' : ""}</span>
      <input type="number" id="${esc(id)}" data-nullable="${nullable}"
        ${node.type === "integer" ? 'step="1"' : ""}
        ${node.minimum != null ? `min="${node.minimum}"` : ""}
        ${node.exclusiveMinimum != null ? `min="${node.exclusiveMinimum + 1}"` : ""}
        value="${esc(value ?? node.default ?? "")}"></label>`;
  }
  if (node.type === "string") {
    return `<label class="field"><span>${esc(key)}${nullable ? ' <span class="muted">(empty = null)</span>' : ""}</span>
      <input type="text" id="${esc(id)}" class="mono" data-nullable="${nullable}" value="${esc(value ?? node.default ?? "")}"></label>`;
  }
  if (node.type === "array" && resolveRef(node.items || {}).type === "string") {
    return `<label class="field"><span>${esc(key)} <span class="muted">(comma-separated list)</span></span>
      <input type="text" id="${esc(id)}" class="mono" data-kind="strlist" value="${esc((value || []).join(", "))}"></label>`;
  }
  if (node.type === "object" && node.properties) {
    const body = schemaObjectHtml(node, value, path);
    if (nullable) {
      const on = value != null;
      return `<div class="subform">
        <label class="check"><input type="checkbox" class="toggle" data-null-toggle="${esc(path)}" ${on ? "checked" : ""}>
          ${esc(key)} <span class="muted small">(off = null)</span></label>
        <fieldset class="nested" data-fields-for="${esc(path)}" ${on ? "" : "hidden"}>${body}</fieldset>
      </div>`;
    }
    return `<fieldset class="nested"><legend>${esc(key)}</legend>${body}</fieldset>`;
  }
  return `<label class="field"><span>${esc(key)} <span class="muted">(JSON)</span></span>
    <textarea class="json-edit" style="min-height:90px" id="${esc(id)}" data-kind="json">${esc(JSON.stringify(value ?? node.default ?? null, null, 2))}</textarea></label>`;
}

function collectSchemaObject(def, root, prefix, skip = []) {
  const out = {};
  for (const [key, node] of Object.entries(def.properties || {})) {
    if (skip.includes(key)) continue;
    out[key] = collectSchemaField(node, root, prefix ? `${prefix}.${key}` : key);
  }
  return out;
}

function collectSchemaField(rawNode, root, path) {
  const union = unionMemberDefs(rawNode);
  const { node: bare, nullable } = unwrapNullable(rawNode);
  if (union.length) {
    const select = root.querySelector(`[data-union="${path}"]`);
    if (!select || !select.value) return null;
    const member = collectSchemaObject(schemaDef(select.value), root, path, ["type"]);
    member.type = discriminatorOf(select.value);
    return member;
  }
  const node = resolveRef(bare);
  if (node.type === "object" && node.properties) {
    const toggle = root.querySelector(`[data-null-toggle="${path}"]`);
    if (nullable && toggle && !toggle.checked) return null;
    return collectSchemaObject(node, root, path);
  }
  const el = root.querySelector(`[id="sf-${path}"]`);
  if (!el) return null;
  if (el.dataset.kind === "json") {
    try { return JSON.parse(el.value); }
    catch { throw new Error(`${path}: invalid JSON`); }
  }
  if (el.dataset.kind === "strlist") return el.value.split(",").map((s) => s.trim()).filter(Boolean);
  if (el.type === "checkbox") return el.checked;
  if (el.type === "number") return el.value === "" ? null : Number(el.value);
  if (el.value === "" && el.dataset.nullable === "true") return null;
  return el.value;
}

function wireSchemaForm(root) {
  root.querySelectorAll("[data-null-toggle]").forEach((toggle) => {
    toggle.addEventListener("change", () => {
      const fields = root.querySelector(`[data-fields-for="${toggle.dataset.nullToggle}"]`);
      if (fields) fields.hidden = !toggle.checked;
    });
  });
  root.querySelectorAll("[data-union]").forEach((select) => {
    select.addEventListener("change", () => {
      const container = root.querySelector(`[data-union-fields="${select.dataset.union}"]`);
      container.innerHTML = select.value
        ? `<fieldset class="nested">${schemaObjectHtml(schemaDef(select.value), null, select.dataset.union, ["type"])}</fieldset>`
        : "";
    });
  });
}

export async function renderConfig(root = main, opts = {}) {
  const [config, , perms] = await Promise.all([api("/config"), configSchema(), callerPerms()]);
  // clusters/hypervisors/VMs are managed on the dedicated Clusters page, and
  // repositories on the dedicated Repositories page — not as raw JSON here.
  // `enabled` is the service-level flag owned by serve-api (not part of the
  // AppConfig schema the UI edits), so it gets no tab. A non-admin only sees
  // sections it can edit at least one field in (so `api`, which is entirely
  // admin-only, gets no tab).
  const sections = Object.keys(config)
    .filter((s) => s !== "clusters" && s !== "enabled" && s !== "repositories")
    .filter((s) => sectionEditable(s, perms));
  let active = sections[0];

  function tabBody() {
    const footer = `<div class="form-error" id="cfg-error"></div>
      <div class="modal-actions" style="justify-content:flex-start">
        <button class="primary" id="cfg-save">Save ${esc(active)}</button>
      </div>`;
    // every shown section is a pydantic object (clusters is managed elsewhere)
    return schemaObjectHtml(resolveRef(CONFIG_SCHEMA.properties[active]), config[active], "") + footer;
  }

  // Disable inputs a non-admin may not edit (their current values are kept in
  // the DOM, so the full-section save round-trips unchanged and passes the
  // backend check). Admins skip this entirely.
  function gateFields(root) {
    if (perms.admin) return;
    root.querySelectorAll('[id^="sf-"]').forEach((el) => {
      const fullPath = `${active}.${el.id.slice(3)}`;
      if (pathEditable(fullPath, perms)) return;
      el.disabled = true;
      el.title = "admin only";
      const label = el.closest(".field, .check");
      if (label) label.classList.add("admin-only");
    });
  }

  function collect() {
    return collectSchemaObject(resolveRef(CONFIG_SCHEMA.properties[active]), $("#cfg-body"), "");
  }

  function render() {
    const gateNote = perms.admin ? "" :
      ` Fields marked <span class="admin-only-tag">admin only</span> can only be changed with the admin certificate.`;
    // Embedded (server-detail Config tab) drops the page H1 — the detail page
    // supplies its own header.
    const head = opts.embedded ? "" : `<h1>Config</h1>`;
    root.innerHTML = `${head}
      <p class="muted small">Saving replaces the whole section (the full config is re-validated
      server-side, other sections untouched). Secrets are shown redacted — re-enter them before
      saving a section that contains any.${gateNote}</p>
      <div class="tabs">${sections.map((s) =>
      `<button class="tab ${s === active ? "active" : ""}" data-tab="${esc(s)}">${esc(s)}</button>`).join("")}</div>
      <div class="panel" id="cfg-body">${tabBody()}</div>`;
    wireSchemaForm($("#cfg-body"));
    gateFields($("#cfg-body"));
    root.querySelectorAll("[data-tab]").forEach((tab) => {
      tab.onclick = () => { active = tab.dataset.tab; render(); };
    });
    $("#cfg-save").onclick = async () => {
      let body;
      try { body = collect(); }
      catch (err) { $("#cfg-error").textContent = err.message; return; }
      try {
        config[active] = await api(`/config/${encodeURIComponent(active)}`, { method: "PUT", body });
        toast(`config section '${active}' saved`, "success");
        render();
      } catch (err) {
        $("#cfg-error").textContent = err.message;
      }
    };
  }
  render();
}
