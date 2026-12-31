"use strict";
/* The live data flow. Every colour, byte count and line comes from what the
   running command reports; when nothing runs, nothing moves. */

function dataFlow(box, panel) {
  const W = 146, H = 54;
  const NODES = {
    source: ["Local source", 8, 112], chunker: ["FastCDC chunker", 196, 14], hash: ["Fingerprinting", 384, 14],
    manifest: ["Signed manifest", 572, 14], local: ["Local backup", 384, 112], s3: ["AWS S3 backup", 384, 206],
    verify: ["Verification engine", 640, 158], report: ["Audit report", 834, 158],
  };
  const EDGES = {
    cut: "M154 128 C175 128 175 41 196 41", hash: "M342 41 H384", sign: "M530 41 H572",
    local: "M154 139 H384", s3: "M154 150 C270 150 270 233 384 233",
    "check-local": "M530 139 C590 139 580 176 640 176", "check-s3": "M530 233 C590 233 580 196 640 196",
    trust: "M690 68 V158", original: "M81 166 V286 H713 V212", report: "M786 185 H834",
  };
  const PHASE_NODE = { read: "source", chunk: "chunker", hash: "hash", sign: "manifest", stored: "verify", original: "verify" };
  const nodes = {}, edges = {};
  let chosen = null, model = { nodes: {}, edges: {} };

  const root = charts.svg("svg", { viewBox: "0 0 988 298", role: "group", "aria-label": "Data flow" });
  for (const [id, d] of Object.entries(EDGES)) {
    const line = charts.svg("path", { d, class: "edge", id: `edge-${id}` });
    const fill = charts.svg("path", { d, class: "edge-fill", pathLength: 1, "stroke-dasharray": "0 1" });
    root.append(line, fill);
    const label = charts.svg("text", { class: "edge-text" });
    root.append(label);
    edges[id] = { line, fill, label };
  }
  for (const [id, [title, x, y]] of Object.entries(NODES)) {
    const g = charts.svg("g", { class: "node", tabindex: 0, role: "button", transform: `translate(${x} ${y})` });
    const sub = charts.svg("text", { class: "sub", x: 12, y: 41 });
    g.append(charts.svg("rect", { width: W, height: H, rx: 4 }), charts.svg("circle", { class: "lamp", cx: W - 12, cy: 14, r: 4 }),
      charts.svg("text", { class: "title", x: 12, y: 22 }, title), sub);
    g.addEventListener("click", () => choose(id));
    g.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); choose(id); } });
    root.append(g);
    nodes[id] = { g, sub, title };
  }
  box.classList.add("flow");
  box.replaceChildren(root);

  function choose(id) { chosen = chosen === id ? null : id; paint(); }

  /* state: the snapshot; p: the progress of the running step, or null */
  function update(state, p) { model = work(state, p); paint(); }

  function work(state, p) {
    const n = {}, e = {}, usage = state.usage || {}, b = state.backup, kinds = state.replicas;
    for (const id of Object.keys(NODES)) n[id] = { look: "", sub: "waiting", rows: [] };
    if (state.experiment_id) Object.assign(n.source, { look: "done", sub: b ? amount(b.bytes) : p ? amount(p.total_bytes) : "ready" });
    const running = p?.running && !["generate"].includes(p.step), part = running ? p.phases : {};
    for (const kind of ["local", "s3"]) {
      const suffix = kind === "s3" ? "_s3" : "", backup = usage[`backup${suffix}`];
      if (kinds.length && !kinds.includes(kind)) { n[kind] = { look: "off", sub: "not used", rows: [] }; continue; }
      if (backup) {
        for (const id of ["chunker", "hash", "manifest"]) n[id].look = "done";
        Object.assign(n[kind], { look: "done", sub: "stored" });
        for (const id of ["cut", "hash", "sign", kind]) e[id] = { look: "done" };
        n.hash.sub = b ? several(b.files, "file") : "done";
        n.chunker.sub = b ? several(b.chunks, "chunk") : "done";
        n.manifest.sub = b ? `version ${b.manifest_version}, signed` : "signed";
        n.chunker.rows.push([`Cut for ${REPLICA[kind]}`, exactly(backup.phases?.chunk)]);
        n.hash.rows.push([`Hashed for ${REPLICA[kind]}`, exactly(backup.phases?.hash)]);
        n[kind].rows.push(["Written", exactly(backup.phases?.store)], ["Read back to confirm", exactly(backup.phases?.read_back)], ["Backup took", duration(backup.seconds)],
          ...(kind === "s3" ? cloudRows(backup.cloud) : []));
      }
    }
    if (kinds.includes("s3")) n.s3.rows.unshift(["Bucket", state.bucket]);

    if (running) {
      const kind = p.step.endsWith("_s3") ? "s3" : "local", size = p.total_bytes, checking = /verify|control/.test(p.step);
      const node = p.phase === "store" || p.phase === "read_back" ? kind : PHASE_NODE[p.phase];
      const share = (done, all) => all ? Math.min(1, done / all) : 0;
      if (checking) {
        const half = size / 2;
        n.verify = { look: "active", sub: p.phase === "original" ? "reading originals" : `reading ${kind === "s3" ? "S3" : "local"}`, rows: [] };
        n.report = { look: "", sub: "waiting", rows: [] };
        e.trust = { look: "done" };
        e[`check-${kind}`] = { look: p.phase === "stored" ? "active" : part.stored ? "done" : "", share: share(part.stored || 0, half) };
        e.original = { look: p.phase === "original" ? "active" : "", share: share(part.original || 0, half) };
        const edge = p.phase === "original" ? e.original : e[`check-${kind}`];
        edge.text = speed(p.bytes_per_second);
        n.verify.rows = [["Step", STEP_NAMES[p.step] || p.step], ["Backup copies read", exactly(part.stored || 0)], ["Originals read", exactly(part.original || 0)], ["Speed", speed(p.bytes_per_second)],
          ["Files finished", `${count(p.done_files)} of ${count(p.total_files)}`], ...(kind === "s3" ? cloudRows(p.cloud) : [])];
      } else {
        for (const [id, phase, edge] of [["chunker", "chunk", "cut"], ["hash", "hash", "hash"], [kind, "store", kind]]) {
          const done = part[phase] || 0;
          n[id].look = done >= size && size ? "done" : done ? "active" : "";
          n[id].sub = done ? `${amount(done)} of ${amount(size)}` : "waiting";
          e[edge] = { look: done >= size && size ? "done" : done ? "active" : "", share: share(done, size) };
        }
        e.sign = { look: p.phase === "sign" ? "active" : "" };
        if (p.phase === "sign") n.manifest = { ...n.manifest, look: "active", sub: "signing" };
        if (node) n[node].look = "active";
        e[kind].text = kind === "s3" && p.cloud.uploaded ? `${amount(p.cloud.uploaded)} sent` : part.store ? speed(p.bytes_per_second) : "";
        n[kind].rows = [["Written", exactly(part.store || 0)], ["Read back to confirm", exactly(part.read_back || 0)], ["Speed", speed(p.bytes_per_second)], ...(kind === "s3" ? cloudRows(p.cloud) : [])];
      }
    }

    const r = state.result;
    if (r && !running) {
      for (const one of r.replicas) {
        const bad = !one.healthy, about = Object.keys(one.l3.counts).filter((s) => s !== "VERIFIED").join(", ");
        if (bad) n[one.kind] = { ...n[one.kind], look: "failed", sub: about || "not healthy" };
        e[`check-${one.kind}`] = { look: bad ? "failed" : "done" };
        n.verify.rows.push([REPLICA[one.kind], about || "VERIFIED", bad ? "corrupted" : "healthy"], ["Bytes read", exactly(one.l3.bytes_read)], ["Took", duration(one.l3.seconds)],
          ...(one.kind === "s3" ? cloudRows(one.l3.cloud || {}) : []));
        n.report.rows.push([`Exit code, ${REPLICA[one.kind]}`, one.l3.exit_code], ["Findings with a problem", one.l3.problem_count], ["Manifest", one.l3.manifest_trust]);
        if (one.l3.manifest_trust === "failed") { n.manifest.look = "failed"; n.manifest.sub = "not trusted"; }
      }
      e.trust = { look: n.manifest.look === "failed" ? "failed" : "done" };
      e.original = { look: "done" };
      e.report = { look: "done" };
      Object.assign(n.verify, { look: "done", sub: "check finished" });
      Object.assign(n.report, { look: r.healthy ? "done" : "failed", sub: r.healthy ? "healthy" : "problem found" });
    }
    if (state.state === "FAILED" && p) {
      const kind = p.step.endsWith("_s3") ? "s3" : "local";
      n[/verify|control/.test(p.step) ? "verify" : p.step === "generate" ? "source" : kind].look = "failed";
    }
    n.source.rows.push(["Dataset", state.dataset?.name || state.dataset?.kind], ["Files", b && count(b.files)], ["Size", b && exactly(b.bytes)],
      ["Used as", state.dataset?.copied === false ? "your own files, read only" : state.experiment_id ? "a copy made for this experiment" : null]);
    n.chunker.rows.unshift(["Algorithm", b?.chunking_algorithms.join(", ")], ["Chunks", b && count(b.chunks)], ["Average chunk", b?.chunks ? amount(b.bytes / b.chunks) : null]);
    n.hash.rows.unshift(["Hash", "SHA-256 of each file and each chunk"], ["Files", b && count(b.files)]);
    n.manifest.rows.unshift(["Version", b?.manifest_version], ["Signature", b ? "HMAC-SHA-256, checked" : null], ["Size", exactly(b?.manifest_bytes)]);
    return { nodes: n, edges: e };
  }

  function cloudRows(cloud) {
    const requests = Object.values(cloud?.requests || {}).reduce((a, x) => a + x, 0);
    return cloud ? [["Uploaded", exactly(cloud.uploaded)], ["Downloaded", exactly(cloud.downloaded)], ["Requests", requests ? `${count(requests)} (${Object.entries(cloud.requests).map(([k, v]) => `${k} ${count(v)}`).join(", ")})` : null], ["Retries", cloud.retries || null]] : [];
  }

  function paint() {
    for (const [id, { g, sub, title }] of Object.entries(nodes)) {
      const n = model.nodes[id] || { look: "", sub: "waiting", rows: [] };
      g.setAttribute("class", `node ${n.look} ${chosen === id ? "chosen" : ""}`);
      sub.textContent = n.sub.length > 20 ? `${n.sub.slice(0, 19)}…` : n.sub;
      g.setAttribute("aria-label", `${title}: ${n.sub}`);
      g.setAttribute("aria-pressed", chosen === id);
    }
    for (const [id, { line, fill, label }] of Object.entries(edges)) {
      const e = model.edges[id] || { look: "" };
      line.setAttribute("class", `edge ${e.look}`);
      const share = e.look === "active" ? e.share || 0 : 0;
      fill.setAttribute("stroke-dasharray", `${share} 1`);
      fill.setAttribute("visibility", share ? "visible" : "hidden");
      label.textContent = e.look === "active" ? e.text || "" : "";
      if (label.textContent && line.getTotalLength) {
        const at = line.getPointAtLength(line.getTotalLength() / 2);
        label.setAttribute("x", at.x);
        label.setAttribute("y", at.y - 7);
      }
    }
    panel.hidden = !chosen;
    if (chosen) {
      const n = model.nodes[chosen], list = element("dl", undefined, "facts");
      const rows = n.rows.filter(([, value]) => value !== null && value !== undefined && value !== "");
      facts(list, rows);
      panel.replaceChildren(element("h3", `${nodes[chosen].title}: ${n.sub}`), rows.length ? list : element("p", "It has not been used in this experiment yet.", "muted small"));
    }
  }
  paint();
  return { update };
}

