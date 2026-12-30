"use strict";
/* The Live Experiment page. It only shows what the server sends. */

const $ = (id) => document.getElementById(id);
const MIB = 1024 * 1024;
const MAX_LOG_LINES = 2000;
const ACTIONS = ["generate", "backup", "inject", "verify", "cancel", "reset"];
const STATE_STYLE = {
  GENERATING: "processing", BACKING_UP: "processing", INJECTING: "processing", VERIFYING: "processing",
  DATASET_READY: "primary", BACKUP_READY: "healthy", FAULT_INJECTED: "warning",
  COMPLETED: "primary", FAILED: "corrupted", CANCELLED: "warning",
};
let current = null;
let compared = "";
let filesShown = "";
let otherRunning = false;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

/* rows: [name, value, style]; empty values are left out */
function facts(list, rows) {
  list.replaceChildren(...rows.filter(([, value]) => value !== null && value !== undefined && value !== "")
    .flatMap(([name, value, style]) => [element("dt", name), element("dd", String(value), style)]));
}

function size(bytes) {
  if (bytes === null || bytes === undefined) return null;
  const exact = `${bytes.toLocaleString("en")} bytes`;
  return bytes < MIB ? exact : `${(bytes / MIB).toLocaleString("en", { maximumFractionDigits: 1 })} MiB (${exact})`;
}
const seconds = (value) => value === undefined ? null : `${value < 0.1 ? value.toFixed(4) : value.toFixed(2)} s`;

function problem(text) {
  $("problem").textContent = text || "";
  $("problem").hidden = !text;
}

async function run(path, body) {
  problem("");
  try { await labPost(path, body); } catch (error) { problem(error.message); }
}

/* ---- controls ---- */

function showFields() {
  const kind = $("kind").value;
  const custom = $("size").value === "custom" && (kind === "single" || kind === "many");
  for (const box of document.querySelectorAll("[data-for]")) {
    const wanted = box.dataset.for.split(" ");
    box.hidden = !(wanted.includes(kind) || (custom && wanted.includes("custom")));
  }
  for (const box of document.querySelectorAll("[data-fault]")) {
    box.hidden = !box.dataset.fault.split(" ").includes($("fault").value);
  }
  $("position-value").textContent = `${Number($("position").value).toFixed(1)}%`;
}

$("dataset-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const kind = $("kind").value;
  if (kind === "upload") {
    const file = $("upload").files[0];
    if (!file) { problem("Choose a file first"); return; }
    run(`/api/upload?name=${encodeURIComponent(file.name)}`, file);
    return;
  }
  const bytes = $("size").value === "custom" ? $("custom-size").valueAsNumber * 1024 : Number($("size").value) * MIB;
  const sized = kind === "single" || kind === "many";
  const counted = kind === "many" || kind === "mixed";
  run("/api/generate", {
    kind, seed: $("seed").valueAsNumber,
    ...(sized && { size: bytes }), ...(counted && { count: $("count").valueAsNumber }),
  });
});
$("fault-form").addEventListener("submit", (event) => {
  event.preventDefault();
  run("/api/inject", {
    fault: $("fault").value, position: $("position").valueAsNumber, quantity: $("quantity").valueAsNumber,
    file_number: $("file").value === "" ? null : Number($("file").value),
  });
});
for (const name of ["backup", "verify", "cancel", "reset"]) $(name).addEventListener("click", () => run(`/api/${name}`));
for (const id of ["kind", "size", "fault"]) $(id).addEventListener("change", showFields);
$("position").addEventListener("input", showFields);
$("file").addEventListener("change", () => { compared = ""; compare(); });

/* ---- what the server reports ---- */

function show(state) {
  current = state;
  $("state").textContent = state.state;
  $("state").className = `lab-badge ${STATE_STYLE[state.state] || ""}`;
  $("experiment-id").textContent = state.experiment_id ? `experiment ${state.experiment_id}` : "";
  for (const name of ACTIONS) $(name).disabled = !state.allowed.includes(name);
  if (state.message) problem(state.message);
  if (state.running_job) problem(`The ${state.running_job} page is working; the controls work again when it has ended.`);
  else if (otherRunning) problem("");
  otherRunning = Boolean(state.running_job);

  const files = JSON.stringify(state.files);
  if (files !== filesShown) {
    filesShown = files;
    $("file").replaceChildren(new Option("Chosen by the seed", ""), ...state.files.map((f, n) => new Option(f, n)));
  }
  const b = state.backup;
  $("backup-facts").hidden = !b;
  if (b) facts($("backup-facts"), [
    ["Files", b.files.toLocaleString("en")], ["Size", size(b.bytes)],
    ["Chunks", `${b.chunks.toLocaleString("en")} (${b.chunking_algorithms.join(", ")})`],
    ["Manifest", `version ${b.manifest_version}, signature checked`],
    ["Clean L3 control", "passed", "healthy"],
    ["Time to generate", seconds(state.seconds.generate)],
    ["Time to back up", seconds(state.seconds.backup)],
    ["Time for the clean control", seconds(state.seconds.clean_control)],
  ]);
  showVerdicts(state.result);
  showTruth(state.fault);
  showFound(state.result);
  progressView.usage(state.usage);
  chunkMap.update(state);
  bitView.update(state);
  compare();
}

