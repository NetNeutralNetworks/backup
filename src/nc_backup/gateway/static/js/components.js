/* ---------------- cron editor ----------------
 * Client-side interpreter for the 5-field cron strings the service uses
 * (schedule = when backups run, rotation = when a new period/chain starts).
 * Classic cron day-of-week numbering (0/7 = Sunday); numeric weekdays get a
 * warning because APScheduler counts 0 = Monday — names are unambiguous. */

import { availableServers, currentServer } from "./state.js";
import { $, esc, main, toast } from "./core.js";

/* <option> list of the session's servers, the active one preselected. */
export function serverOptionsHtml() {
  return availableServers.map((s) =>
    `<option value="${esc(s.id)}" ${s.id === currentServer ? "selected" : ""}>${esc(s.label)}</option>`).join("");
}

const CRON_MONTHS = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const CRON_DOWS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const CRON_MONTH_NAMES = Object.fromEntries(CRON_MONTHS.map((n, i) => [n.toLowerCase(), i]).slice(1));
const CRON_DOW_NAMES = Object.fromEntries(CRON_DOWS.map((n, i) => [n.toLowerCase(), i]));

export function parseCron(expr) {
  const fields = expr.trim().split(/\s+/);
  if (fields.length !== 5) {
    throw new Error("needs 5 fields: minute hour day-of-month month day-of-week");
  }
  const parseField = (field, min, max, names, label) => {
    const out = new Set();
    for (const part of field.split(",")) {
      const [rangePart, stepPart, junk] = part.split("/");
      if (junk !== undefined || part === "") throw new Error(`${label}: bad item '${part}'`);
      const step = stepPart === undefined ? 1 : Number(stepPart);
      if (!Number.isInteger(step) || step < 1) throw new Error(`${label}: bad step '${part}'`);
      let lo = min, hi = max;
      if (rangePart !== "*") {
        const [a, b, extra] = rangePart.split("-");
        if (extra !== undefined) throw new Error(`${label}: bad range '${rangePart}'`);
        const norm = (s) => {
          const named = names?.[String(s).toLowerCase()];
          const v = named !== undefined ? named : Number(s);
          if (s === "" || s === undefined || !Number.isInteger(v)) throw new Error(`${label}: bad value '${s}'`);
          return v;
        };
        lo = norm(a);
        hi = b === undefined ? lo : norm(b);
      }
      if (lo < min || hi > max || lo > hi) throw new Error(`${label}: '${part}' out of range ${min}-${max}`);
      for (let v = lo; v <= hi; v += step) out.add(v);
    }
    return out;
  };
  const dow = parseField(fields[4], 0, 7, CRON_DOW_NAMES, "day-of-week");
  if (dow.delete(7)) dow.add(0); // 7 = Sunday, as in classic cron
  return {
    minute: parseField(fields[0], 0, 59, null, "minute"),
    hour: parseField(fields[1], 0, 23, null, "hour"),
    dom: parseField(fields[2], 1, 31, null, "day-of-month"),
    month: parseField(fields[3], 1, 12, CRON_MONTH_NAMES, "month"),
    dow,
    minuteStar: fields[0] === "*",
    hourStar: fields[1] === "*",
    domStar: fields[2] === "*",
    monthStar: fields[3] === "*",
    dowStar: fields[4] === "*",
    dowNumeric: fields[4] !== "*" && /\d/.test(fields[4]),
  };
}

function cronDayMatches(c, day) {
  if (!c.month.has(day.getUTCMonth() + 1)) return false;
  const domOk = c.dom.has(day.getUTCDate());
  const dowOk = c.dow.has(day.getUTCDay());
  // classic cron: both dom and dow restricted → OR (the validator rejects
  // that case anyway); otherwise a * field is a wildcard → AND
  return !c.domStar && !c.dowStar ? domOk || dowOk : domOk && dowOk;
}

/* Next `count` fire times strictly after `from` (scans up to two years). */
export function cronNextFires(c, count = 3, from = new Date()) {
  const fires = [];
  const hours = [...c.hour].sort((a, b) => a - b);
  const minutes = [...c.minute].sort((a, b) => a - b);
  const day0 = Date.UTC(from.getUTCFullYear(), from.getUTCMonth(), from.getUTCDate());
  for (let d = 0; d <= 731 && fires.length < count; d++) {
    const day = new Date(day0 + d * 86400000);
    if (!cronDayMatches(c, day)) continue;
    for (const h of hours) {
      for (const m of minutes) {
        const t = new Date(day.getTime() + (h * 60 + m) * 60000);
        if (t > from) {
          fires.push(t);
          if (fires.length >= count) return fires;
        }
      }
    }
  }
  return fires;
}

