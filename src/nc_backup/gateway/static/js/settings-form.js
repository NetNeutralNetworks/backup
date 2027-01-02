/* ---------------- backup settings, with inheritance ---------------- */

/* One form for every level that sets backup settings: a cluster's default, a
 * rule, a VM. Each setting is either set at this level or inherited, in which
 * case its inputs show the inherited value, disabled. */

import { $, api, esc, fmtBytes, parseSize } from "./core.js";
import { ROTATION_HELP, SCHEDULE_HELP, cronFieldHtml, cronShort, wireCronField } from "./components.js";
import { configSchema, schemaDef } from "./config.js";

/* What applies when no level sets a setting (config.BackupSettings). */
const BUILTIN = {
  type: "auto", repository: null, schedule: null, rotation: "0 0 1 * *", threshold: null,
  retention: null, compress: false, compress_level: null, compress_chunk_size: null,
  raw: false, verify: true,
};
/* virtnbdbackup --chunk-size: a multiple of 64 KiB, up to the service's limit. */
const CHUNK = { KiB: 1024, MiB: 1048576, step: 65536, max: 33554432 };
const compressText = (s) => `level ${s.compress_level || 1}${
  s.compress_chunk_size ? `, ${fmtBytes(s.compress_chunk_size)} chunks` : ""}`;
export const BUILTIN_SOURCE = "built-in default";

function fmtRetention(policy) {
  return policy ? `keep ${policy.count} ${policy.unit}` : "keep forever";
}

/* What the dialogs need from the server: {backupCfg, units, repositories}. */
export async function settingsContext() {
  const [backupCfg, units, repositories] = await Promise.all([
    api("/config/backup").catch(() => null),
    configSchema().then(() => schemaDef("RetentionUnit").enum)
      .catch(() => ["rotations", "days", "weeks", "months"]),
    api("/repositories").then((d) => d.repositories || []).catch(() => []),
  ]);
  return { backupCfg, units, repositories };
}

/* `levels`: [[label, settings], …], least specific first. Returns what they
 * add up to and, per setting, the label of the level it comes from. */
export function inheritFrom(levels) {
  const values = { ...BUILTIN };
  const from = Object.fromEntries(Object.keys(BUILTIN).map((k) => [k, BUILTIN_SOURCE]));
  for (const [label, settings] of levels) {
    for (const [k, v] of Object.entries(settings || {})) {
      if (!(k in BUILTIN)) continue;
      values[k] = v;
      from[k] = label;
    }
  }
  return { values, from };
}

/* One line for tables: the settings a level sets itself. */
export function settingsSummary(s) {
  const parts = [];
  if ("type" in s) parts.push(s.type);
  if ("schedule" in s) parts.push(s.schedule ? cronShort(s.schedule) : "manual");
  if ("rotation" in s && s.rotation) parts.push(`rotate ${cronShort(s.rotation)}`);
  if ("retention" in s && s.retention) parts.push(fmtRetention(s.retention));
  if ("repository" in s) parts.push(`→ ${s.repository || "default repository"}`);
  if ("threshold" in s && s.threshold != null) parts.push(`threshold ${s.threshold}`);
  if ("compress" in s) parts.push(s.compress ? `compress ${compressText(s)}` : "no compress");
  if ("raw" in s) parts.push(s.raw ? "raw disks" : "no raw disks");
  if ("verify" in s) parts.push(s.verify ? "verify" : "no verify");
  return parts.join(" · ");
}

/* [[setting, label, value]]: a VM's effective settings, for reading. */
export function settingRows(s, backupCfg) {
  const onOff = (v) => (v ? "on" : "off");
  return [
    ["type", "Type", s.type],
    ["repository", "Repository", s.repository || "default repository"],
    ["schedule", "Schedule", s.schedule ? `${cronShort(s.schedule)} (${s.schedule})` : "manual"],
    ...(s.type === "copy" ? [] : [["rotation", "Rotation", s.rotation ? `${cronShort(s.rotation)} (${s.rotation})` : "—"]]),
    ["threshold", "Incremental threshold", s.threshold != null ? fmtBytes(s.threshold) : "none"],
    ["retention", "Retention", s.retention ? fmtRetention(s.retention)
      : `server default${backupCfg ? ` (${fmtRetention(backupCfg.retention)})` : ""}`],
    ["compress", "Compress", s.compress ? `on, ${compressText(s)}` : "off"],
    ["raw", "Raw disks", onOff(s.raw)],
    ["verify", "Verify after backup", onOff(s.verify)],
  ];
}

function inh(field, own, body) {
  return `<div class="inh" data-inh="${field}" data-own="${own ? 1 : 0}">
    <div class="inh-head"><span class="inh-src"></span>
      <button type="button" class="link" data-inh-toggle></button></div>
    <fieldset${own ? "" : " disabled"}>${body}</fieldset>
  </div>`;
}

