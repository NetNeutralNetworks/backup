/* ---------------- a cluster's protection: its default and its rules ---------------- */

import { $, api, esc, toast } from "./core.js";
import { openModal, wireForm } from "./components.js";
import { collectSettings, inheritFrom, ownSettings, settingsContext, settingsFormHtml, settingsSummary, wireSettingsForm } from "./settings-form.js";
import { route } from "./main.js";

/* What a rule can apply to, most specific first (config.RuleMatch). */
const KINDS = {
  vms: "VMs picked by hand",
  project: "a CloudStack project",
  account: "a CloudStack account",
  name: "VMs whose name matches a pattern",
};

const matchKind = (match) => Object.keys(KINDS).find((k) => match[k] != null);
const plural = (n, word = "VM") => `${n} ${word}${n === 1 ? "" : "s"}`;

/* Change the stored rules. Read first: the page's copy may be stale. */
export async function editProtection(base, change) {
  const protection = await api(`${base}/protection`);
  change(protection);
  await api(`${base}/protection`, { method: "PUT", body: protection });
}

function matchText(match) {
  const kind = matchKind(match);
  if (kind === "vms") return `${plural(match.vms.length)} picked by hand`;
  if (kind === "name") return `name matches <span class="mono">${esc(match.name)}</span>`;
  return `${kind} <b>${esc(match[kind])}</b>`;
}

