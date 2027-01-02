"use strict";
/* The experiment page. It only shows what the server sends. */

const MAX_LOG_LINES = 2000;
const ACTIONS = ["generate", "backup", "inject", "timestamps", "verify", "cancel", "reset"];
const STATE_STYLE = {
  GENERATING: "processing", BACKING_UP: "processing", INJECTING: "processing", VERIFYING: "processing", CHECKING_TIMESTAMPS: "processing",
  DATASET_READY: "info", BACKUP_READY: "healthy", FAULT_INJECTED: "warning", COMPLETED: "info", FAILED: "corrupted", CANCELLED: "warning",
};
const SETTLED = ["BACKUP_READY", "FAULT_INJECTED", "COMPLETED"];
let current = null, progress = null, compared = "", filesShown = "", otherRunning = false, replica = null, view = null;
let faultWays = [], faultsFor = "", mapKey = "";

/* ---- controls ---- */

function showFields() {
  const kind = byId("kind").value, custom = byId("size").value === "custom" && (kind === "single" || kind === "many");
  for (const box of document.querySelectorAll("[data-for]")) {
    const wanted = box.dataset.for.split(" ");
    box.hidden = !(wanted.includes(kind) || (custom && wanted.includes("custom")));
  }
  for (const box of document.querySelectorAll("[data-fault]")) box.hidden = !box.dataset.fault.split(" ").includes(byId("fault").value);
  byId("position-value").textContent = `${Number(byId("position").value).toFixed(1)}%`;
  byId("generate").textContent = kind === "library" ? "Load dataset" : kind === "upload" ? "Copy file" : "Generate files";
  const mode = document.querySelector("[name=mode]:checked").value;
  byId("mode-note").textContent = mode === "local" ? "The backup stays on this computer. Nothing is sent to AWS."
    : "You see how much is uploaded and confirm it first. If S3 fails, the step fails; it never falls back to local storage.";
}

let library = [];
async function loadLibrary() {
  if (!byId("library")) return;
  library = (await labGet("/api/library").catch(() => ({ datasets: [] }))).datasets.filter((d) => d.available);
  const wanted = new URLSearchParams(location.search).get("dataset");
  byId("library").replaceChildren(...library.map((d) => new Option(`${d.name} (${several(d.files, "file")}, ${amount(d.bytes)})`, d.id)));
  if (library.some((d) => d.id === wanted)) { byId("kind").value = "library"; byId("library").value = wanted; }
  byId("library-note").textContent = library.length ? "Originals are never changed. Up to 256 MiB is copied, so every damage type works; larger datasets are only read."
    : "There are no datasets yet. Add your files on the Datasets page.";
  showFields();
}

async function run(path, body) {
  await attempt(() => labPost(path, body));
}
byId("dataset-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const kind = byId("kind").value;
  if (kind === "library") {
    if (!byId("library").value) { problem("Add files on the Datasets page first."); return; }
    run("/api/load", { dataset: byId("library").value });
    return;
  }
  if (kind === "upload") {
    const file = byId("upload").files[0];
    if (!file) { problem("Choose a file first."); return; }
    run(`/api/upload?name=${encodeURIComponent(file.name)}`, file);
    return;
  }
  const bytes = byId("size").value === "custom" ? byId("custom-size").valueAsNumber * 1024 : Number(byId("size").value) * MIB;
  const sized = kind === "single" || kind === "many", counted = kind === "many" || kind === "mixed";
  run("/api/generate", { kind, seed: byId("seed").valueAsNumber, ...(sized && { size: bytes }), ...(counted && { count: byId("count").valueAsNumber }) });
});
byId("backup-form").addEventListener("submit", (event) => {
  event.preventDefault();
  run("/api/backup", { mode: document.querySelector("[name=mode]:checked").value });
});
byId("fault-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const way = faultWays[Number(byId("replica").value) || 0];
  run("/api/inject", {
    fault: byId("fault").value, position: byId("position").valueAsNumber, quantity: byId("quantity").valueAsNumber, seed: byId("fault-seed").valueAsNumber,
    file_number: byId("file").value === "" ? null : Number(byId("file").value), replica: way?.replica ?? null, ...(way?.method && { method: way.method }),
  });
});
for (const name of ["timestamps", "verify", "cancel", "reset"]) byId(name).addEventListener("click", () => run(`/api/${name}`));
for (const id of ["kind", "size", "fault", "modes"]) byId(id).addEventListener("change", showFields);
byId("fault").addEventListener("change", faultAllowed);
byId("replica").addEventListener("change", faultAllowed);
byId("position").addEventListener("input", showFields);
byId("file").addEventListener("change", () => { compared = ""; compare(); });
byId("toggle-side").addEventListener("click", () => {
  const wide = byId("layout").classList.toggle("wide");
  byId("experiment").classList.toggle("simple", wide);
  byId("toggle-side").textContent = wide ? "Show details" : "Hide details";
  byId("toggle-side").setAttribute("aria-expanded", !wide);
});
byId("inspect").addEventListener("click", () => {
  const first = current.fault?.changes?.[0], finding = current.result?.l3.problems.find((f) => f.byte_range && f.key);
  document.getElementById("compare-panel").scrollIntoView({ behavior: "smooth" });
  view?.bytesAt(first ? first.offset : finding ? Number(finding.byte_range.split("-")[0]) : 0);
});