/* `own`: the settings this level sets. `inherited`/`from`: see inheritFrom. */
export function settingsFormHtml(p, ctx, { own }) {
  const has = (k) => k in own;
  const levels = Array.from({ length: 16 }, (_, i) => {
    const v = i + 1;
    const label = v === 1 ? "1 (fastest, default)" : v === 16 ? "16 (smallest)" : String(v);
    return `<option value="${v}">${label}</option>`;
  }).join("");
  return `<div class="settings-form" id="${p}-settings">
    ${inh("type", has("type"), `<label class="field"><span>Type</span>
      <select id="${p}-type">
        <option value="auto">auto (full + incremental chain)</option>
        <option value="copy">copy (standalone full)</option>
      </select></label>`)}
    ${inh("repository", has("repository"), `<label class="field"><span>Backup repository (where new backups are written)</span>
      <select id="${p}-repository"><option value="">(default repository)</option>
        ${ctx.repositories.map((r) => `<option value="${esc(r.name)}">${esc(r.name)}${r.default ? " · default" : ""}</option>`).join("")}
      </select></label>`)}
    ${inh("schedule", has("schedule"), cronFieldHtml(`${p}-schedule`, "Schedule", "", "0 2 * * *", SCHEDULE_HELP, "schedule"))}
    <div id="${p}-rotation-row">${inh("rotation", has("rotation"), cronFieldHtml(`${p}-rotation`, "Rotation", "", "0 0 1 * *", ROTATION_HELP, "rotation"))}</div>
    ${inh("threshold", has("threshold"), `<label class="field"><span>Incremental threshold (e.g. 1MB; skip an inc/diff when less than this changed — fulls always run)</span>
      <input type="text" id="${p}-threshold"></label>`)}
    ${inh("retention", has("retention"), `<div class="field"><span class="field-label">Retention</span>
      <div style="display:flex; gap:10px; align-items:flex-end">
        <label class="field" style="flex:1; margin:0"><span>Keep count</span>
          <input type="number" id="${p}-ret-count" min="1" step="1"></label>
        <label class="field" style="flex:1; margin:0"><span>Unit</span>
          <select id="${p}-ret-unit">${ctx.units.map((u) => `<option>${esc(u)}</option>`).join("")}</select></label>
      </div>
      <div class="muted small" id="${p}-ret-note"></div></div>`)}
    ${inh("compress", has("compress"), `<label class="check"><input type="checkbox" class="toggle" id="${p}-compress"> compress</label>
      <label class="field" id="${p}-clevel-row"><span>Compression level (lz4, zstd for Ceph RBD; higher = smaller but slower)</span>
        <select id="${p}-clevel">${levels}</select></label>
      <div class="field" id="${p}-chunk-row"><span class="field-label">Compression chunk size (file disks; smaller maps faster, compresses a little less)</span>
        <div style="display:flex; gap:10px">
          <input type="number" id="${p}-chunk" style="flex:1">
          <select id="${p}-chunk-unit"><option>KiB</option><option selected>MiB</option></select>
        </div>
        <div class="muted small" id="${p}-chunk-note">A multiple of 64 KiB, from 64 KiB to 32 MiB. Empty: 32 MiB.</div></div>`)}
    ${inh("raw", has("raw"), `<label class="check"><input type="checkbox" class="toggle" id="${p}-raw"> include raw (non-qcow2) disks (full/copy backups only)</label>`)}
    ${inh("verify", has("verify"), `<label class="check"><input type="checkbox" class="toggle" id="${p}-verify"> verify each backup after it completes</label>`)}
  </div>`;
}