const VERDICT_STYLE = { "no problem found": "healthy", "problem found": "corrupted", "could not check": "warning" };
const COULD_NOT_CHECK = ["UNREACHABLE", "PERMISSION_DENIED", "UNSTABLE_FILE", "NOT_VERIFIED", "INTERRUPTED"];

function statusStyle(status) {
  if (status === "VERIFIED") return "healthy";
  return COULD_NOT_CHECK.includes(status) || status === "UNVERIFIED" ? "warning" : "corrupted";
}

function verdict(id, text, style, rows) {
  const card = $(`verdict-${id}`);
  card.className = `verdict ${style}`;
  card.querySelector(".verdict-text").textContent = text;
  facts(card.querySelector("dl"), rows);
}

function showVerdicts(result) {
  if (!result) {
    for (const id of ["timestamp", "timestamp_and_size", "l3"]) verdict(id, "Not run yet", "", []);
    return;
  }
  for (const b of result.baselines) {
    const missed = b.outcome === "missed";
    verdict(b.method, b.verdict[0].toUpperCase() + b.verdict.slice(1), missed ? "warning" : VERDICT_STYLE[b.verdict], [
      ["Compared with the truth", missed ? "missed the damage" : b.outcome, missed || b.outcome === "false alarm" ? "corrupted" : ""],
      ["Reason", b.problems[0]?.problem], ["Files checked", b.files_checked],
      ["Time", seconds(b.seconds)], ["Contents read", "none"],
    ]);
  }
  const { l3, score } = result;
  const wrong = Object.keys(l3.counts).filter((s) => s !== "VERIFIED");
  verdict("l3", wrong.join(", ") || "VERIFIED", statusStyle(wrong[0] || "VERIFIED"), [
    ["Compared with the truth", score.correct ? "correct" : `wrong: expected ${score.expected}`, score.correct ? "healthy" : "corrupted"],
    ["Outcome", score.outcome],
    ["Damaged chunks found", score.reported_chunks?.length],
    ["False alarms", score.false_alarms],
    ["Time", seconds(l3.seconds)], ["Contents read", size(l3.bytes_read)],
  ]);
}

function showTruth(fault) {
  if (!fault) { $("truth").replaceChildren(element("dt", "Nothing")); return; }
  const first = fault.changes[0];
  const bytes = fault.bytes_changed;
  facts($("truth"), [
    ["Damage", fault.description + (fault.simulated ? " (simulated during the check)" : "")],
    ["File", fault.file || "the whole backup"],
    ["Bytes changed", bytes?.toLocaleString("en")],
    ["First changed byte", first && `offset ${first.offset.toLocaleString("en")}`],
    ["Value", first && `0x${hex(first.original)} → 0x${hex(first.modified)} (bit ${first.bits.join(", ")})`],
    ["Size", fault.size_before === undefined ? null : `${fault.size_before ?? "none"} → ${fault.size_after ?? "none"}`],
    ["Modified time", fault.time_unchanged ? "unchanged" : fault.modified_after && fault.modified_before ? "changed" : null],
    ["Seed", fault.seed],
  ]);
}
const hex = (value) => value.toString(16).toUpperCase().padStart(2, "0");

function showFound(result) {
  if (!result) { $("found").replaceChildren(element("p", "Not checked yet", "lab-muted mb-0")); return; }
  const { problems, problem_count: count, counts } = result.l3;
  const nodes = problems.map((f) => {
    const box = element("div", undefined, "finding");
    box.append(element("span", f.status, `lab-badge ${statusStyle(f.status)} mb-2`));
    const list = element("dl", undefined, "lab-facts");
    facts(list, [
      ["File", f.file || "the whole backup"], ["Reason", f.reason],
      ["Damaged chunk", f.chunk_id && shorten(f.chunk_id)], ["Bytes", f.byte_range && shorten(f.byte_range)],
      ["Last intact", f.last_verified], ["What to do", f.suggested_action],
    ]);
    box.append(list);
    return box;
  });
  if (count > problems.length) nodes.push(element("p", `${count - problems.length} more`, "lab-muted"));
  if (!count) nodes.push(element("p", `${counts.VERIFIED || 0} files VERIFIED, no problem found`, "healthy mb-0"));
  $("found").replaceChildren(...nodes);
}
function shorten(list) {
  const parts = list.split(",");
  return parts.length > 8 ? `${parts.slice(0, 8).join(", ")} and ${parts.length - 8} more` : parts.join(", ");
}

