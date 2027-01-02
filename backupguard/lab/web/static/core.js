"use strict";
/* Shared by every page: requests, formats, and small pieces of interface. */

const MIB = 1024 * 1024;
const byId = (id) => document.getElementById(id);

/* ---- requests ---- */

async function labProblem(response) {
  try {
    const { detail } = await response.json();
    if (typeof detail === "string") return detail;
    return "Check the values: " + detail.map((d) => `${d.loc.at(-1)}: ${d.msg}`).join("; ");
  } catch {
    return `The server answered ${response.status}`;
  }
}

async function labGet(path) {
  const response = await fetch(path);
  if (response.status === 401) location.reload();
  if (!response.ok) throw new Error(await labProblem(response));
  return response.json();
}

/* Sends a change. If the server asks for a confirmation of a cloud transfer,
   the user is asked, and the change is sent again only if they agree. */
async function labPost(path, body) {
  const headers = { "X-Lab-Token": document.querySelector("meta[name=lab-token]").content };
  const raw = body instanceof Blob;
  if (body !== undefined && !raw) headers["Content-Type"] = "application/json";
  const response = await fetch(path, { method: "POST", headers, body: raw || body === undefined ? body : JSON.stringify(body) });
  if (response.status === 401) location.reload();
  if (response.status === 428) {
    const { estimate } = await response.json();
    if (!await confirmCloud(estimate)) throw new Error("Nothing was sent to AWS.");
    return labPost(path, { ...body, confirmed: true });
  }
  if (!response.ok) throw Object.assign(new Error(await labProblem(response)), { status: response.status });
  return response.json();
}

/* ---- formats ---- */

const count = (value) => value.toLocaleString("en");
const several = (n, word) => `${count(n)} ${word}${n === 1 ? "" : "s"}`;
function amount(bytes) {
  if (bytes === null || bytes === undefined) return "";
  for (const [unit, size] of [["TiB", MIB ** 2], ["GiB", 1024 * MIB], ["MiB", MIB], ["KiB", 1024]]) {
    if (bytes >= size) return `${(bytes / size).toLocaleString("en", { maximumFractionDigits: 1 })} ${unit}`;
  }
  return `${count(Math.round(bytes))} bytes`;
}
const exactly = (bytes) => bytes === null || bytes === undefined ? null : bytes < 1024 ? `${count(bytes)} bytes` : `${amount(bytes)} (${count(bytes)} bytes)`;
const speed = (value) => value === null || value === undefined ? null : `${amount(Math.round(value))}/s`;
const percent = (value) => value === null || value === undefined ? null : `${value.toFixed(0)}%`;
function duration(value) {
  if (value === null || value === undefined) return null;
  if (value < 0.1) return `${(1000 * value).toFixed(1)} ms`;
  return value < 60 ? `${value.toFixed(1)} s` : `${Math.floor(value / 60)} min ${Math.floor(value % 60)} s`;
}
/* Audit records keep whole seconds only. */
const whole = (seconds) => seconds === null || seconds === undefined ? null : seconds < 1 ? "under 1 s" : duration(seconds).replace(".0 s", " s");
const when = (iso) => iso ? new Date(iso).toLocaleString("en-GB", { day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "never";
const hex = (value) => value.toString(16).toUpperCase().padStart(2, "0");

const COULD_NOT_CHECK = ["UNREACHABLE", "PERMISSION_DENIED", "UNSTABLE_FILE", "NOT_VERIFIED", "INTERRUPTED", "UNVERIFIED", "NOT_FULLY_CHECKED", "UNKNOWN"];
function statusStyle(status) {
  if (["VERIFIED", "HEALTHY", "PASSED", "OK", "Enabled", "DONE"].includes(status)) return "healthy";
  if (["NOT_CHECKED", "NO_COPY", "NOT_TESTED", "ORPHANED", "SOURCE_DELETED"].includes(status)) return "";
  return COULD_NOT_CHECK.includes(status) || status === "CANCELLED" ? "warning" : "corrupted";
}
const REPLICA = { local: "Local storage", s3: "AWS S3" };
const HEALTH = { HEALTHY: "Healthy", PROBLEMS_FOUND: "Problems found", NOT_FULLY_CHECKED: "Not fully checked", NOT_CHECKED: "Not checked yet" };

/* ---- pieces ---- */

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = text;
  if (className) node.className = className;
  return node;
}
const badge = (status, text) => element("span", text || status, `badge ${statusStyle(status)}`);

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg"), use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", `/static/icons.svg#${name}`);
  svg.append(use);
  return svg;
}

function button(text, className, action) {
  const node = element("button", text, `btn ${className || ""}`);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}

/* rows: [name, value, style]; empty values are left out; a value may be a node */
function facts(list, rows) {
  list.replaceChildren(...rows.filter(([, value]) => value !== null && value !== undefined && value !== "" && value !== false)
    .flatMap(([name, value, style]) => {
      const cell = element("dd", value instanceof Node ? null : String(value), style);
      if (value instanceof Node) cell.append(value);
      return [element("dt", name), cell];
    }));
  return list;
}
/* Each name with its value in one cell */
function cells(list, rows) {
  list.replaceChildren(...rows.filter(([, value]) => value !== null && value !== undefined).map(([name, value, style]) => {
    const cell = element("div");
    cell.append(element("dt", name), element("dd", value, style));
    return cell;
  }));
}