/* `level`: what this level is called ("this VM"). */
export function wireSettingsForm(root, p, ctx, { own, inherited, from, level }) {
  const q = (id) => $(`#${p}-${id}`, root);
  const fire = (el, type) => el.dispatchEvent(new Event(type, { bubbles: true }));
  const fill = {
    type: (v) => { q("type").value = v.type; fire(q("type"), "change"); },
    repository: (v) => { q("repository").value = v.repository || ""; },
    schedule: (v) => { q("schedule").value = v.schedule || ""; fire(q("schedule"), "input"); },
    rotation: (v) => { q("rotation").value = v.rotation || ""; fire(q("rotation"), "input"); },
    threshold: (v) => { q("threshold").value = v.threshold ?? ""; },
    retention: (v) => {
      const policy = v.retention || ctx.backupCfg?.retention;
      q("ret-count").value = policy?.count ?? "";
      q("ret-unit").value = policy?.unit || "months";
    },
    compress: (v, mine) => {
      q("compress").checked = !!v.compress;
      q("clevel").value = String(v.compress_level || 1);
      const size = v.compress_chunk_size ?? null;
      const unit = size && size % CHUNK.MiB ? "KiB" : "MiB";
      q("chunk-unit").value = unit;
      q("chunk").value = size ? size / CHUNK[unit] : "";
      // A size this level does not set stays inherited until it is changed.
      if ("compress_chunk_size" in mine) delete q("chunk").dataset.inherited;
      else q("chunk").dataset.inherited = String(size);
      fire(q("chunk-unit"), "change");
      fire(q("compress"), "change");
    },
    raw: (v) => { q("raw").checked = !!v.raw; },
    verify: (v) => { q("verify").checked = v.verify !== false; },
  };

  wireCronField(root, `${p}-schedule`, "schedule");
  wireCronField(root, `${p}-rotation`, "rotation");
  // A copy VM is a standalone full (its own folder per backup): no rotation.
  q("type").addEventListener("change", () => { q("rotation-row").hidden = q("type").value === "copy"; });
  q("compress").addEventListener("change", () => {
    q("clevel-row").style.display = q("compress").checked ? "" : "none";  // label.field's display beats [hidden]
    q("chunk-row").style.display = q("compress").checked ? "" : "none";
  });
  // The number's bounds follow its unit.
  q("chunk-unit").addEventListener("change", () => {
    const unit = CHUNK[q("chunk-unit").value];
    const [step, max] = [CHUNK.step / unit, CHUNK.max / unit];
    Object.assign(q("chunk"), { min: step, step, max, placeholder: `${max} (default)` });
  });
  /* A Ceph RBD VM is compressed with zstd: the chunk size is not its to set. */
  const noChunk = (off) => {
    q("chunk").disabled = off;
    q("chunk-unit").disabled = off;
    q("chunk-note").textContent = off ? "Does not apply to Ceph RBD disks."
      : "A multiple of 64 KiB, from 64 KiB to 32 MiB. Empty: 32 MiB.";
  };

  const show = (el) => {
    const field = el.dataset.inh;
    const mine = el.dataset.own === "1";
    $("fieldset", el).disabled = !mine;
    $(".inh-src", el).textContent = mine ? `set on ${level}` : `from ${from[field]}`;
    $("[data-inh-toggle]", el).textContent = mine ? "Revert" : "Override";
    if (!mine) fill[field](inherited, {});
    if (field === "retention") {
      q("ret-note").textContent = mine || inherited.retention ? ""
        : `Not set: the server default applies (${fmtRetention(ctx.backupCfg?.retention)}).`;
    }
  };
  const boxes = [...root.querySelectorAll(`#${p}-settings .inh`)];
  for (const el of boxes) {
    const field = el.dataset.inh;
    fill[field]({ ...inherited, ...own }, own);
    show(el);
    $("[data-inh-toggle]", el).addEventListener("click", () => {
      el.dataset.own = el.dataset.own === "1" ? "0" : "1";
      show(el);
    });
  }
  return {
    /* Back to inheriting everything. */
    revertAll() { for (const el of boxes) { el.dataset.own = "0"; show(el); } },
    hide(field, hidden) { $(`#${p}-settings [data-inh="${field}"]`, root).hidden = hidden; },
    noChunk,
  };
}

/* The settings set at this level, as the API takes them; throws on junk. */
export function collectSettings(root, p) {
  const q = (id) => $(`#${p}-${id}`, root);
  const mine = (field) => {
    const el = $(`#${p}-settings [data-inh="${field}"]`, root);
    return el.dataset.own === "1" && !el.hidden;
  };
  const out = {};
  if (mine("type")) out.type = q("type").value;
  if (mine("repository")) out.repository = q("repository").value || null;
  if (mine("schedule")) out.schedule = q("schedule").value.trim() || null;
  // A copy has no rotation, whichever level made it one.
  if (mine("rotation") && q("type").value !== "copy") out.rotation = q("rotation").value.trim() || null;
  if (mine("threshold")) {
    out.threshold = parseSize(q("threshold").value);
    if (Number.isNaN(out.threshold)) throw new Error("invalid incremental threshold (try e.g. 1MB, 2.3GB)");
  }
  if (mine("retention")) {
    const count = q("ret-count").value;
    if (count === "") throw new Error("retention: a keep count is required");
    out.retention = { count: Number(count), unit: q("ret-unit").value };
  }
  if (mine("compress")) {
    out.compress = q("compress").checked;
    if (out.compress) out.compress_level = Number(q("clevel").value);
    if (out.compress && !q("chunk").disabled) {
      const chunk = q("chunk");
      // Empty is the default; a number the browser could not read is empty too.
      const size = chunk.value === "" ? null : Number(chunk.value) * CHUNK[q("chunk-unit").value];
      if (chunk.validity.badInput
        || (size !== null && !(size >= CHUNK.step && size <= CHUNK.max && size % CHUNK.step === 0))) {
        throw new Error("compression chunk size: a multiple of 64 KiB, from 64 KiB to 32 MiB");
      }
      if (chunk.dataset.inherited !== String(size)) out.compress_chunk_size = size;
    }
  }
  if (mine("raw")) out.raw = q("raw").checked;
  if (mine("verify")) out.verify = q("verify").checked;
  return out;
}

/* The settings a stored level sets: its keys that are settings. */
export function ownSettings(obj) {
  return Object.fromEntries(Object.entries(obj || {}).filter(([k]) => k in BUILTIN));
}
