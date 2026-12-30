"use strict";
/* The edge case cards. Every state and result comes from the server. */

(() => {
  const $ = (id) => document.getElementById(id);
  const STYLE = {
    PASSED: "healthy", FAILED: "corrupted", ERROR: "corrupted", CANCELLED: "warning",
    RUNNING: "processing", "NOT IMPLEMENTED": "warning",
  };
  const FINISHED = ["PASSED", "FAILED", "ERROR", "CANCELLED"];
  const cards = new Map();
  let timer = 0;

  function make(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  function facts(list, rows) {
    list.replaceChildren(...rows.filter(([, value]) => value !== null && value !== undefined && value !== "")
      .flatMap(([name, value]) => [make("dt", name), make("dd", String(value))]));
  }
  function problem(text) { $("problem").textContent = text || ""; $("problem").hidden = !text; }
  const time = (value) => value === null || value === undefined ? null : `${value.toFixed(2)} s`;

  async function send(path, body) {
    problem("");
    try { await labPost(path, body); } catch (error) { problem(error.message); }
    refresh();
  }

  /* ---- cards ---- */

  function build(cases) {
    const groups = new Map();
    for (const c of cases) {
      if (!groups.has(c.group)) {
        const list = make("div", undefined, "cases");
        $("groups").append(make("h2", c.group), list);
        groups.set(c.group, list);
      }
      const card = make("article"), top = make("div", undefined, "d-flex align-items-center gap-2");
      const badge = make("span"), list = make("dl", undefined, "lab-facts"), buttons = make("div", undefined, "buttons");
      top.append(make("span", c.id, "mono lab-muted me-auto"));
      if (c.simulated) top.append(make("span", "simulated", "lab-note my-0"));
      top.append(badge);
      const run = make("button", "Run test", "btn btn-sm btn-outline-light");
      const see = make("button", "View evidence", "btn btn-sm btn-outline-secondary");
      run.type = see.type = "button";
      run.setAttribute("aria-label", `Run test ${c.id}`);
      see.setAttribute("aria-label", `View evidence of ${c.id}`);
      run.addEventListener("click", () => send("/api/edge-cases/run", { number: c.number }));
      see.addEventListener("click", () => evidence(c));
      buttons.append(run, see);
      card.append(top, make("h3", c.title), make("p", c.description, "lab-note mt-0"), list, buttons);
      groups.get(c.group).append(card);
      cards.set(c.number, { card, badge, list, run, see });
    }
  }

  function show({ running, busy, cases }) {
    if (!cards.size) build(cases);
    const count = {};
    for (const c of cases) {
      count[c.state] = (count[c.state] || 0) + 1;
      const { card, badge, list, run, see } = cards.get(c.number);
      const exists = c.state !== "NOT IMPLEMENTED";
      card.className = `case ${c.state.replace(" ", "-")}`;
      badge.className = `lab-badge ${STYLE[c.state] || ""}`;
      badge.textContent = c.state;
      facts(list, exists ? [
        ["Expected", c.expected],
        ["Actual", c.actual === null ? "not run yet" : c.actual.join(", ") || "no answer"],
        ["Time", c.seconds === null ? null : `${time(c.seconds)}${c.l3_seconds === null ? "" : ` (L3 check ${time(c.l3_seconds)})`}`],
      ] : []);
      run.hidden = see.hidden = !exists;
      run.disabled = busy;
      see.disabled = c.actual === null;
    }
    const total = cases.length - (count["NOT IMPLEMENTED"] || 0);
    const done = FINISHED.reduce((sum, name) => sum + (count[name] || 0), 0);
    $("cases-bar").style.width = `${100 * done / total}%`;
    $("cases-bar").parentElement.setAttribute("aria-valuenow", Math.round(100 * done / total));
    $("summary").textContent = ["PASSED", "FAILED", "ERROR", "CANCELLED", "RUNNING", "WAITING", "NOT RUN", "NOT IMPLEMENTED"]
      .filter((name) => count[name] || name === "PASSED" || name === "FAILED").map((name) => `${count[name] || 0} ${name}`).join("  ·  ");
    $("run-all").disabled = busy;
    $("cancel").disabled = !running;
    if (busy && !running) problem("The Live Experiment is working; the tests can start when it has ended.");
    else if ($("problem").textContent.startsWith("The Live Experiment")) problem("");
  }

  async function refresh() {
    clearTimeout(timer);
    let pause = 3000;
    try {
      const response = await fetch("/api/edge-cases");
      if (response.status === 401) { location.reload(); return; }
      if (!response.ok) throw new Error(await labProblem(response));
      const state = await response.json();
      show(state);
      if (state.busy) pause = 300;
    } catch {
      problem("The Lab server does not answer.");
    }
    clearTimeout(timer);
    timer = setTimeout(refresh, pause);
  }

  /* ---- evidence ---- */

  async function evidence(c) {
    const path = `/api/edge-cases/${c.number}/evidence`;
    const response = await fetch(path);
    if (!response.ok) { problem(await labProblem(response)); return; }
    const e = await response.json(), d = e.damage, r = e.result;
    $("evidence-title").textContent = `${e.test} ${e.title}: ${e.state}`;
    $("evidence-file").href = `${path}?download=true`;
    const first = d?.changes?.[0];
    const hex = (value) => `0x${value.toString(16).toUpperCase().padStart(2, "0")}`;
    facts($("evidence-truth"), [
      ["Problem", e.problem],
      ["Damage", d ? d.description + (e.simulated ? " (simulated during the check)" : "") : "none: a healthy control"],
      ["File", d && (d.file || "the whole backup")],
      ["Bytes changed", d?.bytes_changed?.toLocaleString("en")],
      ["First changed byte", first && `offset ${first.offset.toLocaleString("en")}: ${hex(first.original)} → ${hex(first.modified)}`],
      ["Size", d && d.size_before !== undefined ? `${d.size_before ?? "none"} → ${d.size_after ?? "none"}` : null],
      ["Damaged chunks", r?.score.damaged_chunks?.join(", ")],
      ["Backup", e.backup && `${e.backup.files} files, ${e.backup.bytes.toLocaleString("en")} bytes, ${e.backup.chunks} chunks`],
      ["Clean L3 control before the damage", e.backup && "passed"],
      ["Seed", d ? d.seed : e.dataset.seed],
    ]);
    const wrong = r ? r.l3.findings.filter((f) => f.status !== "VERIFIED") : [];
    facts($("evidence-l3"), r ? [
      ["Expected", e.expected], ["Reported", r.score.observed.join(", ")],
      ...wrong.map((f) => [f.file || "The whole backup", `${f.status}${f.reason ? `: ${f.reason}` : ""}`]),
      ["Chunks reported as damaged", r.score.reported_chunks?.join(", ")],
      ["Files VERIFIED", r.l3.findings.filter((f) => f.status === "VERIFIED").length],
      ["False alarms", r.score.false_alarms.length],
      ["Exit code", r.l3.exit_code], ["Manifest", r.l3.manifest_trust],
      ...r.baselines.map((b) => [b.method === "timestamp" ? "Timestamp check said" : "Timestamp and size check said", b.verdict]),
    ] : [["Reported", "nothing: the test did not finish"]]);
    $("evidence-log").replaceChildren(...e.log.map((line) => make("div", line)));
    $("evidence").showModal();
  }
  $("evidence-close").addEventListener("click", () => $("evidence").close());

  $("run-all").addEventListener("click", () => send("/api/edge-cases/run", {}));
  $("cancel").addEventListener("click", () => send("/api/edge-cases/cancel"));
  refresh();
})();