/* Which damage is possible depends on where the backup is. */
async function loadFaults(state) {
  const key = `${state.experiment_id} ${state.replicas}`;
  if (!state.replicas.length || key === faultsFor) return;
  faultsFor = key;
  faultWays = (await labGet("/api/faults").catch(() => ({ ways: [] }))).ways;
  byId("replica").replaceChildren(...faultWays.map((w, n) => new Option(
    w.replica === "local" ? "Local storage" : w.method === "read" ? "AWS S3: change what is read (simulated)" : "AWS S3: upload a damaged variant", n)));
  byId("replica-box").hidden = faultWays.length < 2;
  const wanted = new URLSearchParams(location.search).get("fault");
  if (wanted && [...byId("fault").options].some((o) => o.value === wanted)) byId("fault").value = wanted;
  faultAllowed();
}
function faultAllowed() {
  const way = faultWays[Number(byId("replica").value) || 0], note = byId("fault-note");
  for (const option of byId("fault").options) option.disabled = Boolean(way?.refused[option.value]);
  if (byId("fault").selectedOptions[0]?.disabled) byId("fault").value = [...byId("fault").options].find((o) => !o.disabled)?.value;
  note.textContent = !way || way.replica === "local" ? "" : way.method === "read" ? "The object in S3 stays intact. The bytes are changed after the download, before L3 sees them."
    : "A damaged copy is uploaded under a new key and L3 reads that one. It has another version ID, so L3 reports CONTENT_MISMATCH.";
  note.hidden = !note.textContent;
  showFields();
}

/* ---- what the server reports ---- */

function show(state) {
  current = state;
  byId("state").textContent = state.state;
  byId("state").className = `badge ${STATE_STYLE[state.state] || ""}`;
  byId("experiment-id").textContent = state.experiment_id ? `Experiment ${state.experiment_id}` : "";
  for (const name of ACTIONS) byId(name).disabled = !state.allowed.includes(name);
  byId("export").classList.toggle("disabled", !state.experiment_id);
  if (state.message) problem(state.message);
  if (state.running_job) problem(`The ${state.running_job} page is working. The controls work again when it has ended.`);
  else if (otherRunning) problem("");
  otherRunning = Boolean(state.running_job);
  byId("verify").textContent = state.fault || !state.backup ? "Run L3 verification" : "Verify healthy backup";
  byId("verify-note").textContent = !state.backup ? "" : state.fault ? "L3 reads every backup and original. It is not told about the damage."
    : state.healthy_check ? `Healthy: L3 verified ${several(state.healthy_check.files, "file")} in ${duration(state.healthy_check.seconds)}.` : "Without damage, this shows that the backup is healthy.";
  byId("inspect").disabled = !(state.fault && state.fault.file && SETTLED.includes(state.state));

  const files = JSON.stringify(state.files);
  if (files !== filesShown) {
    filesShown = files;
    byId("file").replaceChildren(new Option("Chosen by the seed", ""), ...state.files.map((f, n) => new Option(f, n)));
  }
  loadFaults(state);
  if (!state.replicas.includes(replica) || !state.backup) replica = null;
  replicaButtons("map-replicas");
  replicaButtons("verdict-replicas");
  showVerdicts();
  showTruth(state.fault);
  showFound();
  showUsage(state.usage);
  chunks();
  flow.update(state, progress);
  compare();
  steps();
}