/* Python's fnmatch as a RegExp: * ? [seq] [!seq]. */
function globRegex(glob) {
  const re = glob.replace(/[.+^${}()|\\]/g, "\\$&")
    .replace(/\*/g, ".*").replace(/\?/g, ".").replace(/\[!/g, "[^");
  try { return new RegExp(`^${re}$`, "s"); } catch { return /$^/; }
}

/* `page`: {body, base, cluster, view, zone} (see cluster-view.js). */
export function protectionTab(page) {
  const { body, base, cluster, view, zone } = page;
  const p = cluster.protection;
  const count = (pred) => view.vms.filter(pred).length;
  const yes = `<span class="pill pill-succeeded">yes</span>`;
  const no = `<span class="pill pill-neutral">no</span>`;
  const edit = (attr) => `<button class="slim" data-perm="inventory.write" ${attr}>Edit</button>`;
  body.innerHTML = `
    <div class="toolbar"><span class="spacer"></span>
      <button class="slim primary" data-perm="inventory.write" id="rule-add">Add rule…</button></div>
    <div class="panel table-wrap"><table>
      <thead><tr><th>Rule</th><th>Applies to</th><th>VMs</th><th>Backs up</th><th>Settings</th><th></th></tr></thead>
      <tbody>
        <tr>
          <td><b>Default</b></td>
          <td>${p.mode === "all" ? `every VM in the ${zone ? "zone" : "cluster"}` : "VMs picked by hand"}${
            p.exclude.length ? ` · ${p.exclude.length} excluded` : ""}${p.skip_stopped ? " · stopped VMs skipped" : ""}</td>
          <td>${count((v) => v.status === "protected" && !v.rule)}</td>
          <td>${yes}</td>
          <td class="small">${esc(settingsSummary(p.settings)) || `<span class="muted">built-in defaults</span>`}</td>
          <td class="row-actions"><div class="actions">${edit(`id="default-edit"`)}</div></td>
        </tr>
        ${p.rules.map((r) => `<tr>
          <td><b>${esc(r.name)}</b></td>
          <td>${matchText(r.match)}</td>
          <td>${count((v) => v.rule === r.name)}</td>
          <td>${r.exclude ? no : yes}</td>
          <td class="small">${r.exclude ? "—" : esc(settingsSummary(r.settings)) || `<span class="muted">inherits the default</span>`}</td>
          <td class="row-actions"><div class="actions">${edit(`data-rule-edit="${esc(r.name)}"`)}
            <button class="slim danger" data-perm="inventory.write" data-rule-rm="${esc(r.name)}">Remove</button></div></td>
        </tr>`).join("")}
      </tbody></table></div>
    <div class="note-line">The most specific statement about a VM wins: an exclusion, the VM's own entry,
      a rule (picked VMs, then project, account, name pattern), then the default. A setting that a rule
      or a VM does not set is inherited.</div>`;
  const rule = (name) => p.rules.find((r) => r.name === name);
  $("#rule-add", body)?.addEventListener("click", () => ruleEditor(page));
  $("#default-edit", body)?.addEventListener("click", () => defaultEditor(page));
  body.querySelectorAll("[data-rule-edit]").forEach((btn) =>
    btn.addEventListener("click", () => ruleEditor(page, rule(btn.dataset.ruleEdit))));
  body.querySelectorAll("[data-rule-rm]").forEach((btn) =>
    btn.addEventListener("click", () => ruleRemoveDialog(base, btn.dataset.ruleRm)));
}

function ruleRemoveDialog(base, name) {
  const backdrop = openModal(`Remove rule ${name}`, `
    <p>Remove rule <b>${esc(name)}</b>?</p>
    <p class="muted small">A VM that only this rule backs up stops being backed up. Its backups stay
    on disk and are listed as orphaned backups.</p>
    <div class="form-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go>Remove rule</button>
    </div>`);
  wireForm(backdrop, async () => {
    await editProtection(base, (p) => { p.rules = p.rules.filter((r) => r.name !== name); });
    backdrop.remove();
    toast(`rule ${name} removed`, "success");
    route();
  });
}

/* A filterable checklist of the cluster's VMs; `note(vm)` adds a remark. */
function vmChecklistHtml(id, vms, checked, note = () => "") {
  return `<input type="text" id="${id}-q" placeholder="Filter by name or UUID" autocomplete="off" style="width:100%; margin-bottom:6px">
    <div class="domain-list" id="${id}">
      ${vms.map((v) => `<label class="check" data-text="${esc(`${v.name || ""} ${v.uuid}`.toLowerCase())}">
        <input type="checkbox" value="${esc(v.uuid)}"${checked.has(v.uuid) ? " checked" : ""}>
        <b>${esc(v.name || v.uuid)}</b>
        ${v.state ? `<span class="pill ${/^running$/i.test(v.state) ? "pill-running" : "pill-neutral"}">${esc(v.state)}</span>` : ""}
        <span class="muted small">${esc(note(v))}</span>
      </label>`).join("") || `<span class="muted small">no VMs seen on this cluster yet</span>`}
    </div>`;
}

/* Returns a function giving the checked uuids. */
function wireVmChecklist(root, id, onChange = () => {}) {
  const list = $(`#${id}`, root);
  $(`#${id}-q`, root).addEventListener("input", (e) => {
    const q = e.target.value.trim().toLowerCase();
    list.querySelectorAll("label").forEach((l) => { l.style.display = l.dataset.text.includes(q) ? "" : "none"; });
  });
  list.addEventListener("change", onChange);
  return () => [...list.querySelectorAll("input:checked")].map((i) => i.value);
}

/* The edit step: which VMs on the left, their backup settings on the right.
 * `levels`: what the settings inherit from (settings-form inheritFrom).
 * `save(settings)`: `settings()` collects the form, throwing on junk. */
async function editStep(page, title, whichHtml, { own, levels, level, save }) {
  const { body } = page;
  const ctx = await settingsContext();
  const { values: inherited, from } = inheritFrom(levels);
  body.innerHTML = `
    <div class="section-head"><span class="sh-title">${esc(title)}</span></div>
    <div class="step-grid">
      <div class="panel"><h3>Which VMs</h3>${whichHtml}</div>
      <div class="panel"><h3>Backup settings</h3>
        <p class="muted small" id="st-none" hidden>VMs that are not backed up have no backup settings.</p>
        ${settingsFormHtml("st", ctx, { own })}</div>
    </div>
    <div class="form-error"></div>
    <div class="step-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Save</button>
    </div>`;
  wireSettingsForm(body, "st", ctx, { own, inherited, from, level });
  wireForm(body, async () => {
    await save(() => collectSettings(body, "st"));
    route();
  });
  $("[data-cancel]", body).onclick = () => protectionTab(page);  // back, not close
}

/* <option>s for `protection.mode`; `where`: "zone" or "cluster". */
export function modeOptionsHtml(where) {
  return `<option value="selected">only VMs picked by hand or by a rule</option>
    <option value="all">every VM in this ${where}, new ones included</option>`;
}

async function defaultEditor(page) {
  const { body, base, cluster, view, zone } = page;
  const p = cluster.protection;
  let excluded = () => p.exclude;
  await editStep(page, `Default for ${cluster.name}`, `
    <label class="field"><span>Back up</span>
      <select id="p-mode">${modeOptionsHtml(zone ? "zone" : "cluster")}</select></label>
    ${zone ? `<label class="check"><input type="checkbox" class="toggle" id="p-skip"${p.skip_stopped ? " checked" : ""}>
      skip a scheduled backup while CloudStack reports the VM stopped</label>` : ""}
    <div class="field"><span class="field-label">Never back up</span>
      ${vmChecklistHtml("p-exclude", view.vms, new Set(p.exclude))}</div>`, {
    own: ownSettings(p.settings),
    levels: [],
    level: "the default",
    save: async (settings) => {
      const next = settings();
      await editProtection(base, (cur) => {
        cur.mode = $("#p-mode", body).value;
        if (zone) cur.skip_stopped = $("#p-skip", body).checked;
        cur.exclude = excluded();
        cur.settings = next;
      });
      toast(`default for ${cluster.name} saved`, "success");
    },
  });
  $("#p-mode", body).value = p.mode;
  excluded = wireVmChecklist(body, "p-exclude");
}

/* Add a rule (`rule` null, optionally with `picked` uuids) or edit one. */
export async function ruleEditor(page, rule = null, picked = []) {
  const { body, base, cluster, view, zone } = page;
  const p = cluster.protection;
  const kind0 = rule ? matchKind(rule.match) : "vms";
  const kinds = Object.keys(KINDS).filter((k) => zone || k === "vms" || k === "name" || k === kind0);
  const other = {};  // uuid -> the other rule that picks it by hand
  for (const r of p.rules) {
    if (r.name !== rule?.name) for (const u of r.match.vms || []) other[u] = r.name;
  }
  const seen = (key) => [...new Set(view.vms.map((v) => v[key]).filter(Boolean))].sort();
  const textKind = (k, label, id) => `<div data-kind="${k}">
    <label class="field"><span>${label}</span>
      <input type="text" id="${id}" class="mono" list="${id}-list" value="${esc(rule?.match[k] || "")}" autocomplete="off"></label>
    <datalist id="${id}-list">${k === "name" ? "" : seen(k).map((x) => `<option value="${esc(x)}">`).join("")}</datalist></div>`;
  let checked = () => [];

  await editStep(page, rule ? `Rule ${rule.name}` : "New rule", `
    <label class="field"><span>Rule name</span>
      <input type="text" id="r-name" value="${esc(rule?.name || "")}" placeholder="gold" autocomplete="off"></label>
    <label class="field"><span>Applies to</span>
      <select id="r-kind">${kinds.map((k) =>
        `<option value="${k}"${k === kind0 ? " selected" : ""}>${KINDS[k]}</option>`).join("")}</select></label>
    <div data-kind="vms">${vmChecklistHtml("r-vms", view.vms, new Set(rule?.match.vms || picked),
      (v) => (other[v.uuid] ? `in rule ${other[v.uuid]}: moves here` : ""))}</div>
    ${textKind("project", "Project", "r-project")}
    ${textKind("account", "Account (a project's VMs belong to the project, not to an account)", "r-account")}
    ${textKind("name", "Name pattern (* any text, ? one character)", "r-pattern")}
    <p class="muted small" id="r-count"></p>
    <label class="check"><input type="checkbox" class="toggle" id="r-exclude"${rule?.exclude ? " checked" : ""}>
      don't back these VMs up</label>`, {
    own: ownSettings(rule?.settings),
    levels: [["the default", p.settings]],
    level: "this rule",
    save: async (settings) => {
      const name = $("#r-name", body).value.trim();
      if (!name) throw new Error("a rule name is required");
      const { kind, value } = match();
      if (kind !== "vms" && !value) throw new Error(`enter the ${kind === "name" ? "name pattern" : kind}`);
      const exclude = $("#r-exclude", body).checked;
      const next = { name, match: { [kind]: value }, exclude, settings: exclude ? {} : settings() };
      await editProtection(base, (cur) => {
        if (name !== rule?.name && cur.rules.some((r) => r.name === name)) {
          throw new Error(`a rule named '${name}' already exists`);
        }
        // A VM is picked by hand in one rule at a time.
        if (kind === "vms") {
          for (const r of cur.rules) {
            if (r.match.vms && r.name !== rule?.name) r.match.vms = r.match.vms.filter((u) => !value.includes(u));
          }
        }
        const i = cur.rules.findIndex((r) => r.name === rule?.name);
        if (i >= 0) cur.rules[i] = next; else cur.rules.push(next);
      });
      toast(`rule ${name} saved`, "success");
    },
  });

  const match = () => {
    const kind = $("#r-kind", body).value;
    const input = { project: "#r-project", account: "#r-account", name: "#r-pattern" }[kind];
    return { kind, value: kind === "vms" ? checked() : $(input, body).value.trim() };
  };
  /* What the rule matches among the VMs seen now, as the server will. */
  const matches = ({ kind, value }) => {
    if (kind === "vms") return (v) => value.includes(v.uuid);
    if (kind === "project") return (v) => v.project === value;
    if (kind === "account") return (v) => !v.project && v.account === value;
    const re = globRegex(value);
    return (v) => v.name != null && re.test(v.name);
  };
  const refresh = () => {
    const m = match();
    body.querySelectorAll("[data-kind]").forEach((el) => { el.hidden = el.dataset.kind !== m.kind; });
    const n = m.value.length ? view.vms.filter(matches(m)).length : 0;
    $("#r-count", body).textContent = `Applies to ${n} of the ${plural(view.vms.length)} seen now${
      m.kind === "vms" ? "." : ", and to any that match later."}`;
    const exclude = $("#r-exclude", body).checked;
    $("#st-settings", body).hidden = exclude;
    $("#st-none", body).hidden = !exclude;
  };
  checked = wireVmChecklist(body, "r-vms", refresh);
  for (const id of ["r-kind", "r-project", "r-account", "r-pattern", "r-exclude"]) {
    $(`#${id}`, body).addEventListener("input", refresh);
  }
  refresh();
}

/* Move picked VMs into a rule of VMs picked by hand; with none, make one. */
export function addToRuleDialog(page, uuids) {
  const rules = page.cluster.protection.rules.filter((r) => r.match.vms != null);
  if (!rules.length) return ruleEditor(page, null, uuids);
  const backdrop = openModal(`Add ${plural(uuids.length)} to a rule`, `
    <label class="field"><span>Rule</span>
      <select id="ar-rule">${rules.map((r) => `<option>${esc(r.name)}</option>`).join("")}</select></label>
    <p class="muted small">A VM is picked by hand in one rule at a time: it moves out of any other.</p>
    <div class="form-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="primary" data-go>Add to rule</button>
    </div>`);
  wireForm(backdrop, async () => {
    const name = $("#ar-rule", backdrop).value;
    await editProtection(page.base, (cur) => {
      for (const r of cur.rules) {
        if (r.match.vms) r.match.vms = r.match.vms.filter((u) => !uuids.includes(u));
      }
      const rule = cur.rules.find((r) => r.name === name);
      if (!rule?.match.vms) throw new Error(`rule '${name}' no longer picks VMs by hand`);
      rule.match.vms.push(...uuids);
    });
    backdrop.remove();
    toast(`${plural(uuids.length)} added to rule ${name}`, "success");
    route();
  });
  return backdrop;
}

/* Stop backing VMs up, whatever rule or default covers them. `vms`: [{uuid, name}]. */
export function excludeDialog(base, vms) {
  const backdrop = openModal(`Exclude ${vms.length === 1 ? vms[0].name || vms[0].uuid.slice(0, 8) : plural(vms.length)}`, `
    <p>Stop backing up ${vms.length === 1
      ? `<b>${esc(vms[0].name || vms[0].uuid)}</b>` : `these <b>${vms.length}</b> VMs`}?</p>
    <p class="muted small">No rule and no default backs up an excluded VM. Its backups stay on disk
    and are listed as orphaned backups. Include the VM to back it up again.</p>
    <div class="form-error"></div>
    <div class="modal-actions">
      <button data-cancel>Cancel</button>
      <button class="danger" data-go>Exclude</button>
    </div>`);
  wireForm(backdrop, async () => {
    await editProtection(base, (p) => { p.exclude = [...new Set([...p.exclude, ...vms.map((v) => v.uuid)])]; });
    backdrop.remove();
    toast(`${plural(vms.length)} excluded`, "success");
    route();
  });
}
