/* ---------------- config (schema-driven) ----------------
 * Forms are generated from the backup package's own pydantic models: the
 * gateway imports nc_backup.config.AppConfig and serves its JSON schema at
 * /ui/schema (no schema endpoint on the backup API, no duplicated schema).
 * Types, enums, nullability and the notifications-provider union all come
 * from there, so the forms can't drift from the server's validation. */

import { $, api, callerPerms, esc, fmtSize, main, parseSize, toast } from "./core.js";

let CONFIG_SCHEMA = null;
export async function configSchema() {
  if (!CONFIG_SCHEMA) {
    const response = await fetch("/ui/schema");
    if (!response.ok) throw new Error("cannot load the config schema from the gateway");
    CONFIG_SCHEMA = await response.json();
  }
  return CONFIG_SCHEMA;
}
export const schemaDef = (name) => CONFIG_SCHEMA.$defs[name];

export const resolveRef = (node) => (node && node.$ref ? schemaDef(node.$ref.split("/").pop()) : node);

/* Placeholder value for a secret field to be omitted from the request body:
 * empty, still showing the redaction mask, or revealed but untouched. Omitting
 * keeps the stored value (the save switches to PATCH merge semantics). */
const OMIT = Symbol("omit");
const REDACTED = "***";

/* The raw schema node for a dotted config path (e.g. "notifications.provider"):
 * walk properties, resolving $refs between hops. Returns undefined if absent. */
export function schemaNodeAt(dottedPath) {
  let node = CONFIG_SCHEMA;
  for (const part of dottedPath.split(".")) {
    const resolved = resolveRef(unwrapNullable(node).node);
    node = resolved?.properties?.[part];
    if (!node) return undefined;
  }
  return node;
}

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