const seenReplica = () => replica || current.fault?.replica || current.result?.replica || current.replicas[0];
function replicaButtons(id) {
  const box = byId(id);
  box.hidden = current.replicas.length < 2;
  box.replaceChildren(...current.replicas.map((kind) => {
    const b = element("button", REPLICA[kind]);
    b.type = "button";
    b.setAttribute("aria-pressed", kind === seenReplica());
    b.addEventListener("click", () => { replica = kind; compared = mapKey = ""; show(current); });
    return b;
  }));
}

/* ---- chunk map ---- */

const explorer = chunkExplorer(byId("map-box"), {
  map: () => labGet(`/api/chunks?replica=${seenReplica()}`), sizes: () => labGet(`/api/chunk-sizes?replica=${seenReplica()}`),
  chunk: (n) => labGet(`/api/chunks/${n}?replica=${seenReplica()}`),
}, {
  checkSeconds: (kind) => current.result?.replicas.find((r) => r.kind === kind)?.l3.seconds,
  onBytes(file, offset, kind) {
    const n = current.files.indexOf(file);
    document.querySelector(".drawer.made")?.remove();
    const holder = element("div");
    drawer(file, [holder]);
    openContent(holder, file, [kind]).bytesAt(offset);
    if (n >= 0 && byId("file").value !== String(n)) { byId("file").value = String(n); compared = ""; compare(); }
  },
});
async function chunks() {
  const s = current, live = s.state === "VERIFYING";
  if (!s.backup) { mapKey = ""; byId("map-box").hidden = true; byId("map-empty").hidden = false; return; }
  if (!live && !SETTLED.includes(s.state) && !["FAILED", "CANCELLED"].includes(s.state)) return;
  const key = `${s.experiment_id} ${s.state} ${seenReplica()} ${Boolean(s.result)}`;
  if (key === mapKey) return;
  const fresh = mapKey.split(" ")[0] !== s.experiment_id;
  mapKey = key;
  byId("map-box").hidden = false;
  byId("map-empty").hidden = true;
  try {
    await explorer.load({ running: live, fresh });
    while (live && mapKey === key) { /* follows L3 while it reads */
      await new Promise((done) => setTimeout(done, 250));
      if (mapKey === key) await explorer.load({ running: true });
    }
  } catch { if (mapKey === key) mapKey = ""; }
}

/* ---- verdicts and evidence ---- */

const VERDICT_STYLE = { "no problem found": "healthy", "problem found": "corrupted", "could not check": "warning" };
function verdict(id, text, style, rows) {
  const box = byId(`verdict-${id}`), title = box.querySelector(".verdict-text");
  title.textContent = text;
  title.className = `verdict-text ${style}`;
  facts(box.querySelector("dl"), rows);
}
function showVerdicts() {
  const kind = seenReplica(), result = current.result?.replicas.find((r) => r.kind === kind);
  const baselines = result?.baselines || current.timestamps?.[kind];
  if (!baselines) for (const id of ["timestamp", "timestamp_and_size"]) verdict(id, "Not run yet", "muted", []);
  for (const b of baselines || []) {
    const missed = b.outcome === "missed";
    verdict(b.method, b.verdict[0].toUpperCase() + b.verdict.slice(1), missed ? "warning" : VERDICT_STYLE[b.verdict], [
      ["Compared with the truth", missed ? "missed the damage" : b.outcome || "the damage happens during L3", missed || b.outcome === "false alarm" ? "corrupted" : ""],
      ["Reason", b.problems[0]?.problem], ["Files checked", count(b.files_checked)], ["Time", duration(b.seconds)], ["Contents read", "none"],
    ]);
  }
  if (!result) { verdict("l3", "Not run yet", "muted", []); return; }
  const { l3, score } = result, wrong = Object.keys(l3.counts).filter((s) => s !== "VERIFIED");
  verdict("l3", wrong.join(", ") || "VERIFIED", statusStyle(wrong[0] || "VERIFIED"), [
    ["Compared with the truth", score.correct ? `correct: ${score.outcome}` : `wrong: expected ${score.expected}`, score.correct ? "healthy" : "corrupted"],
    ["Damaged chunks found", score.reported_chunks?.length], ["False alarms", score.false_alarms], ["Time", duration(l3.seconds)], ["Contents read", exactly(l3.bytes_read)],
  ]);
}