const STEP_NAMES = {
  generate: "Preparing the files", backup: "Backing up", clean_control: "Clean L3 control", second_backup: "Second backup", second_control: "Clean control of the second backup",
  verify: "L3 check", backup_s3: "Backing up to S3", clean_control_s3: "Clean L3 control from S3", second_backup_s3: "Second backup to S3", second_control_s3: "Clean control of the second backup from S3",
  verify_s3: "L3 check from S3", "backup local": "Backing up locally", "backup s3": "Backing up to S3", "verify local": "Checking the local backup", "verify s3": "Checking the S3 backup",
};

/* The figures of a running step, for the side panel and the dataset pages. */
function progressFacts(list, p) {
  const unknown = "not known yet";
  cells(list, [
    ["Data", `${amount(p.done_bytes)} of ${amount(p.total_bytes)}`],
    ["Left to read", p.running ? amount(p.total_bytes - p.done_bytes) : null],
    ["Files done", p.step === "generate" ? null : `${count(p.done_files)} of ${count(p.total_files)}`],
    ["Speed", speed(p.bytes_per_second) || unknown],
    [p.running ? "Time so far" : "Time taken", duration(p.elapsed)],
    ["Time left (estimate)", p.running ? duration(p.remaining) || unknown : null],
    ["Processor of this step", p.running && p.step !== "generate" ? percent(p.cpu_percent) || unknown : null],
    ["Memory of this step", p.memory && p.running ? amount(p.memory) : null],
    ["Highest memory", p.peak_memory ? amount(p.peak_memory) : null],
    ["Uploaded to S3", p.cloud.uploaded ? amount(p.cloud.uploaded) : null],
    ["Downloaded from S3", p.cloud.downloaded ? amount(p.cloud.downloaded) : null],
  ]);
}
