/* ---------------- fleet config (settings across all servers) ----------------
 * The per-server Config form's layout — the same section tabs and the same
 * schema-generated fields — with a "set on all" toggle beside every field.
 * Only the gateway's fleet-settable paths appear; they come from `paths` in
 * GET /fleet/config, so the allowlist has one definition (the gateway's model)
 * and none here. Each field carries its current value across the fleet.
 *
 * Targets are chosen in a filterable picker that starts empty — the API
 * refuses an implicit "all", and on a large fleet an accidental fleet-wide
 * write is the expensive mistake. The selection lives in JS (server ids, not
 * field values) so filtering and tab switches can't silently change it.
 *
 * Admin-only (the gateway enforces regardless). A secret shows as a password
 * input with no reveal: there is no single server to reveal from, and no
 * fleet-wide reveal exists by design. Applying writes the active section as
 * one merge patch per server, so nothing typed survives a tab switch or a
 * write — no credential is ever held in module state. */

import { availableServers } from "./state.js";
import { $, callerPerms, esc, fleet, fmtSize, main } from "./core.js";
import {
  collectSchemaField,
  configSchema,
  resolveRef,
  schemaFieldHtml,
  schemaNodeAt,
  stripOmitted,
  wireSchemaForm,
  wireSecretFields,
} from "./config.js";
import { openModal, wireForm } from "./components.js";

const ID_CAP = 4;  // ids listed before collapsing to "+N"

/* The served allowlist as {section: [dotted path, ...]}, both sections and
 * fields in *config schema* order — the order the per-server Config form
 * renders them — rather than the order the gateway's patch model happens to
 * declare. Anything the schema doesn't name keeps its served order. */
function orderedSections(paths, schema) {
  const grouped = {};
  for (const path of paths) (grouped[path.split(".")[0]] ??= []).push(path);
  const indexOf = (list, key) => {
    const i = list.indexOf(key);
    return i < 0 ? list.length : i;
  };
  const sectionOrder = Object.keys(schema.properties || {});
  const out = {};
  for (const section of Object.keys(grouped).sort(
    (a, b) => indexOf(sectionOrder, a) - indexOf(sectionOrder, b))) {
    const leaves = Object.keys(resolveRef(schema.properties?.[section])?.properties || {});
    out[section] = grouped[section].slice().sort(
      (a, b) => indexOf(leaves, a.split(".").pop()) - indexOf(leaves, b.split(".").pop()));
  }
  return out;
}

const idList = (ids) => ids.length <= ID_CAP
  ? ids.join(", ")
  : `${ids.slice(0, ID_CAP).join(", ")}, +${ids.length - ID_CAP}`;

/* Servers grouped by the value they hold, largest group first — on a big fleet
 * "1095 on 18 · 365 on 2 (c, q)" is readable where a per-server list is not,
 * and it puts the outliers in front of you. */
function valueGroups(values) {
  const groups = new Map();
  for (const [sid, v] of Object.entries(values)) {
    const key = JSON.stringify(v);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(sid);
  }
  return [...groups.entries()].sort((a, b) => b[1].length - a[1].length);
}

/* What the fleet currently holds for one path, as one line under its input.
 * Counts are always spelled out ("all 4 servers", "on 2") rather than "all
 * servers", because a server whose read failed is in no row's values — the
 * page-level warning names those. */
/* `fmt` renders one server's value; byte fields pass fmtSize so the line reads
 * "2GiB" rather than a ten-digit integer. Values arrive JSON-encoded (that is
 * the grouping key), so unwrap before formatting and fall back on anything that
 * isn't a plain number. */
function driftValue(json, fmt) {
  if (!fmt) return json ?? "";
  try {
    const v = JSON.parse(json);
    return typeof v === "number" ? fmt(v) : json;
  } catch {
    return json ?? "";
  }
}