function showTruth(fault) {
  if (!fault) { byId("truth").replaceChildren(element("dt", "Nothing yet")); return; }
  const first = fault.changes[0];
  const how = fault.simulated ? "simulated during the check" : fault.replica === "s3" ? fault.method === "read" ? "simulated: the downloaded bytes are changed, the object is intact" : "a real damaged object, uploaded under a new key" : "the stored file was really changed";
  facts(byId("truth"), [
    ["Damage", fault.description], ["How", how], ["Backup", fault.replica && REPLICA[fault.replica]], ["File", fault.file || "the whole backup"],
    ["Bytes changed", fault.bytes_changed && count(fault.bytes_changed)], ["Bits changed", fault.bits_changed && count(fault.bits_changed)],
    ["First changed byte", first && `offset ${count(first.offset)}: 0x${hex(first.original)} → 0x${hex(first.modified)} (bit ${first.bits.join(", ")})`],
    ["Size", fault.size_before === undefined ? null : `${fault.size_before ?? "none"} → ${fault.size_after ?? "none"}`],
    ["Modified time", fault.time_unchanged ? "unchanged" : fault.modified_after && fault.modified_before ? "changed" : null],
    ["New object", fault.variant_key], ["Seed", fault.seed],
  ]);
}

function shorten(list) {
  const parts = list.split(",");
  return parts.length > 8 ? `${parts.slice(0, 8).join(", ")} and ${parts.length - 8} more` : parts.join(", ");
}
function showFound() {
  const result = current.result?.replicas.find((r) => r.kind === seenReplica());
  if (!result) { byId("found").replaceChildren(element("p", "Not checked yet", "muted")); return; }
  const { problems, problem_count: total, counts, cloud } = result.l3, nodes = [];
  if (!total) nodes.push(element("p", `${several(counts.VERIFIED || 0, "file")} VERIFIED, no problem found`, "healthy"));
  for (const f of problems.slice(0, 20)) {
    const box = element("details"), head = element("summary");
    box.open = nodes.length === 0;
    head.append(badge(f.status), " ", element("span", f.file || "the whole backup", "mono"));
    box.append(head, facts(element("dl", undefined, "facts"), [
      ["Reason", f.reason], ["Damaged chunk", f.chunk_id && shorten(f.chunk_id)], ["Bytes", f.byte_range && shorten(f.byte_range)],
      ["Last intact", f.last_verified && when(f.last_verified)], ["Object", f.key], ["Expected version", f.expected_version_id], ["Observed version", f.observed_version_id], ["What to do", f.suggested_action],
    ]));
    nodes.push(box);
  }
  if (total > 20) nodes.push(element("p", `${count(total - 20)} more in the export`, "muted small"));
  if (cloud) nodes.push(facts(element("dl", undefined, "facts"), [
    ["Read from", `${result.location}, dataset ${result.dataset}`], ["Downloaded", exactly(cloud.downloaded)],
    ["Requests", Object.entries(cloud.requests).map(([k, v]) => `${k} ${count(v)}`).join(", ")], ["Retries", cloud.retries], ["Exit code", result.l3.exit_code],
  ]));
  byId("found").replaceChildren(...nodes);
}

function showUsage(usage) {
  const names = Object.keys(STEP_NAMES).filter((name) => usage[name]);
  byId("usage-box").hidden = !names.length;
  table(byId("usage"), names.map((name) => {
    const u = usage[name], none = "not measured";
    return [STEP_NAMES[name], duration(u.seconds), amount(u.bytes), speed(u.bytes_per_second) || none, percent(u.cpu_percent) || none, u.peak_memory ? amount(u.peak_memory) : none, amount(u.cloud.uploaded), amount(u.cloud.downloaded)]
      .map((text, n) => n ? element("td", text, "num") : text);
  }));
}

/* ---- the three copies ---- */