/* rows: arrays of texts or nodes; the first cell of each row is its heading.
   A text of numbers and units is set to the right. */
function table(body, rows) {
  body.replaceChildren(...rows.map(([first, ...rest]) => {
    const row = element("tr"), head = element("th");
    head.scope = "row";
    head.append(first);
    row.append(head, ...rest.map((cell) => {
      if (cell instanceof HTMLTableCellElement) return cell;
      const td = element("td", cell instanceof Node ? null : cell);
      if (cell instanceof Node) td.append(cell);
      else if (/^[\d,.]+( |$|%)/.test(cell ?? "")) td.className = "num";
      return td;
    }));
    return row;
  }));
}

function empty(title, text) {
  const box = element("div", undefined, "empty");
  box.append(element("b", title), text);
  return box;
}

/* Horizontal bars on one scale from zero. rows: {name, value, text, note};
   a value that was not measured has no bar, only its text. */
function bars(box, rows, largest) {
  const most = largest || Math.max(...rows.map((r) => r.value || 0));
  box.classList.add("bars");
  box.replaceChildren(...rows.map((r) => {
    const row = element("div", undefined, "bar-row"), track = element("div", undefined, "bar-track");
    if (r.value) {
      const bar = element("div", undefined, "bar");
      /* The same room is kept for every text, so that lengths stay true. */
      bar.style.width = `calc((100% - 7.5rem) * ${r.value / most})`;
      if (r.color) bar.style.background = r.color;
      track.append(bar);
    }
    track.append(element("span", r.text, r.value === null || r.value === undefined ? "bar-text muted" : "bar-text"));
    row.append(element("div", r.name, "bar-name"), track);
    if (r.note) row.append(element("div", r.note, "bar-note"));
    return row;
  }));
}

function problem(text) {
  const box = byId("problem");
  if (!box) { if (text) toast(text, "ERROR"); return; }
  box.textContent = text || "";
  box.hidden = !text;
}

function toast(text, level = "INFO") {
  const node = element("div", text, `toast ${level}`);
  node.setAttribute("role", level === "ERROR" ? "alert" : "status");
  byId("toasts").append(node);
  setTimeout(() => node.remove(), level === "ERROR" ? 9000 : 5000);
}

/* Runs an action and shows its problem, if there is one. */
async function attempt(action) {
  problem("");
  try { return await action(); } catch (error) { problem(error.message); return undefined; }
}

function ask({ title, body, agree, style = "primary" }) {
  const dialog = element("dialog"), head = element("header"), content = element("div", undefined, "body"), foot = element("footer");
  head.append(element("h2", title));
  content.append(...[body].flat());
  return new Promise((done) => {
    const close = (answer) => { dialog.close(); dialog.remove(); done(answer); };
    foot.append(button("Cancel", "", () => close(false)), button(agree, style, () => close(true)));
    dialog.addEventListener("cancel", (event) => { event.preventDefault(); close(false); });
    dialog.append(head, content, foot);
    document.body.append(dialog);
    dialog.showModal();
  });
}

function confirmCloud(estimate) {
  const list = facts(element("dl", undefined, "facts"), [
    ["Bucket", estimate.bucket], ["Region", estimate.region || "from your AWS settings"],
    ["To upload", exactly(estimate.upload_bytes)],
    ["To download, about", exactly(estimate.download_bytes)],
    ["Your limit", amount(estimate.limit_bytes)],
  ]);
  const note = element("p", "These are amounts of data, not a price. AWS bills storage, requests and downloads by its own rules, "
    + "and what is uploaded stays in the bucket until you delete it in AWS.", "note");
  note.style.marginTop = ".8rem";
  return ask({ title: estimate.what, body: [list, note], agree: "Send to AWS" });
}

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); toast("Copied"); } catch { toast("The browser did not allow copying", "WARNING"); }
}

/* Asks again after a while, sooner while something is running. */
function poll(path, show, slow = 3000) {
  let timer = 0, turn = 0, missed = 0;
  const LOST = "The BackupGuard server does not answer.";
  async function refresh() {
    clearTimeout(timer);
    const mine = ++turn;
    let pause = slow;
    try {
      const state = await labGet(path);
      if (mine !== turn) return;
      missed = 0;
      if (byId("problem")?.textContent === LOST) problem(""); /* it answers again */
      show(state);
      if (state.busy || state.running) pause = 400;
    } catch (error) {
      if (mine === turn && !(error instanceof TypeError)) problem(error.message);
      else if (mine === turn && ++missed > 1) problem(LOST); /* one missed answer is not an outage */
    }
    if (mine === turn) timer = setTimeout(refresh, pause);
  }
  refresh();
  const send = async (action, body) => { await attempt(() => labPost(action, body)); refresh(); };
  return Object.assign(send, { refresh });
}