function driftNote(row, ordered, fmt) {
  if (!row) return "";
  const parts = [];
  const groups = valueGroups(row.values);
  if (row.agree) {
    const n = groups[0]?.[1].length ?? 0;
    parts.push(`<span class="pill pill-succeeded">agree</span> all ${n} server${
      n === 1 ? "" : "s"}: <span class="mono">${esc(driftValue(groups[0]?.[0], fmt))}</span>`);
  } else if (groups.length) {
    parts.push(`<span class="pill pill-pending">drift</span> ` + groups.map(
      ([value, ids]) => `<span class="mono">${esc(driftValue(value, fmt))}</span> on ${ids.length} (${
        esc(idList(ordered(ids)))})`).join(" · "));
  }
  if (row.missing.length) parts.push(`missing on: ${esc(idList(ordered(row.missing)))}`);
  for (const s of row.secret_fields) {
    const set = Object.entries(s.set).filter(([, v]) => v).map(([sid]) => sid);
    const unset = Object.entries(s.set).filter(([, v]) => !v).map(([sid]) => sid);
    const bits = [];
    if (set.length) bits.push(`set on ${set.length} (${esc(idList(ordered(set)))})`);
    if (unset.length) bits.push(`not set on ${unset.length} (${esc(idList(ordered(unset)))})`);
    parts.push(`${esc(s.path.split(".").pop())} — ${bits.join(" · ")} (never compared)`);
  }
  return `<div class="fleet-drift">${parts.join("<br>")}</div>`;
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
  const entries = Object.entries(result.servers);
  const tally = {};
  for (const [, s] of entries) tally[s.outcome] = (tally[s.outcome] || 0) + 1;
  const summary = Object.entries(tally).map(([o, n]) => `${n} ${esc(o)}`).join(" · ");
  const rows = entries.map(([sid, s]) => `<tr>
      <td class="mono">${esc(sid)}</td>
      <td><span class="pill ${pill[s.outcome] || "pill-neutral"}">${esc(s.outcome)}</span></td>
      <td>${s.verified === undefined ? "—" : s.verified ? "yes" : "no"}</td>
      <td class="small">${esc(s.error || "")}</td>
    </tr>`).join("");
  return `<p>Outcome: <b>${esc(result.outcome)}</b> — ${summary}${
    result.outcome === "aborted" ? "; nothing was written on any server" : ""}</p>
    <div class="scroll-box"><table>
      <thead><tr><th>Server</th><th>Outcome</th><th>Verified</th><th>Detail</th></tr></thead>
      <tbody>${rows}</tbody></table></div>`;
}

