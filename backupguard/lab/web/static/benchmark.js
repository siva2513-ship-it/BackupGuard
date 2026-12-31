"use strict";
/* The benchmark page. An undefined figure is shown as such, never as 0. */

(() => {
  const $ = byId;
  const METHODS = { timestamp: "Timestamp only", timestamp_and_size: "Timestamp and size", l3: "BackupGuard L3" };
  const names = Object.keys(METHODS);
  const share = (value) => value === null ? "undefined" : `${(100 * value).toFixed(1)}%`;
  const short = (value) => value === null ? "undefined" : value < 0.1 ? `${(1000 * value).toFixed(1)} ms` : `${value.toFixed(2)} s`;
  const PLACE = { local: "local storage", mock: "a mocked S3 on this computer (its times say nothing about AWS)", s3: "real AWS S3" };
  let drawn = "";

  function show({ busy, report }) {
    const running = Boolean(report && report.running);
    $("run").disabled = busy;
    $("cancel").disabled = !running;
    for (const id of ["export-json", "export-csv"]) $(id).classList.toggle("disabled", !report || !report.finished_trials);
    if (!report) { $("status").textContent = busy ? "Another page of the Lab is working." : "Not run yet."; return; }
    const done = report.finished_trials + report.failed_trials.length, planned = report.plan.trials;
    $("bar").style.width = `${100 * done / planned}%`;
    $("bar").parentElement.setAttribute("aria-valuenow", Math.round(100 * done / planned));
    $("status").textContent = `${done} of ${planned} trials${running ? "" : report.cancelled ? ", cancelled" : ", finished"}`
      + (report.failed_trials.length ? `; ${report.failed_trials.length} broke and are in no figure` : "");
    const key = JSON.stringify(report);
    if (key !== drawn) { drawn = key; results(report); }
  }

  function results(report) {
    $("results").hidden = !report.finished_trials;
    if (!report.finished_trials) return;
    const m = report.methods;
    $("scope").textContent = `${m.l3.trials} trials: ${m.l3.damaged} damaged backups and ${m.l3.healthy} healthy ones. All methods checked the same files. Stored in ${PLACE[report.plan.storage]}.`
      + (report.complete ? "" : " Not complete.");
    const chart = (id, make, largest) => bars($(id), names.map((n) => ({ name: METHODS[n], ...make(m[n]) })), largest);
    chart("chart-detection", (s) => ({
      value: s.detection_rate, text: share(s.detection_rate),
      note: s.detection_interval && `${s.true_positives} of ${s.damaged}; 95% interval ${share(s.detection_interval[0])} to ${share(s.detection_interval[1])}`,
    }), 1);
    chart("chart-time", (s) => ({ value: s.median_seconds, text: short(s.median_seconds), note: `95% took up to ${short(s.p95_seconds)}` }));
    const c = report.costs;
    bars($("chart-network"), [["Uploaded by the backup", c.uploaded], ["Downloaded by the L3 check", c.downloaded], ["Size of the files", c.source_bytes]]
      .map(([name, value], n) => ({ name, value, text: value ? amount(Math.round(value)) : "none", ...(n === 2 && { color: "#6E7681" }) })));
    chart("chart-read", (s) => ({ value: s.bytes_read / s.trials, text: s.bytes_read ? amount(Math.round(s.bytes_read / s.trials)) : "none" }));

    const rows = [
      ["Damage found (true positives)", (s) => s.true_positives], ["Damage missed (false negatives)", (s) => s.false_negatives],
      ["Healthy, said healthy (true negatives)", (s) => s.true_negatives], ["Healthy, false alarm (false positives)", (s) => s.false_positives],
      ["Inconclusive", (s) => s.inconclusive], ["Detection rate", (s) => share(s.detection_rate)],
      ["Precision", (s) => share(s.precision)], ["Recall", (s) => share(s.recall)], ["F1 score", (s) => s.f1 === null ? "undefined" : s.f1.toFixed(3)],
      ["Exact status named", (s) => s.classification_accuracy === null ? "does not name it" : share(s.classification_accuracy)],
      ["Median time", (s) => short(s.median_seconds)], ["95th percentile of time", (s) => short(s.p95_seconds)],
      ["Highest memory", (s) => s.peak_memory === null ? "not measured" : amount(s.peak_memory)],
      ["Data read in all trials", (s) => amount(s.bytes_read)], ["Average speed", (s) => speed(s.bytes_per_second) || "undefined"],
      ["Average processor use (100% is one core)", (s) => s === m.l3 && c.cpu_percent !== null ? percent(c.cpu_percent) : "not measured"],
      ["Added to the backup: signed manifest", (s) => s === m.l3 ? `${amount(Math.round(c.manifest_bytes))} (${(100 * c.manifest_share).toFixed(2)}%)` : "none"],
      ["Average time of a backup", (s) => s === m.l3 ? short(c.backup_seconds) : "not part of it"],
    ];
    table($("figures"), rows.map(([name, value]) => [name, ...names.map((n) => String(value(m[n])))]));
    table($("faults"), report.by_fault.map((r) => [r.class ? `${r.class} ${r.description}` : r.description,
      ...names.map((n) => `${r.detected[n]} of ${r.trials}`)]));
    matrix(report.confusion);
    const e = report.environment, p = report.plan;
    facts($("environment"), [
      ["Seed", p.seed], ["Storage", PLACE[p.storage]], ["Damage", p.mix === "all" ? "classes F1 to F10" : "silent damage only"],
      ["Files", p.dataset === "mixed" ? "6 files, 0 bytes to 5 MiB" : "one file of 100 MiB"], ["Started", report.started], ["Ended", report.finished],
      ["Version of the program", e.git_commit && `${e.git_commit.slice(0, 12)}${e.uncommitted_changes ? " with uncommitted changes" : ""}`],
      ["Python", e.python], ["System", `${e.system}, ${e.processors} processors`],
      ["Packages", Object.entries(e.packages).map(([n, v]) => `${n} ${v || "missing"}`).join(", ")],
    ]);
  }

  /* Darker means more trials; a wrong status is also outlined and marked. */
  function matrix(cells) {
    const columns = [...new Set(cells.flatMap((c) => [c.expected, c.reported]))].sort();
    const expected = [...new Set(cells.map((c) => c.expected))].sort();
    const most = Math.max(...cells.map((c) => c.trials));
    const head = element("tr");
    head.append(element("th", "Expected"), ...columns.map((name) => { const th = element("th", name); th.scope = "col"; return th; }));
    $("matrix-head").replaceChildren(head);
    table($("matrix"), expected.map((row) => [row, ...columns.map((column) => {
      const count = cells.find((c) => c.expected === row && c.reported === column)?.trials || 0;
      const cell = element("td", count ? `${count}${row === column ? "" : " wrong"}` : "0", count ? row === column ? "" : "wrong" : "muted");
      if (count) cell.style.backgroundColor = `rgb(56 139 253 / ${(0.2 + 0.4 * count / most).toFixed(2)})`;
      return cell;
    })]));
  }

  $("form").addEventListener("submit", (event) => {
    event.preventDefault();
    send("/api/benchmark/run", {
      trials: Number($("trials").value), mix: $("mix").value, dataset: $("dataset").value, seed: $("seed").valueAsNumber, storage: $("storage").value,
    });
  });
  $("cancel").addEventListener("click", () => send("/api/benchmark/cancel"));
  const send = poll("/api/benchmark", show);

  /* ---- scaling ---- */

  const NAMES = { local: "Local storage", mock: "Mocked S3", s3: "AWS S3" };
  let sweepsDrawn = "";
  function sweeps(r) {
    $("sweep-run").disabled = r.busy;
    $("sweep-cancel").disabled = !r.running;
    const c = r.current;
    $("sweep-status").textContent = !c ? "" : c.state === "RUNNING" ? `${c.points.length} of ${c.planned} points measured${r.progress ? `, ${(STEP_NAMES[r.progress.step] || r.progress.step).toLowerCase()}` : ""}` : c.message || `finished ${when(c.finished)}`;
    const all = { ...r.results, ...(c?.points.length && { [c.kind]: c }) }, key = JSON.stringify(all);
    for (const id of ["sweep-json", "sweep-csv"]) $(id).classList.toggle("disabled", !Object.keys(r.results).length);
    if (key !== sweepsDrawn) { sweepsDrawn = key; drawSweeps(all); }
  }
  let latest = {};
  function drawSweeps(all) {
    latest = all;
    for (const box of document.querySelectorAll("[data-sweep]")) box.hidden = !all[box.dataset.sweep];
    const plot = (id, points, series, options) => charts.lines($(id), series.map(([name, key, only]) => ({ name, points: (only ? points.filter((p) => p.storage === only) : points).map((p) => [p.value, p[key]]) })), { dots: true, height: 200, from: 0, ...options });
    const time = { format: (v) => `${Number(v.toFixed(2))} s` }, mib = { formatX: (v) => `${count(v)} MiB` }, kib = { formatX: (v) => `${count(v)} KiB` }, bytes = { format: (v) => amount(v), bytes: true };
    if (all.size) {
      plot("size-time", all.size.points, [["Backup", "backup_seconds"], ["L3 check", "verify_seconds"]], { ...time, ...mib });
      plot("size-memory", all.size.points, [["L3 check", "verify_memory"]], { ...bytes, ...mib });
    }
    if (all.count) plot("count-time", all.count.points, [["Backup", "backup_seconds"], ["L3 check", "verify_seconds"]], { ...time, formatX: (v) => count(v) });
    if (all.storage) {
      const s3 = all.storage.storage, points = all.storage.points, pairs = points.filter((p) => points.some((q) => q.value === p.value && q.storage !== p.storage));
      for (const [id, key] of [["storage-backup", "backup_seconds"], ["storage-verify", "verify_seconds"]]) if (pairs.length) plot(id, pairs, [[NAMES.local, key, "local"], [NAMES[s3], key, s3]], { ...time, ...mib });
    }
    if (all.chunks) {
      plot("chunk-time", all.chunks.points, [["Fingerprinting", "seconds"]], { ...time, ...kib });
      plot("chunk-manifest", all.chunks.points, [["Chunk list", "manifest_bytes"]], { ...bytes, ...kib });
    }
  }
  window.addEventListener("resize", () => drawSweeps(latest));
  $("sweep-kind").addEventListener("change", () => { $("sweep-storage-box").hidden = $("sweep-kind").value !== "storage"; });
  $("sweep").addEventListener("submit", (event) => {
    event.preventDefault();
    const kind = $("sweep-kind").value;
    measure("/api/scaling/run", { kind, storage: kind === "storage" ? $("sweep-storage").value : "local" });
  });
  $("sweep-cancel").addEventListener("click", () => measure("/api/scaling/cancel"));
  const measure = poll("/api/scaling", sweeps);
})();