/* Most recent fire time at or before `from` (for "current period since …"). */
function cronPrevFire(c, from = new Date()) {
  const hours = [...c.hour].sort((a, b) => b - a);
  const minutes = [...c.minute].sort((a, b) => b - a);
  const day0 = Date.UTC(from.getUTCFullYear(), from.getUTCMonth(), from.getUTCDate());
  for (let d = 0; d <= 731; d++) {
    const day = new Date(day0 - d * 86400000);
    if (!cronDayMatches(c, day)) continue;
    for (const h of hours) {
      for (const m of minutes) {
        const t = new Date(day.getTime() + (h * 60 + m) * 60000);
        if (t <= from) return t;
      }
    }
  }
  return null;
}

export function describeCron(c) {
  const sorted = (set) => [...set].sort((a, b) => a - b);
  const pad = (n) => String(n).padStart(2, "0");
  const hours = sorted(c.hour);
  const minutes = sorted(c.minute);
  let time;
  if (c.minuteStar && c.hourStar) time = "every minute";
  else if (c.minuteStar) time = `every minute during ${hours.map((h) => `${pad(h)}:xx`).join(", ")} UTC`;
  else if (c.hourStar) time = `at minute ${minutes.join(", ")} of every hour`;
  else if (hours.length * minutes.length <= 4) {
    time = `at ${hours.flatMap((h) => minutes.map((m) => `${pad(h)}:${pad(m)}`)).join(", ")} UTC`;
  } else time = `at minutes ${minutes.join(",")} past hours ${hours.join(",")} UTC`;
  const days = [];
  if (!c.domStar) days.push(`on day ${sorted(c.dom).join(", ")} of the month`);
  if (!c.dowStar) days.push(`on ${sorted(c.dow).map((d) => CRON_DOWS[d]).join(", ")}`);
  if (!c.monthStar) days.push(`in ${sorted(c.month).map((m) => CRON_MONTHS[m]).join(", ")}`);
  return `${time}, ${days.length ? days.join(", ") : "every day"}`;
}

function ordinal(n) {
  const s = ["th", "st", "nd", "rd"], v = n % 100;
  return n + (s[(v - 20) % 10] || s[v] || s[0]);
}
function cap(s) { return s.charAt(0).toUpperCase() + s.slice(1).toLowerCase(); }

/* Short, human, best-effort cron label for the simple cluster view; falls back
 * to the raw expression for anything it can't summarize. e.g. "daily",
 * "every Mon, Fri", "every 4th Mon", "monthly (1st)". */
