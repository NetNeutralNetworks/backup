/* ---------------- cron editor ----------------
 * The cron strings the service uses (schedule = when backups run, rotation =
 * when a new period/chain starts) are read by the gateway, with the code the
 * backup servers schedule with: checks, run times and labels. No parser here. */

import { availableServers, currentServer } from "./state.js";
import { $, esc, gateway, main, toast } from "./core.js";

/* <option> list of the session's servers, the active one preselected. */
export function serverOptionsHtml() {
  return availableServers.map((s) =>
    `<option value="${esc(s.id)}" ${s.id === currentServer ? "selected" : ""}>${esc(s.label)}</option>`).join("");
}

const CRON_DOWS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

/* [{expr, kind?, after?, count?, prev?}] → per item {error} or {short,
 * description, next, prev?, picker}. Uncached: the editor's live preview. */
async function cronAsk(items) {
  const out = [];
  for (let i = 0; i < items.length; i += 500) {
    out.push(...(await gateway("/cron", { method: "POST", body: { items: items.slice(i, i + 500) } })).items);
  }
  return out;
}

/* Labels and missed runs for tables. `primeCron` asks once for what a page is
 * about to show ({expr} for labels, {expr, after} for runs since then); the
 * helpers below read what it got. With no answer a label is the expression
 * itself and the missed runs are unknown. */
const cronSeen = new Map();
const cronKey = (expr, after) => `${after || ""} ${expr}`;
const CRON_MAX = 1024;  // the gateway reads no longer expression
export async function primeCron(items) {
  const todo = new Map();
  for (const it of items) {
    const key = cronKey(it.expr, it.after);
    if (it.expr && it.expr.length <= CRON_MAX && !cronSeen.has(key)) todo.set(key, it);
  }
  if (!todo.size) return;
  try {
    const got = await cronAsk([...todo.values()].map(({ expr, after }) => ({ expr, after })));
    [...todo.keys()].forEach((k, n) => cronSeen.set(k, got[n]));
  } catch { /* the labels fall back to the expression */ }
}

/* "daily", "every Mon, Fri", "every 4th Mon", "monthly (1st)". */
export function cronShort(expr) {
  if (!expr) return "manual";
  return cronSeen.get(cronKey(expr))?.short || expr;
}

export function cronDescribe(expr) {
  return cronSeen.get(cronKey(expr))?.description || expr;
}

/* Runs of `expr` due since `after` and gone by now (up to 3); null: unknown. */
export function cronMissed(expr, after) {
  const next = cronSeen.get(cronKey(expr, after))?.next;
  return next ? next.filter((t) => Date.parse(t) <= Date.now()).length : null;
}

function fmtFire(t) {
  const opts = { weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false };
  const utc = t.toLocaleString(undefined, { ...opts, timeZone: "UTC" });
  const local = t.toLocaleString(undefined, opts);
  return `${utc} UTC (${local} local)`;
}

async function cronPreviewHtml(expr, mode) {
  if (!expr) {
    const html = mode === "rotation"
      ? `<span class="cp-err">rotation is required</span>`
      : `<span class="cp-desc">no schedule — manual backups only</span>`;
    return { html, picker: null };
  }
  const rotation = mode === "rotation";
  const [c] = await cronAsk([{ expr, kind: mode, count: rotation ? 2 : 3, prev: rotation }]);
  if (c.error) return { html: `<span class="cp-err">${esc(c.error)}</span>`, picker: null };
  const fires = (ts) => ts.map((t) => esc(fmtFire(new Date(t)))).join(" · ");
  const lines = rotation
    ? [`<span class="cp-desc">New rotation period (fresh chain folder) starts ${esc(c.description)}.</span>`,
      `Current period since ${esc(fmtFire(new Date(c.prev)))}.`,
      `Next periods: ${fires(c.next)}`]
    : [`<span class="cp-desc">Backup runs ${esc(c.description)}.</span>`, `Next: ${fires(c.next)}`];
  return { html: lines.join("<br>"), picker: c.picker };
}

export function cronFieldHtml(id, label, value, placeholder, helpHtml, mode) {
  const days = CRON_DOWS.map((d, i) =>
    `<label class="cb-day"><input type="checkbox" value="${i}">${d}</label>`).join("");
  const doms = Array.from({ length: 31 }, (_, i) =>
    `<label class="cb-day"><input type="checkbox" value="${i + 1}">${i + 1}</label>`).join("");
  // Only a schedule can be "manual" (no runs); a rotation is always required.
  const manualOpt = mode === "schedule" ? `<option value="manual">manual</option>` : "";
  return `
    <label class="field"><span>${esc(label)}
      <button type="button" class="help" data-help="${esc(id)}" aria-expanded="false" title="field help">?</button></span>
      <input type="text" id="${esc(id)}" class="mono" value="${esc(value)}" placeholder="${esc(placeholder)}"
             autocomplete="off" spellcheck="false"></label>
    <div class="cron-builder" id="${esc(id)}-builder">
      <span class="cb-inline">Type
        <select id="${esc(id)}-freq"><option value="day">day</option><option value="week">week</option><option value="month">month</option>${manualOpt}<option value="custom">custom</option></select>
      </span>
      <span class="cb-inline" id="${esc(id)}-time-wrap">at <input type="time" id="${esc(id)}-time" value="02:00"></span>
      <span class="cb-inline cb-multi" id="${esc(id)}-days-wrap" hidden>on ${days}</span>
      <span class="cb-inline cb-multi" id="${esc(id)}-doms-wrap" hidden>on day ${doms}</span>
    </div>
    <div class="cron-note" id="${esc(id)}-note" hidden>Custom cron — the picker can’t represent this schedule; edit the cron field directly.</div>
    <div class="help-pop" id="${esc(id)}-help" hidden>${helpHtml}</div>
    <div class="cron-preview" id="${esc(id)}-preview"></div>`;
}