export function schemaFieldHtml(key, rawNode, value, path) {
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
  // A byte count (json_schema_extra {"unit": "bytes"}): a size-aware text input,
  // because the raw integer is unreadable and its spinner steps by 1. Prefilled
  // exactly (fmtSize), parsed back by parseSize on collect.
  if (node.unit === "bytes") {
    return `<label class="field"><span>${esc(key)} <span class="muted">(e.g. 2GB, 512MiB${
      node.minimum === 0 ? "; 0 = unlimited" : ""})</span></span>
      <input type="text" id="${esc(id)}" class="mono" data-kind="bytes"
        data-nullable="${nullable}" placeholder="2GB"
        value="${esc(fmtSize(value ?? node.default))}"></label>`;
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
    // Declared secret (json_schema_extra {"secret": true} on the model field):
    // a password input, never prefilled beyond the redaction mask. The reveal
    // button stays hidden until the page opts in (admin, single-server scope).
    if (node.secret) {
      return `<label class="field"><span>${esc(key)}</span>
        <span class="secret-wrap">
          <input type="password" id="${esc(id)}" class="mono" data-secret="true"
            autocomplete="off" value="${esc(value ?? "")}">
          <button type="button" class="reveal-secret" data-reveal="${esc(path)}" hidden
            title="reveal stored value">👁</button>
        </span></label>`;
    }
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

export function collectSchemaObject(def, root, prefix, skip = []) {
  const out = {};
  for (const [key, node] of Object.entries(def.properties || {})) {
    if (skip.includes(key)) continue;
    out[key] = collectSchemaField(node, root, prefix ? `${prefix}.${key}` : key);
  }
  return out;
}

export function collectSchemaField(rawNode, root, path) {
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
  if (el.dataset.secret === "true") {
    // Empty, still-masked, or revealed-but-untouched → omit so the stored
    // secret survives; only a value the user actually typed is ever sent.
    const untouched = el.dataset.revealed === "true" && el.dataset.dirty !== "true";
    if (el.value === "" || el.value === REDACTED || untouched) return OMIT;
    return el.value;
  }
  if (el.dataset.kind === "json") {
    try { return JSON.parse(el.value); }
    catch { throw new Error(`${path}: invalid JSON`); }
  }
  if (el.dataset.kind === "bytes") {
    const bytes = parseSize(el.value);  // null = empty, NaN = junk
    if (Number.isNaN(bytes)) throw new Error(`${path}: invalid size (try 2GB, 512MiB)`);
    if (bytes === null && el.dataset.nullable !== "true") {
      throw new Error(`${path}: a size is required (0 = unlimited)`);
    }
    return bytes;
  }
  if (el.dataset.kind === "strlist") return el.value.split(",").map((s) => s.trim()).filter(Boolean);
  if (el.type === "checkbox") return el.checked;
  if (el.type === "number") return el.value === "" ? null : Number(el.value);
  if (el.value === "" && el.dataset.nullable === "true") return null;
  return el.value;
}

/* Remove OMIT markers (dropped secret inputs) from a collected body. Returns
 * the cleaned body plus the drop count — nonzero means the save must use
 * PATCH, whose merge semantics keep the stored value for an omitted field. */
export function stripOmitted(value) {
  let dropped = 0;
  const walk = (v) => {
    if (v && typeof v === "object" && !Array.isArray(v)) {
      const out = {};
      for (const [k, sub] of Object.entries(v)) {
        if (sub === OMIT) { dropped += 1; continue; }
        out[k] = walk(sub);
      }
      return out;
    }
    return v;
  };
  return { body: walk(value), dropped };
}

/* Reveal/re-mask behaviour for secret inputs, delegated so union re-renders
 * keep working. `revealPath` maps a form-relative path to the dotted config
 * path and is null where revealing is unavailable (non-admin, fleet scope) —
 * then the buttons simply stay hidden. Values are fetched one deliberate
 * (audited) POST at a time, never prefetched, and re-masked on blur. */
export function wireSecretFields(root, revealPath) {
  if (revealPath) root.querySelectorAll("[data-reveal]").forEach((b) => { b.hidden = false; });
  const remask = (input) => {
    input.type = "password";
    if (input.dataset.revealed === "true" && input.dataset.dirty !== "true") {
      input.value = REDACTED;
      delete input.dataset.revealed;
    }
  };
  root.addEventListener("input", (ev) => {
    if (ev.target.dataset?.secret === "true") ev.target.dataset.dirty = "true";
  });
  root.addEventListener("focusout", (ev) => {
    if (ev.target.dataset?.secret === "true") remask(ev.target);
  });
  root.addEventListener("click", async (ev) => {
    const btn = ev.target.closest("[data-reveal]");
    if (!btn || !revealPath) return;
    const input = root.querySelector(`[id="sf-${btn.dataset.reveal}"]`);
    if (!input) return;
    if (input.type !== "password") { remask(input); return; }
    if (input.value === REDACTED && input.dataset.dirty !== "true") {
      try {
        const res = await api("/config/secret", {
          method: "POST", body: { path: revealPath(btn.dataset.reveal) },
        });
        input.value = res.value;
        input.dataset.revealed = "true";
      } catch (err) { toast(err.message, "error"); return; }
    }
    input.type = "text";
  });
}

export function wireSchemaForm(root) {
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
  // clusters/hypervisors/VMs are managed on the Virtual infrastructure page, and
  // repositories on the dedicated Repositories page — not as raw JSON here.
  // `enabled` is the service-level flag owned by serve-api (not part of the
  // AppConfig schema the UI edits), so it gets no tab. Config writes are
  // admin-only; everyone else gets the whole page read-only.
  const sections = Object.keys(config)
    .filter((s) => s !== "clusters" && s !== "enabled" && s !== "repositories");
  let active = sections[0];

  function tabBody() {
    const footer = perms.admin
      ? `<div class="form-error" id="cfg-error"></div>
      <div class="modal-actions" style="justify-content:flex-start">
        <button class="primary" id="cfg-save">Save ${esc(active)}</button>
      </div>`
      : "";
    // every shown section is a pydantic object (clusters is managed elsewhere)
    return schemaObjectHtml(resolveRef(CONFIG_SCHEMA.properties[active]), config[active], "") + footer;
  }

  // Config writes are admin-only: for anyone else the whole form is read-only
  // (no per-field gating — one condition for the page).
  function gateFields(root) {
    if (perms.admin) return;
    root.querySelectorAll("input, select, textarea, [data-union]").forEach((el) => {
      el.disabled = true;
      el.title = "admin only";
    });
  }

  function collect() {
    return collectSchemaObject(resolveRef(CONFIG_SCHEMA.properties[active]), $("#cfg-body"), "");
  }

  function render() {
    const gateNote = perms.admin ? "" :
      ` Editing requires the <span class="admin-only-tag">config.admin</span> permission — the form is read-only.`;
    // Embedded (server-detail Config tab) drops the page H1 — the detail page
    // supplies its own header.
    const head = opts.embedded ? "" : `<h1>Config</h1>`;
    root.innerHTML = `${head}
      <p class="muted small">Saving replaces the whole section (the full config is re-validated
      server-side, other sections untouched). Secrets are shown masked; leave one masked to keep
      its stored value.${gateNote}</p>
      <div class="tabs">${sections.map((s) =>
      `<button class="tab ${s === active ? "active" : ""}" data-tab="${esc(s)}">${esc(s)}</button>`).join("")}</div>
      <div class="panel" id="cfg-body">${tabBody()}</div>`;
    wireSchemaForm($("#cfg-body"));
    // Reveal is admin-only and single-server: it maps the form path onto this
    // server's audited POST /config/secret.
    wireSecretFields($("#cfg-body"), perms.admin ? (p) => `${active}.${p}` : null);
    gateFields($("#cfg-body"));
    root.querySelectorAll("[data-tab]").forEach((tab) => {
      tab.onclick = () => { active = tab.dataset.tab; render(); };
    });
    if (!perms.admin) return;
    $("#cfg-save").onclick = async () => {
      let collected;
      try { collected = stripOmitted(collect()); }
      catch (err) { $("#cfg-error").textContent = err.message; return; }
      // A dropped (kept-as-stored) secret forces PATCH: merge semantics leave
      // the omitted field untouched, where PUT would require re-sending it.
      const method = collected.dropped ? "PATCH" : "PUT";
      try {
        config[active] = await api(`/config/${encodeURIComponent(active)}`, { method, body: collected.body });
        toast(`config section '${active}' saved`, "success");
        render();
      } catch (err) {
        $("#cfg-error").textContent = err.message;
      }
    };
  }
  render();
}