export function cronShort(expr) {
  if (!expr) return "manual";
  const fields = expr.trim().split(/\s+/);
  if (fields.length === 5) {
    // nth-weekday extension (mon#4 / 1#4) — parseCron can't, so match it here.
    const m = fields[4].match(/^([a-z]{3}|[0-7])#([1-5])$/i);
    if (m && fields[2] === "*") {
      const dow = /^\d$/.test(m[1]) ? CRON_DOWS[+m[1] % 7] : cap(m[1]);
      return `every ${ordinal(+m[2])} ${dow}`;
    }
  }
  let c;
  try { c = parseCron(expr); } catch { return expr; }
  const dows = [...c.dow].sort((a, b) => a - b);
  const doms = [...c.dom].sort((a, b) => a - b);
  const months = () => [...c.month].sort((a, b) => a - b).map((mo) => CRON_MONTHS[mo]).join(", ");
  if (!c.domStar && c.dowStar) {  // day-of-month → monthly
    const which = doms.map(ordinal).join(", ");
    return c.monthStar ? `monthly (${which})` : `${which} of ${months()}`;
  }
  if (c.domStar && !c.dowStar) {  // day-of-week → weekly
    const set = new Set(dows);
    if (dows.length === 7) return "daily";
    if (dows.length === 5 && [1, 2, 3, 4, 5].every((d) => set.has(d))) return "weekdays";
    if (dows.length === 2 && set.has(0) && set.has(6)) return "weekends";
    return `every ${dows.map((d) => CRON_DOWS[d]).join(", ")}`;
  }
  if (c.domStar && c.dowStar) return c.monthStar ? "daily" : `daily in ${months()}`;
  return expr;
}

function fmtFire(t) {
  const opts = { weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false };
  const utc = t.toLocaleString(undefined, { ...opts, timeZone: "UTC" });
  const local = t.toLocaleString(undefined, opts);
  return `${utc} UTC (${local} local)`;
}

function cronPreviewHtml(expr, mode) {
  if (!expr) {
    return mode === "rotation"
      ? `<span class="cp-err">rotation is required</span>`
      : `<span class="cp-desc">no schedule — manual backups only</span>`;
  }
  let c;
  try { c = parseCron(expr); }
  catch (err) { return `<span class="cp-err">${esc(err.message)}</span>`; }
  const warnings = [];
  if (!c.domStar && !c.dowStar) {
    warnings.push("restricts both day-of-month and day-of-week — the server rejects this; restrict only one");
  }
  if (c.dowNumeric) {
    warnings.push("numeric weekdays are ambiguous (cron: 0=Sun, APScheduler: 0=Mon) — use names sun…sat");
  }
  const lines = [];
  if (mode === "rotation") {
    lines.push(`<span class="cp-desc">New rotation period (fresh chain folder) starts ${esc(describeCron(c))}.</span>`);
    const prev = cronPrevFire(c);
    if (prev) lines.push(`Current period since ${esc(fmtFire(prev))}.`);
    const next = cronNextFires(c, 2);
    if (next.length) lines.push(`Next period${next.length > 1 ? "s" : ""}: ${next.map((t) => esc(fmtFire(t))).join(" · ")}`);
  } else {
    lines.push(`<span class="cp-desc">Backup runs ${esc(describeCron(c))}.</span>`);
    const next = cronNextFires(c, 3);
    if (next.length) lines.push(`Next: ${next.map((t) => esc(fmtFire(t))).join(" · ")}`);
    else lines.push(`<span class="cp-warn">never fires in the next two years</span>`);
  }
  for (const w of warnings) lines.push(`<span class="cp-warn">⚠ ${esc(w)}</span>`);
  return lines.join("<br>");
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
  const pad = (n) => String(n).padStart(2, "0");
  const input = q(`#${id}`);
  const preview = q(`#${id}-preview`);
  const note = q(`#${id}-note`);

  // The picker and the raw cron box are shown together and kept in sync: the picker
  // writes into the text input (the single source of truth read on submit), and
  // editing the raw cron reloads the picker when the schedule is representable.
  const freq = q(`#${id}-freq`);
  const time = q(`#${id}-time`);
  const timeWrap = q(`#${id}-time-wrap`);
  const daysWrap = q(`#${id}-days-wrap`);
  const domsWrap = q(`#${id}-doms-wrap`);
  const hasManual = mode === "schedule";

  // The shape the simple picker can represent: a single fire time, month = *,
  // and only one of day-of-month / day-of-week constrained.
  const pickerShape = (c) =>
    c.hour.size === 1 && c.minute.size === 1 && !c.hourStar && !c.minuteStar
    && c.monthStar && (c.domStar || c.dowStar);
  // True when the raw cron maps onto the picker, or when an empty schedule can
  // mean "manual".
  const isRepresentable = (raw) => {
    raw = (raw || "").trim();
    if (!raw) return hasManual;
    let c; try { c = parseCron(raw); } catch { return false; }
    return pickerShape(c);
  };
  // Flag custom cron so it's obvious the boxes above don't drive the schedule.
  const refreshNote = () => {
    note.hidden = !input.value.trim() || isRepresentable(input.value);
  };
  const update = () => {
    preview.innerHTML = cronPreviewHtml(input.value.trim(), mode);
    refreshNote();
  };
  // User edited the raw cron: reload the picker when representable (no-op otherwise),
  // then refresh preview + note.
  input.addEventListener("input", () => { loadBuilder(); update(); });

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
  const fromBuilder = () => { input.value = buildCron(); update(); };

  // Load the current cron into the builder. A schedule the picker can't
  // faithfully represent selects "custom": the boxes hide and the raw cron
  // field is the editor (never silently rewritten).
  const toCustom = () => { freq.value = "custom"; syncRows(); return false; };
  const loadBuilder = () => {
    const raw = input.value.trim();
    if (!raw) { if (hasManual) { freq.value = "manual"; syncRows(); return true; } return false; }
    let c; try { c = parseCron(raw); } catch { return toCustom(); }
    if (!pickerShape(c)) return toCustom();
    time.value = `${pad([...c.hour][0])}:${pad([...c.minute][0])}`;
    if (!c.domStar) {
      freq.value = "month";
      domsWrap.querySelectorAll("input").forEach((cb) => { cb.checked = c.dom.has(+cb.value); });
    } else if (!c.dowStar) {
      freq.value = "week";
      daysWrap.querySelectorAll("input").forEach((cb) => { cb.checked = c.dow.has(+cb.value); });
    } else {
      freq.value = "day";
    }
    syncRows();
    return true;
  };

  freq.addEventListener("change", () => { syncRows(); fromBuilder(); });
  time.addEventListener("input", fromBuilder);
  daysWrap.addEventListener("change", fromBuilder);
  domsWrap.addEventListener("change", fromBuilder);

  // Populate the picker from the current cron ("custom" if not representable),
  // then render the preview + custom-cron note.
  loadBuilder();
  update();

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
  Restrict day-of-month <i>or</i> day-of-week, never both (server rejects it). Prefer weekday
  <i>names</i>: numeric weekdays mean different days in cron (0=Sun) and APScheduler (0=Mon).
  Empty = manual backups only.`;

export const ROTATION_HELP = `${CRON_FIELDS_HELP}<br><br>
  Not a job trigger: it defines <b>period boundaries</b> for organizing backups. The first backup
  after a boundary starts a new rotation folder with a fresh full-backup chain; retention with
  unit <code>rotations</code> keeps the newest N periods. Example: <code>0 0 1 * *</code> =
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