export async function renderFleetConfig() {
  const [data, schema, perms] = await Promise.all([
    fleet("/config"), configSchema(), callerPerms(),
  ]);
  if (!perms.admin) {
    main.innerHTML = `<h1>Fleet settings</h1>
      <div class="panel muted">Requires the <span class="mono">config.admin</span> permission.</div>`;
    return;
  }

  let sections = orderedSections(data.paths, schema);
  let active = Object.keys(sections)[0];
  let rowByPath = new Map(data.rows.map((r) => [r.path, r]));
  // Target selection: empty until chosen, and kept here rather than read back
  // from the checkboxes — the list is filterable, so the DOM shows a subset.
  const selected = new Set();
  let filter = "";

  const servers = () => availableServers;
  // Always display ids in configured order, whatever order a Set or a fan-out
  // response happened to produce.
  const ordered = (ids) => {
    const want = new Set(ids);
    return servers().map((s) => s.id).filter((id) => want.has(id));
  };
  const silent = () => ordered(Object.keys(data.errors || {}));
  const matching = () => {
    const q = filter.trim().toLowerCase();
    return servers().filter((s) =>
      !q || s.id.toLowerCase().includes(q) || (s.label || "").toLowerCase().includes(q));
  };

  /* Servers whose stored value differs from what the form now holds, over the
   * toggled fields — the usual intent on a big fleet ("fix the outliers").
   * Secret-bearing paths are skipped: their fleet values are redacted, so
   * "differs" is unknowable and would select everything. */
  function differing(panel) {
    const out = new Set();
    for (const box of panel.querySelectorAll("[data-set-path]:checked")) {
      const path = box.dataset.setPath;
      const row = rowByPath.get(path);
      if (!row || row.secret_fields.length) continue;
      let want;
      try { want = collectSchemaField(schemaNodeAt(path), panel, path); }
      catch { continue; }
      const wanted = JSON.stringify(want);
      for (const [sid, v] of Object.entries(row.values)) {
        if (JSON.stringify(v) !== wanted) out.add(sid);
      }
      row.missing.forEach((sid) => out.add(sid));
    }
    return out;
  }

  // ---- server picker (chrome; survives tab switches and body re-renders) ----

  function pickerSummary() {
    const total = servers().length;
    if (!selected.size) return `<b>no servers selected</b> — pick targets (${total} configured)`;
    return `<b>${selected.size} of ${total} selected</b>
      <span class="muted small">${esc(idList(ordered([...selected])))}</span>`;
  }

  function renderList() {
    const errs = data.errors || {};
    $("#fc-list").innerHTML = matching().map((s) => `<label class="picker-row">
        <input type="checkbox" data-server="${esc(s.id)}" ${selected.has(s.id) ? "checked" : ""}>
        <span class="pk-label" title="${esc(s.label || s.id)}">${esc(s.label || s.id)}</span>
        <span class="mono small muted">${esc(s.id)}</span>
        ${errs[s.id] ? `<span class="pill pill-failed" title="${esc(errs[s.id])}">no answer</span>` : ""}
      </label>`).join("")
      || `<div class="muted small picker-empty">no server matches “${esc(filter)}”</div>`;
    $("#fc-pick-matching").textContent = `matching (${matching().length})`;
  }

  function refreshPicker() {
    $("#fc-summary").innerHTML = pickerSummary();
    [...$("#fc-list").querySelectorAll("[data-server]")].forEach((box) => {
      box.checked = selected.has(box.dataset.server);
    });
  }

  function replaceSelection(ids) {
    selected.clear();
    ids.forEach((id) => selected.add(id));
    refreshPicker();
    $("#fc-error").textContent = "";
  }

  function renderChrome() {
    // One line, not one per server: on a large fleet a per-server list is a
    // wall. Each row's reason stays available in the picker (row tooltip).
    const down = silent();
    // Single line: .form-warning is pre-wrap, so no newlines in the string.
    const warnings = down.length
      ? `<div class="form-warning">${`no answer from ${down.length} of ${servers().length}` +
          ` servers: ${esc(idList(down))} — excluded from the comparison below;` +
          ` open the target picker for the reason per server.`}</div>`
      : "";
    main.innerHTML = `<div class="pagehead"><h1>Fleet settings</h1>
      <div class="sub">The same settings form, applied across servers: toggle a field to set it
      on the servers you select. Each write is validated on all of them first — any failure
      aborts it and nothing is written anywhere.</div></div>
      ${warnings}
      <details class="picker" id="fc-picker">
        <summary><span id="fc-summary">${pickerSummary()}</span></summary>
        <div class="picker-body">
          <input type="text" id="fc-filter" class="mono" placeholder="filter by id or label"
            autocomplete="off" value="${esc(filter)}">
          <div class="picker-actions">
            <button class="slim" data-pick="all">all (${servers().length})</button>
            <button class="slim" data-pick="none">none</button>
            <button class="slim" data-pick="matching" id="fc-pick-matching">matching</button>
            <button class="slim" data-pick="differing"
              title="the servers whose value differs from the toggled fields">differing</button>
          </div>
          <div class="picker-list" id="fc-list"></div>
        </div>
      </details>
      <div class="tabs" id="fc-tabs">${Object.keys(sections).map((s) =>
      `<button class="tab ${s === active ? "active" : ""}" data-tab="${esc(s)}">${esc(s)}</button>`).join("")}</div>
      <div class="panel" id="fc-body"></div>`;
    renderList();

    $("#fc-filter").addEventListener("input", (ev) => {
      filter = ev.target.value;
      renderList();
    });
    $("#fc-list").addEventListener("change", (ev) => {
      const box = ev.target.closest("[data-server]");
      if (!box) return;
      if (box.checked) selected.add(box.dataset.server);
      else selected.delete(box.dataset.server);
      $("#fc-summary").innerHTML = pickerSummary();
      $("#fc-error").textContent = "";
    });
    $(".picker-actions", main).addEventListener("click", (ev) => {
      const action = ev.target.closest("[data-pick]")?.dataset.pick;
      if (!action) return;
      if (action === "all") replaceSelection(servers().map((s) => s.id));
      else if (action === "none") replaceSelection([]);
      else if (action === "matching") replaceSelection(matching().map((s) => s.id));
      else if (action === "differing") {
        const ids = [...differing($("#fc-body"))];
        replaceSelection(ids);
        if (!ids.length) {
          $("#fc-error").textContent =
            "no server differs on the toggled fields (or none are toggled yet)";
        }
      }
    });
    main.querySelectorAll("[data-tab]").forEach((tab) => {
      // Switching sections drops untoggled edits, as the per-server form does;
      // the server selection is page-level and survives.
      tab.onclick = () => {
        active = tab.dataset.tab;
        main.querySelectorAll("[data-tab]").forEach((t) =>
          t.classList.toggle("active", t === tab));
        renderBody();
      };
    });
  }

  // ---- the section form ----

  function fieldHtml(path) {
    const node = schemaNodeAt(path);
    if (!node) return "";  // a path this gateway's schema doesn't know
    const row = rowByPath.get(path);
    // Prefill only when the fleet agrees: a drifting field starts at its
    // schema default rather than silently favouring one server's value.
    const value = row?.agree ? row.common : undefined;
    return `<div class="fleet-field off" data-field="${esc(path)}">
      <div><input type="checkbox" class="toggle" data-set-path="${esc(path)}"
        aria-label="set ${esc(path)} on the selected servers"></div>
      <div class="fleet-body">
        ${schemaFieldHtml(path.split(".").pop(), node, value, path)}
        ${driftNote(row, ordered, node.unit === "bytes" ? fmtSize : null)}
      </div>
    </div>`;
  }

  /* Inputs are live only while their row is toggled on — including nested ones
   * a union/null toggle just rendered, hence the re-sync on every change. The
   * section's select-all reflects its rows: on, off, or part-way. */
  function syncEnabled(panel) {
    panel.querySelectorAll("[data-field]").forEach((field) => {
      const on = $(`[data-set-path]`, field).checked;
      field.classList.toggle("off", !on);
      field.querySelectorAll(".fleet-body input, .fleet-body select, .fleet-body textarea, .fleet-body button")
        .forEach((el) => { el.disabled = !on; });
    });
    const boxes = [...panel.querySelectorAll("[data-set-path]")];
    const on = boxes.filter((b) => b.checked).length;
    const all = $("[data-set-all]", panel);
    all.checked = on > 0 && on === boxes.length;
    all.indeterminate = on > 0 && on < boxes.length;
  }

  function renderBody() {
    const panel = $("#fc-body");
    panel.innerHTML = `
      <div class="fleet-head">
        <div><input type="checkbox" class="toggle" data-set-all
          aria-label="select every ${esc(active)} setting"></div>
        <span>Set on all <span class="muted">— this toggle selects every
          ${esc(active)} setting below</span></span>
      </div>
      ${sections[active].map(fieldHtml).join("")}
      <div class="form-error" id="fc-error"></div>
      <div class="modal-actions" style="justify-content:flex-start">
        <button class="primary" id="fc-apply">Apply ${esc(active)} to selected servers…</button>
      </div>`;
    wireSchemaForm(panel);
    wireSecretFields(panel, null);  // no reveal in fleet scope, by design
    // Select-all applies to this tab only — apply writes one section at a time.
    $("[data-set-all]", panel).addEventListener("change", (ev) => {
      panel.querySelectorAll("[data-set-path]")
        .forEach((b) => { b.checked = ev.target.checked; });
    });
    panel.addEventListener("change", () => {
      $("#fc-error").textContent = "";  // stale complaint, the form just changed
      syncEnabled(panel);
    });
    syncEnabled(panel);
    $("#fc-apply").onclick = () => confirmAndApply(panel);
  }

  function collect(panel) {
    const body = {};
    const paths = [];
    for (const box of panel.querySelectorAll("[data-set-path]:checked")) {
      const path = box.dataset.setPath;
      const value = collectSchemaField(schemaNodeAt(path), panel, path);
      if (value === null) {
        throw new Error(
          `${path}: empty/none cannot be set fleet-wide — it would reinstall each server's default`);
      }
      assign(body, path, value);
      paths.push(path);
    }
    const { body: cleaned, dropped } = stripOmitted(body);
    if (dropped) {
      // Omitting a secret means "keep what each server has", which cannot
      // express a fleet-wide value — so it must be typed in full here.
      throw new Error("enter the secret in full: there is no stored value to carry across servers");
    }
    return { body: cleaned, paths };
  }

  function confirmAndApply(panel) {
    const err = $("#fc-error");
    err.textContent = "";
    let collected;
    try { collected = collect(panel); }
    catch (e) { err.textContent = e.message; return; }
    if (!collected.paths.length) { err.textContent = "toggle at least one setting"; return; }
    if (!selected.size) {
      err.textContent = "select at least one server (open the picker above)";
      $("#fc-picker").open = true;
      return;
    }
    const targets = servers().map((s) => s.id).filter((id) => selected.has(id));
    const unanswered = targets.filter((id) => (data.errors || {})[id]);
    // Paths and server ids only — a typed secret never leaves its input.
    const backdrop = openModal("Apply fleet settings", `
      <p>Set <b>${collected.paths.map((p) => esc(p)).join("</b>, <b>")}</b>
      on <b>${targets.length}</b> server${targets.length === 1 ? "" : "s"}:</p>
      <p class="mono small">${esc(targets.join(", "))}</p>
      ${unanswered.length ? `<div class="form-warning">${esc(idList(unanswered))} did not
        answer the last read; the write will abort if still unreachable.</div>` : ""}
      <p class="muted small">Every server validates the change first; any failure aborts the
      whole write.</p>
      <div class="form-error"></div>
      <div class="modal-actions">
        <button data-cancel>Cancel</button>
        <button class="primary" data-go>Apply</button>
      </div>`);
    wireForm(backdrop, async () => {
      // Raw fetch, not fleet(): 207 (partial) and 409 (aborted) carry the same
      // per-server result body 200 does, and must render as a table rather
      // than throw as an error string.
      const resp = await fetch(
        `/fleet/config?servers=${targets.map(encodeURIComponent).join(",")}`,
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
      // An abort wrote nothing, so leave the form as typed — fix the cause and
      // retry. Anything else changed state: re-read and clear the toggles.
      if (payload.outcome === "aborted") return;
      const refreshed = await fleet("/config");
      data.errors = refreshed.errors;
      sections = orderedSections(refreshed.paths, schema);
      rowByPath = new Map(refreshed.rows.map((r) => [r.path, r]));
      renderList();
      $("#fc-summary").innerHTML = pickerSummary();
      renderBody();
    });
  }

  renderChrome();
  renderBody();
}