export function wireCronField(backdrop, id, mode) {
  const q = (sel) => $(sel, backdrop);
  const input = q(`#${id}`);
  const preview = q(`#${id}-preview`);
  const note = q(`#${id}-note`);
  const builder = q(`#${id}-builder`);

  // The picker and the raw cron box are shown together and kept in sync: the picker
  // writes into the text input (the single source of truth read on submit), and
  // editing the raw cron reloads the picker when the schedule is representable.
  const freq = q(`#${id}-freq`);
  const time = q(`#${id}-time`);
  const timeWrap = q(`#${id}-time-wrap`);
  const daysWrap = q(`#${id}-days-wrap`);
  const domsWrap = q(`#${id}-doms-wrap`);
  const hasManual = mode === "schedule";

  const syncRows = () => {
    const f = freq.value;
    // manual = no schedule; custom = raw cron only — neither uses the boxes.
    timeWrap.hidden = f === "manual" || f === "custom";
    daysWrap.hidden = f !== "week";     // weekly → pick weekdays
    domsWrap.hidden = f !== "month";    // monthly → pick days of the month
  };
  const checked = (wrap) => [...wrap.querySelectorAll("input:checked")].map((c) => c.value);
  const buildCron = () => {
    if (freq.value === "custom") return input.value; // raw cron is the editor
    if (freq.value === "manual") return "";
    const [h, m] = (time.value || "02:00").split(":");
    const hh = +h || 0, mm = +m || 0;
    if (freq.value === "week") {
      const days = checked(daysWrap).map((v) => CRON_DOWS[+v].toLowerCase());
      return `${mm} ${hh} * * ${days.length ? days.join(",") : "*"}`;
    }
    if (freq.value === "month") {
      const dom = checked(domsWrap);
      return `${mm} ${hh} ${dom.length ? dom.join(",") : "1"} * *`;
    }
    return `${mm} ${hh} * * *`;
  };

  // Load the cron into the picker, in the form the gateway read it in. One the
  // picker can't faithfully represent selects "custom": the boxes hide and the
  // raw cron field is the editor (never silently rewritten).
  const loadBuilder = (raw, picker) => {
    if (!raw) {
      if (hasManual) freq.value = "manual";
    } else if (!picker) {
      freq.value = "custom";
    } else {
      time.value = picker.time;
      freq.value = picker.dom ? "month" : picker.dow ? "week" : "day";
      domsWrap.querySelectorAll("input").forEach((cb) => { cb.checked = !!picker.dom?.includes(+cb.value); });
      daysWrap.querySelectorAll("input").forEach((cb) => { cb.checked = !!picker.dow?.includes(+cb.value); });
    }
    syncRows();
  };

  // Ask the gateway about the cron box: the preview, and the picker's form of it
  // (`load`: when the box was edited, not the picker). An edit drops the
  // answers and the question still waiting from before it, and locks the
  // picker until its own answer: till then the picker holds the older form.
  let asked = 0;
  let typing;
  const refresh = async (load) => {
    clearTimeout(typing);
    if (load) builder.inert = true;
    const raw = input.value.trim();
    const mine = ++asked;
    let r;
    try { r = await cronPreviewHtml(raw, mode); }
    catch (err) { r = { html: `<span class="cp-err">${esc(err.message)}</span>`, picker: null }; }
    if (mine !== asked) return;
    preview.innerHTML = r.html;
    if (load) loadBuilder(raw, r.picker);
    builder.inert = false;
    // Flag custom cron so it's obvious the boxes above don't drive the schedule.
    note.hidden = !raw || !!r.picker;
  };
  input.addEventListener("input", () => {
    clearTimeout(typing);
    asked++;
    builder.inert = true;
    typing = setTimeout(() => refresh(true), 250);
  });
  const fromBuilder = () => { input.value = buildCron(); refresh(false); };
  freq.addEventListener("change", () => { syncRows(); fromBuilder(); });
  time.addEventListener("input", fromBuilder);
  daysWrap.addEventListener("change", fromBuilder);
  domsWrap.addEventListener("change", fromBuilder);

  syncRows();
  refresh(true);

  const help = q(`[data-help="${id}"]`);
  const pop = q(`#${id}-help`);
  help.addEventListener("click", () => {
    pop.hidden = !pop.hidden;
    help.setAttribute("aria-expanded", String(!pop.hidden));
  });
}