/* They are read by the server on request, once per change. */
function openContent(holder, file, copies) {
  const fault = current.fault, about = current.result?.replicas.flatMap((r) => copies.includes(r.kind) ? r.l3.problems : []) || [];
  const checked = Boolean(current.result);
  return contentView(holder, {
    name: file, copies, fault: fault?.file === file ? fault : null, injected: fault?.file === file && fault.changes.length ? fault.changes : null,
    findings: checked ? [...about.filter((f) => f.file === file), { status: "VERIFIED", file: null }] : [],
  });
}
async function compare() {
  const s = current;
  if (!s.backup) { byId("compare").hidden = true; byId("compare-empty").hidden = false; byId("compare-file").textContent = compared = ""; return; }
  if (!SETTLED.includes(s.state) || s.allowed.length === 1 && s.allowed[0] === "cancel" || s.running_job) return;
  const number = byId("file").value, kind = seenReplica(), key = `${s.experiment_id} ${Boolean(s.fault)} ${Boolean(s.result)} ${number} ${kind}`;
  if (key === compared) return;
  compared = key;
  byId("compare").hidden = true; /* old values must not stand beside a new result */
  byId("compare-empty").hidden = false;
  byId("compare-empty").textContent = "Reading the files…";
  let c;
  try { c = await labGet(`/api/compare?replica=${kind}${number === "" ? "" : `&file_number=${number}`}`); } catch (error) { if (key === compared) { compared = ""; byId("compare-empty").textContent = error.message; } return; }
  if (key !== compared) return; /* something newer was asked for meanwhile */
  const { source, manifest, stored } = c, missing = ["File", "not found", "corrupted"], same = (h) => h && h !== manifest.sha256 ? "corrupted" : "";
  byId("compare").hidden = false;
  byId("compare-empty").hidden = true;
  byId("compare-file").textContent = c.file;
  facts(byId("compare-source"), [...(source.found ? [["Size", exactly(source.size)], ["Modified", source.modified], ["SHA-256", source.sha256 || "not calculated here for a file this large", same(source.sha256)]] : [missing]), ["L3 says", source.l3.join(", "), "warning"]]);
  facts(byId("compare-manifest"), [["Size", exactly(manifest.size)], ["Modified", manifest.modified], ["SHA-256", manifest.sha256], ["Chunks", `${count(manifest.chunks)} (${manifest.algorithm})`], ["Version", manifest.version],
    ["L3 says", manifest.trust, manifest.trust === "authenticated" ? "healthy" : manifest.trust === "failed" ? "corrupted" : "warning"]]);
  const says = ["L3 says", stored.l3.join(", "), statusStyle(stored.l3[0])];
  facts(byId("compare-stored"), stored.found ? [["Size", exactly(stored.size)], ["Modified", stored.modified],
    ["SHA-256", stored.sha256 || (kind === "s3" ? "calculated by L3 during the check" : s.result ? "not calculated here for a file this large" : "shown after the check"), same(stored.sha256)],
    ["Bucket", stored.bucket], ["Object", stored.key], ["Expected version", stored.expected_version], ["Observed version", stored.observed_version, stored.observed_version !== stored.expected_version ? "corrupted" : ""], says] : [missing, says]);
  view = openContent(byId("content"), c.file, [kind]);
}

/* ---- presentation ---- */

const STEPS = ["Select files", "Create a protected backup", "Prove that it is healthy", "Choose the damage", "Inject it", "Run the traditional check", "Run BackupGuard", "See the evidence"];
function steps() {
  const s = current;
  const at = !s.dataset || ["IDLE", "GENERATING"].includes(s.state) ? 0 : !s.backup || s.state === "BACKING_UP" ? 1 : s.state === "INJECTING" ? 4
    : !s.fault ? s.healthy_check ? 3 : 2 : s.result ? 7 : s.timestamps ? 6 : 5;
  byId("step-list").replaceChildren(...STEPS.map((text, n) => {
    const item = element("li", `${n + 1}. ${text}`, n < at || (at === 7 && n === 7) ? "done" : n === at ? "now" : "");
    if (n === at) item.setAttribute("aria-current", "step");
    return item;
  }));
  const wanted = { 0: ["1"], 1: ["2"], 2: ["4", "3"], 3: ["3"], 4: ["3"], 5: ["4"], 6: ["4"], 7: ["4"] }[at];
  for (const box of document.querySelectorAll("[data-step]")) {
    box.classList.toggle("now", box.dataset.step === wanted[0]);
    box.classList.toggle("later", !wanted.includes(box.dataset.step));
  }
  const l3 = s.result?.l3;
  const card = (name, value, small, style) => { const n = element("div", undefined, "stat"), dd = element("dd", value, style); if (small) dd.append(element("small", small)); n.append(element("dt", name), dd); return n; };
  byId("headline").replaceChildren(
    card("Protected data", s.backup ? amount(s.backup.bytes) : "nothing yet", s.backup && several(s.backup.files, "file")),
    card("Storage", s.replicas.map((k) => REPLICA[k]).join(" + ") || "not chosen", s.bucket),
    card("Bits changed", s.fault ? s.fault.bits_changed ? count(s.fault.bits_changed) : "whole file" : "none", s.fault && (s.fault.time_unchanged && s.fault.size_unchanged ? "size and time unchanged" : s.fault.description)),
    card("Time of the L3 check", l3 ? duration(l3.seconds) : "not run", l3 && `${amount(l3.bytes_read)} read`));
}
function present(on) {
  document.documentElement.classList.toggle("presenting", on);
  if (!on && document.fullscreenElement) document.exitFullscreen();
  history.replaceState(null, "", on ? "#present" : location.pathname + location.search);
  window.dispatchEvent(new Event("resize"));
}
const fullscreen = () => document.documentElement.requestFullscreen?.().catch(() => toast("The browser did not allow full screen", "WARNING"));
byId("present").addEventListener("click", (event) => { event.preventDefault(); present(true); fullscreen(); });
byId("leave").addEventListener("click", () => present(false));
byId("fullscreen").addEventListener("click", () => document.fullscreenElement ? document.exitFullscreen() : fullscreen());
document.addEventListener("fullscreenchange", () => { byId("fullscreen").textContent = document.fullscreenElement ? "Leave full screen" : "Full screen"; });
if (location.hash === "#present") present(true);