/* The three copies are read by the server on request, once per change. */
async function compare() {
  const ready = current && ["BACKUP_READY", "FAULT_INJECTED", "COMPLETED"].includes(current.state) && current.allowed.length > 0;
  if (!ready) {
    if (!current || !current.backup) {
      $("compare").hidden = true;
      $("compare-file").textContent = "Create a backup to compare its files.";
      compared = "";
    }
    return;
  }
  const number = $("file").value;
  const key = `${current.experiment_id} ${current.state} ${number}`;
  if (key === compared) return;
  compared = key;
  /* Large files take a while: old values must not stand beside a new result. */
  $("compare").hidden = true;
  $("compare-file").textContent = "Reading the files…";
  const response = await fetch(`/api/compare${number === "" ? "" : `?file_number=${number}`}`);
  if (!response.ok) { compared = ""; return; }
  const { file, source, manifest, stored } = await response.json();
  if (key !== compared) return; /* something newer was asked for meanwhile */
  $("compare").hidden = false;
  $("compare-file").textContent = file;
  const checked = current.state === "COMPLETED";
  const missing = [["File", "not found", "corrupted"]];
  const same = (hash) => hash === manifest.sha256 ? "" : "corrupted";
  facts($("compare-source"), source.found ? [
    ["Size", size(source.size)], ["Modified", source.modified], ["SHA-256 now", source.sha256, same(source.sha256)],
    ["L3 says", source.l3.join(", "), "warning"],
  ] : [...missing, ["L3 says", source.l3.join(", "), "warning"]]);
  facts($("compare-manifest"), [
    ["Size", size(manifest.size)], ["Modified", manifest.modified], ["SHA-256 recorded", manifest.sha256],
    ["Chunks", `${manifest.chunks} (${manifest.algorithm})`], ["Version", manifest.version],
    ["L3 says", manifest.trust, manifest.trust === "authenticated" ? "healthy" : manifest.trust === "failed" ? "corrupted" : "warning"],
  ]);
  const says = ["L3 says", stored.l3.join(", "), statusStyle(stored.l3[0])];
  facts($("compare-stored"), stored.found ? [
    ["Size", size(stored.size)], ["Modified", stored.modified],
    [checked ? "SHA-256 now" : "SHA-256", checked ? stored.sha256 : "shown after the check", checked ? same(stored.sha256) : ""], says,
  ] : [...missing, says]);
}

/* ---- log ---- */

function addLog(lines) {
  const level = $("level").value;
  const nodes = lines.map(([time, name, message]) => {
    const line = element("div", undefined, name);
    line.append(element("time", time.slice(11, 23)), element("b", name), message);
    line.hidden = level !== "" && name !== level;
    return line;
  });
  $("log").append(...nodes);
  while ($("log").childElementCount > MAX_LOG_LINES) $("log").firstChild.remove();
  if ($("follow").checked) $("log").scrollTop = $("log").scrollHeight;
}
$("level").addEventListener("change", () => {
  for (const line of $("log").children) line.hidden = $("level").value !== "" && !line.classList.contains($("level").value);
});

/* ---- live connection ---- */

const events = new EventSource("/api/events");
events.addEventListener("state", (event) => show(JSON.parse(event.data)));
events.addEventListener("progress", (event) => progressView.update(JSON.parse(event.data)));
events.addEventListener("log", (event) => addLog(JSON.parse(event.data)));
events.addEventListener("clear", () => $("log").replaceChildren());
events.addEventListener("ended", () => { events.close(); location.reload(); });
events.addEventListener("error", async () => {
  $("state").textContent = "DISCONNECTED";
  $("state").className = "lab-badge warning";
  for (const name of ACTIONS) $(name).disabled = true;
  /* The browser reconnects by itself, unless the session has ended. */
  if (events.readyState === EventSource.CLOSED) {
    const response = await fetch("/api/state").catch(() => null);
    if (response?.status === 401) location.reload();
  }
});
showFields();