const CRON_FIELDS_HELP = `
  <code>minute hour day-of-month month day-of-week</code> — five cron fields, evaluated in <b>UTC</b>.<br>
  <code>*</code> any · <code>a-b</code> range · <code>a,b</code> list · <code>*/n</code> every n ·
  names ok for month (<code>jan</code>…) and weekday (<code>sun</code>…).`;

export const SCHEDULE_HELP = `${CRON_FIELDS_HELP}<br><br>
  When the automatic backup fires. All fields must match (AND). Examples:
  <code>0 2 * * *</code> daily 02:00 · <code>30 1 * * sun</code> Sundays 01:30 ·
  <code>0 */6 * * *</code> every 6 h.<br><br>
  Restrict day-of-month <i>or</i> day-of-week, never both (server rejects it). Weekdays: 0 or 7 =
  Sunday, 1 = Monday, or names; <code>mon#1</code> = first Monday. Empty = manual backups only.`;

export const ROTATION_HELP = `${CRON_FIELDS_HELP}<br><br>
  Not a job trigger: it defines <b>period boundaries</b> for organizing backups. The first backup
  after a boundary starts a new rotation folder with a fresh full-backup chain; retention with
  unit <code>rotations</code> keeps the newest N chains. Example: <code>0 0 1 * *</code> =
  monthly periods.`;

/* Simple modal; returns the backdrop node. `render` fills the .modal div. */
export function openModal(title, bodyHtml) {
  const backdrop = document.createElement("div");
  backdrop.className = "modal-backdrop";
  backdrop.innerHTML = `<div class="modal"><h3>${esc(title)}</h3><div class="modal-body">${bodyHtml}</div></div>`;
  backdrop.addEventListener("click", (e) => { if (e.target === backdrop) backdrop.remove(); });
  $("#modal-root").appendChild(backdrop);
  return backdrop;
}

/* Standard modal-form wiring: [data-cancel] closes; [data-go] runs `go`, and a
 * thrown error lands in the modal's last .form-error (the submit slot) — or a
 * toast when the modal has none. Validation inside `go` should throw. */
export function wireForm(backdrop, go) {
  const cancel = $("[data-cancel]", backdrop);
  if (cancel) cancel.onclick = () => backdrop.remove();
  const btn = $("[data-go]", backdrop);
  if (btn && go) btn.onclick = async () => {
    const errs = backdrop.querySelectorAll(".form-error");
    const err = errs.length ? errs[errs.length - 1] : null;
    if (err) err.textContent = "";
    try { await go(); }
    catch (e) { if (err) err.textContent = e.message; else toast(e.message, "error"); }
  };
  return backdrop;
}

/* Enable [data-go] only once the typed confirmation matches `expected`. */
export function wireTypedConfirm(backdrop, inputSel, expected) {
  const input = $(inputSel, backdrop);
  const go = $("[data-go]", backdrop);
  input.addEventListener("input", () => { go.disabled = input.value.trim() !== expected; });
}

/* Auto-scrolling log panel (job + mount views). `appendLine` adds a line,
 * sticking to the bottom when already there. `showProgress` renders tqdm-style
 * bars that redraw in place — one persistent line per bar, keyed by the text
 * before the percentage (so a 2-disk backup gets one line per disk, and the
 * varying whitespace before "  3%" vs "100%" doesn't spawn new lines). */
export function logView(node) {
  const nearBottom = () => node.scrollTop + node.clientHeight >= node.scrollHeight - 30;
  const progressNodes = new Map();
  return {
    appendLine(text, cls = "") {
      const atBottom = nearBottom();
      const div = document.createElement("div");
      if (cls) div.className = cls;
      div.textContent = text;
      node.appendChild(div);
      if (atBottom) node.scrollTop = node.scrollHeight;
    },
    showProgress(text) {
      const atBottom = nearBottom();
      const label = text.replace(/\s*\d{1,3}%.*$/, "");
      let line = progressNodes.get(label);
      if (!line) {
        line = document.createElement("div");
        line.className = "progress-line";
        node.appendChild(line);
        progressNodes.set(label, line);
      }
      line.textContent = text;
      if (atBottom) node.scrollTop = node.scrollHeight;
    },
  };
}

/* Simple/Advanced segmented toggle: markup + wiring (Virtual infrastructure + VMs pages).
 * `apply` receives the new mode after it's persisted to `storageKey`. */
export function segmentedHtml(id, simple) {
  return `<div class="segmented" id="${id}">
    <button class="${simple ? "active" : ""}" data-view-mode="simple">Simple</button>
    <button class="${simple ? "" : "active"}" data-view-mode="advanced">Advanced</button>
  </div>`;
}
export function wireViewToggle(sel, current, storageKey, apply) {
  main.querySelectorAll(`${sel} [data-view-mode]`).forEach((btn) => {
    btn.addEventListener("click", () => {
      if (btn.dataset.viewMode === current) return;
      localStorage.setItem(storageKey, btn.dataset.viewMode);
      apply(btn.dataset.viewMode);
    });
  });
}