/* ---- side panel ---- */

function showProgress(p) {
  progress = p;
  if (current) flow.update(current, p);
  byId("progress-step").textContent = p ? STEP_NAMES[p.step] || p.step : "No step has run yet";
  const share = p?.share === null || !p ? null : Math.floor(100 * p.share);
  byId("progress-share").textContent = !p ? "" : !p.running ? "ended" : share === null ? "running" : `${share}%`;
  byId("progress-bar").style.width = `${share || 0}%`;
  byId("progress-bar").parentElement.setAttribute("aria-valuenow", share || 0);
  if (p) progressFacts(byId("progress-facts"), p); else byId("progress-facts").replaceChildren();
}
const flow = dataFlow(byId("flow"), byId("flow-details"));
liveMonitor.watch(({ last }) => {
  if (!last) return;
  byId("now-cpu").textContent = `${percent(last.app_cpu)} of ${percent(last.system_cpu)}`;
  byId("now-memory").textContent = amount(last.app_memory);
  liveMonitor.draw(byId("chart-cpu"), "Processor", [["app_cpu", "BackupGuard"], ["system_cpu", "Whole computer"]], (v) => `${Math.round(v)}%`, { most: 100, height: 110 });
  liveMonitor.draw(byId("chart-memory"), "Memory of BackupGuard", [["app_memory", "BackupGuard"]], (v) => amount(v), { bytes: true, height: 110 });
});

function addLog(lines) {
  const level = byId("level").value, log = byId("log"), follow = log.scrollTop + log.clientHeight >= log.scrollHeight - 30;
  log.append(...lines.map(([time, name, message]) => {
    const line = element("div", undefined, name);
    line.append(element("time", new Date(time).toLocaleTimeString("en-GB")), element("b", name), message);
    line.hidden = level !== "" && name !== level;
    return line;
  }));
  while (log.childElementCount > MAX_LOG_LINES) log.firstChild.remove();
  if (follow) log.scrollTop = log.scrollHeight; /* unless the reader has scrolled up */
}
byId("level").addEventListener("change", () => {
  for (const line of byId("log").children) line.hidden = byId("level").value !== "" && !line.classList.contains(byId("level").value);
});

/* ---- live connection ---- */

const events = new EventSource("/api/events");
events.addEventListener("state", (event) => show(JSON.parse(event.data)));
events.addEventListener("progress", (event) => showProgress(JSON.parse(event.data)));
events.addEventListener("log", (event) => addLog(JSON.parse(event.data)));
events.addEventListener("clear", () => byId("log").replaceChildren());
events.addEventListener("ended", () => { events.close(); location.reload(); });
events.addEventListener("error", async () => {
  byId("state").textContent = "DISCONNECTED";
  byId("state").className = "badge warning";
  for (const name of ACTIONS) byId(name).disabled = true;
  /* The browser reconnects by itself, unless the session has ended. */
  if (events.readyState === EventSource.CLOSED) await labGet("/api/state").catch(() => null);
});
showFields();
loadLibrary();
