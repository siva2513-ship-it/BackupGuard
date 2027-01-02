"use strict";
/* The list of datasets and the file explorer. */

(() => {
  const ROW = 28;
  const KINDS = { folder: "Folder on this computer", files: "Files on this computer", upload: "Uploaded copy", generated: "Generated test data" };
  let datasets = [], chosen = null, files = [], shown = [], folder = "", sort = ["name", 1], picked = new Set(), last = null, opened = new Set([""]);

  /* ---- adding ---- */

  const toggle = (id, others) => { const box = byId(id); box.hidden = !box.hidden; for (const o of others) byId(o).hidden = true; };
  byId("open-upload").addEventListener("click", () => toggle("add-upload", ["add-synthetic"]));
  byId("open-synthetic").addEventListener("click", () => toggle("add-synthetic", ["add-upload"]));
  for (const kind of ["folder", "files"]) byId(`pick-${kind}`).addEventListener("click", async (event) => {
    const b = event.currentTarget, text = b.textContent;
    b.disabled = true;
    b.textContent = "Choose in the window that opened";
    const answer = await attempt(() => labPost("/api/library/pick", { kind }));
    b.disabled = false;
    b.textContent = text;
    if (answer?.dataset) load(answer.dataset);
  });
  const synthetic = () => { for (const box of document.querySelectorAll("[data-s]")) box.hidden = !box.dataset.s.split(" ").includes(byId("s-kind").value); };
  byId("s-kind").addEventListener("change", synthetic);
  synthetic();
  const job = libraryJob((c) => load(c.action === "generate" ? c.dataset : null));
  byId("add-synthetic").addEventListener("submit", (event) => {
    event.preventDefault();
    const kind = byId("s-kind").value;
    job("/api/library/generate", { kind, seed: byId("s-seed").valueAsNumber, name: byId("s-name").value,
      ...((kind === "single" || kind === "many") && { size: Math.round(byId("s-size").valueAsNumber * MIB) }), ...((kind === "many" || kind === "mixed") && { count: byId("s-count").valueAsNumber }) });
  });

  /* ---- the list ---- */

  async function load(select) {
    const answer = await attempt(() => labGet("/api/library"));
    if (!answer) return;
    datasets = answer.datasets;
    if (select) chosen = select;
    if (!datasets.some((d) => d.id === chosen)) chosen = datasets[0]?.id || null;
    drawList();
    if (chosen) await openDataset(chosen); else byId("explorer").hidden = true;
  }
  function drawList() {
    if (!datasets.length) { byId("list").replaceChildren(empty("No datasets yet", "Choose a folder or files on this computer, upload a copy, or generate test data. Your originals are only read, never changed.")); return; }
    const t = element("table"), head = element("thead"), row = element("tr"), body = element("tbody");
    row.append(...["Name", "Where", "Files", "Size", "Backups", "", ].map((x, n) => { const th = element("th", x, n === 2 || n === 3 ? "num" : ""); th.scope = "col"; return th; }));
    head.append(row);
    table(body, datasets.map((d) => {
      const name = button(d.name, "quiet sm", () => { chosen = d.id; drawList(); openDataset(d.id, true); });
      name.setAttribute("aria-pressed", d.id === chosen);
      const where = element("span", d.folder || KINDS[d.kind], "muted small wrap-any"), backups = element("span", undefined, "row"), tools = element("span", undefined, "row");
      if (!d.available) where.append(element("span", " not there now", "warning"));
      if (d.problem) backups.append(element("span", d.problem, "corrupted small"));
      else if (!d.replicas.length) backups.append(element("span", "none", "muted"));
      for (const r of d.replicas) backups.append(badge(r.health, `${r.kind === "s3" ? "S3" : "Local"}: ${HEALTH[r.health]}`));
      const back = element("a", "Back up", "btn sm"), lab = element("a", "Use in the Lab", "btn sm");
      back.href = `/backups?dataset=${d.id}`;
      lab.href = `/lab?dataset=${d.id}`;
      const remove = button("Remove", "sm quiet", async () => {
        const text = d.kind === "upload" || d.kind === "generated" ? "The copy that BackupGuard made is deleted." : "It leaves the list. The files on your computer stay as they are.";
        if (await ask({ title: `Remove ${d.name}?`, body: element("p", text), agree: "Remove", style: "danger" }) && await attempt(() => labPost(`/api/library/${d.id}/remove`))) load();
      });
      remove.disabled = d.replicas.length > 0;
      if (remove.disabled) remove.title = "It has backups, and BackupGuard never deletes backups";
      tools.append(back, lab, remove);
      return [name, where, element("td", count(d.files), "num"), element("td", amount(d.bytes), "num"), backups, tools];
    }));
    [...body.children].forEach((r, n) => r.classList.toggle("on", datasets[n].id === chosen));
    t.append(head, body);
    byId("list").replaceChildren(t);
  }

  /* ---- the files ---- */

  const typeOf = (name) => { const last = name.split("/").at(-1), at = last.lastIndexOf("."); return at > 0 ? last.slice(at + 1).toLowerCase() : "none"; };
  const COLUMNS = [["name", "Name", "minmax(14rem, 1fr)"], ["type", "Type", "4.5rem"], ["size", "Size", "6.5rem"], ["modified", "Modified", "10.5rem"], ["chunks", "Chunks", "4.8rem"], ["version", "Backup", "5rem"], ["local", "Local copy", "8.5rem"], ["s3", "AWS copy", "8.5rem"], ["checked", "Last check", "10.5rem"], ["integrity", "Integrity", "8.5rem"]];
  const grid = COLUMNS.map(([, , w]) => w).join(" ");
  const worstOf = (f) => {
    const all = [f.local, f.s3].filter((s) => s && s !== "NO_COPY");
    if (!all.length) return "NO_BACKUP";
    return all.find((s) => s !== "VERIFIED" && s !== "NOT_CHECKED") || (all.includes("NOT_CHECKED") ? "NOT_CHECKED" : "VERIFIED");
  };
  const STATUS = { NO_BACKUP: "No backup", NOT_CHECKED: "Not checked", NO_COPY: "None" };

  async function openDataset(id, scroll) {
    const answer = await attempt(() => labGet(`/api/library/${id}/files`));
    if (!answer || id !== chosen) return;
    const by = Object.fromEntries(answer.replicas.map((r) => [r.kind, r]));
    files = answer.files.map((f) => ({ ...f, type: typeOf(f.name), version: answer.replicas.length ? Math.max(...answer.replicas.map((r) => r.version)) : null,
      integrity: worstOf(f), checked: answer.replicas.map((r) => r.last_audit?.started).filter(Boolean).sort().at(-1) || null, has: by }));
    folder = "";
    picked = new Set();
    opened = new Set([""]);
    byId("explorer").hidden = false;
    byId("explorer-name").textContent = datasets.find((d) => d.id === id).name;
    const fill = (box, first, values) => box.replaceChildren(new Option(first, ""), ...[...new Set(values)].sort().map((v) => new Option(STATUS[v] || v, v)));
    fill(byId("type"), "Any type", files.map((f) => f.type));
    fill(byId("status"), "Any integrity", files.map((f) => f.integrity));
    drawTree();
    filter();
    if (scroll) byId("explorer").scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function drawTree() {
    const folders = new Map([["", 0]]);
    for (const f of files) {
      const parts = f.name.split("/").slice(0, -1);
      folders.set("", folders.get("") + 1);
      for (let n = 1; n <= parts.length; n++) { const path = parts.slice(0, n).join("/"); folders.set(path, (folders.get(path) || 0) + 1); }
    }
    const paths = [...folders.keys()].sort((a, b) => a.localeCompare(b)), children = (path) => paths.some((p) => p && p !== path && (path ? p.startsWith(`${path}/`) : true));
    const visible = paths.filter((p) => !p || p.split("/").slice(0, -1).every((_, n, all) => opened.has(all.slice(0, n + 1).join("/"))));
    byId("tree").replaceChildren(...visible.slice(0, 2000).map((path) => {
      const b = element("button"), depth = path ? path.split("/").length : 0;
      b.type = "button";
      b.style.paddingLeft = `${0.5 + depth * 0.9}rem`;
      b.setAttribute("aria-current", path === folder);
      const has = path && children(path);
      if (has) b.setAttribute("aria-expanded", opened.has(path));
      b.append(icon(has ? opened.has(path) ? "down" : "right" : "folder"), path ? path.split("/").at(-1) : "All files", element("span", ` ${count(folders.get(path))}`, "muted small"));
      b.addEventListener("click", () => { if (has && path === folder || has && !opened.has(path)) { if (opened.has(path)) opened.delete(path); else opened.add(path); } folder = path; drawTree(); filter(); });
      return b;
    }));
  }

  const list = byId("files-list"), head = element("div", undefined, "vhead"), space = element("div");
  head.style.gridTemplateColumns = grid;
  space.style.position = "relative";
  list.append(head, space);
  head.setAttribute("role", "row");
  function drawHead() {
    head.replaceChildren(...COLUMNS.map(([key, title]) => {
      const b = element("button", title + (sort[0] === key ? sort[1] > 0 ? " ↑" : " ↓" : ""));
      b.type = "button";
      b.setAttribute("role", "columnheader");
      b.setAttribute("aria-sort", sort[0] === key ? sort[1] > 0 ? "ascending" : "descending" : "none");
      b.addEventListener("click", () => { sort = [key, sort[0] === key ? -sort[1] : 1]; filter(); });
      return b;
    }));
  }

  function filter() {
    const text = byId("search").value.toLowerCase(), type = byId("type").value, status = byId("status").value;
    shown = files.filter((f) => (!folder || f.name.startsWith(`${folder}/`)) && (!text || f.name.toLowerCase().includes(text)) && (!type || f.type === type) && (!status || f.integrity === status));
    const [key, way] = sort;
    shown.sort((a, b) => way * (typeof a[key] === "number" && typeof b[key] === "number" ? a[key] - b[key] : String(a[key] ?? "").localeCompare(String(b[key] ?? ""))));
    drawHead();
    list.scrollTop = 0;
    drawRows();
  }
  /* Only the visible rows exist, so 200,000 files stay fast. */
  function drawRows() {
    space.style.height = `${shown.length * ROW}px`;
    const first = Math.max(0, Math.floor(list.scrollTop / ROW) - 5), end = Math.min(shown.length, first + Math.ceil(list.clientHeight / ROW) + 12);
    space.replaceChildren(...shown.slice(first, end).map((f, n) => {
      const row = element("div", undefined, `vrow ${picked.has(f.name) ? "on" : ""}`), at = first + n;
      row.style.top = `${at * ROW}px`;
      row.style.gridTemplateColumns = grid;
      row.setAttribute("role", "row");
      row.setAttribute("aria-selected", picked.has(f.name));
      const status = (s) => element("span", s === undefined ? "None" : STATUS[s] || s, statusStyle(s || "NO_COPY") || "muted");
      const name = element("span", folder ? f.name.slice(folder.length + 1) : f.name);
      name.title = f.name;
      row.append(name, element("span", f.type, "muted"), element("span", amount(f.size), "mono"), element("span", when(f.modified), "muted small"), element("span", f.chunks === null ? "" : count(f.chunks), "mono"),
        element("span", f.version ? `v${f.version}` : "", "mono"), status(f.local), status(f.s3), element("span", f.checked && f.integrity !== "NOT_CHECKED" ? when(f.checked) : "", "muted small"), f.present ? status(f.integrity) : element("span", "Original gone", "warning"));
      row.addEventListener("click", (event) => choose(at, event));
      return row;
    }));
    const size = shown.filter((f) => picked.has(f.name)).reduce((a, f) => a + f.size, 0);
    byId("shown").textContent = `${several(shown.length, "file")}${picked.size > 1 ? `, ${count(picked.size)} selected (${amount(size)})` : ""}`;
    byId("preview-selected").disabled = picked.size === 0;
    byId("preview-selected").textContent = picked.size > 1 ? "Compare selected" : "Inspect";
  }
  function choose(at, event) {
    const name = shown[at].name;
    if (event.shiftKey && last !== null) for (let n = Math.min(at, last); n <= Math.max(at, last); n++) picked.add(shown[n].name);
    else if (event.ctrlKey || event.metaKey) { if (!picked.delete(name)) picked.add(name); }
    else { picked = new Set([name]); inspect(name); }
    last = at;
    drawRows();
  }
  list.addEventListener("scroll", drawRows);
  list.addEventListener("keydown", (event) => {
    if (event.target !== list || !shown.length) return;
    const step = { ArrowDown: 1, ArrowUp: -1, PageDown: 15, PageUp: -15 }[event.key];
    if (step) {
      last = last === null ? 0 : Math.max(0, Math.min(shown.length - 1, last + step));
      picked = new Set([shown[last].name]);
      if (last * ROW < list.scrollTop) list.scrollTop = last * ROW; else if ((last + 3) * ROW > list.scrollTop + list.clientHeight) list.scrollTop = (last + 3) * ROW - list.clientHeight;
      drawRows();
    } else if (event.key === "Enter" && last !== null) inspect(shown[last].name);
    else if (event.key === "a" && event.ctrlKey) { picked = new Set(shown.map((f) => f.name)); drawRows(); }
    else return;
    event.preventDefault();
  });
  for (const id of ["search", "type", "status"]) byId(id).addEventListener("input", filter);
  byId("preview-selected").addEventListener("click", () => {
    const names = shown.filter((f) => picked.has(f.name)).map((f) => f.name);
    if (names.length === 1) { inspect(names[0]); return; }
    const t = element("table"), body = element("tbody");
    table(body, names.slice(0, 200).map((n) => { const f = files.find((x) => x.name === n); return [button(n, "quiet sm", () => inspect(n)), amount(f.size), element("span", STATUS[f.integrity] || f.integrity, statusStyle(f.integrity))]; }));
    t.append(body);
    drawer(`${several(names.length, "file")} selected`, [facts(element("dl", undefined, "facts"), [["Together", exactly(names.reduce((a, n) => a + files.find((x) => x.name === n).size, 0))], ["Shown", names.length > 200 ? "the first 200" : null]]), t]);
  });

  /* ---- one file ---- */

  async function inspect(name) {
    const dataset = chosen, f = files.find((x) => x.name === name), d = await attempt(() => labGet(`/api/library/${dataset}/file?name=${encodeURIComponent(name)}`));
    if (!d) return;
    const holder = element("div"), parts = [holder], findings = d.replicas.flatMap((r) => { const newest = r.history[0]?.audit; return r.history.filter((h) => h.audit === newest); });
    parts.push(facts(element("dl", undefined, "facts"), [["Path", name], ["Size", exactly(f.size)], ["Modified", when(f.modified)], ["Integrity", STATUS[f.integrity] || f.integrity, statusStyle(f.integrity)]]));
    for (const r of d.replicas) {
      const copy = button("Copy", "sm", () => copyText(r.sha256)), sha = element("span"), dist = element("div");
      sha.append(r.sha256, " ", copy);
      parts.push(element("h3", REPLICA[r.kind]), facts(element("dl", undefined, "facts"), [
        ["SHA-256", sha], ["Chunks", `${count(r.chunks.length)} (${r.algorithm})`], ["Signed manifest", `version ${r.manifest_version}`], ["Bucket", r.bucket], ["Stored as", r.key], ["S3 version ID", r.kind === "s3" ? r.version_id : null],
      ]));
      if (r.chunks.length > 1) {
        const edges = [512 * 1024, MIB, 1.5 * MIB, 2 * MIB, 3 * MIB, Infinity], names = ["below 512 KiB", "512 KiB to 1 MiB", "1 to 1.5 MiB", "1.5 to 2 MiB", "2 to 3 MiB", "3 MiB and more"];
        const sums = edges.map((e, n) => r.chunks.filter((c) => c < e && c >= (n ? edges[n - 1] : 0)).length);
        bars(dist, names.map((n, i) => ({ name: n, value: sums[i], text: count(sums[i]) })));
        parts.push(element("p", "Lengths of its chunks", "muted small"), dist);
      }
      const versions = element("tbody"), history = element("tbody"), vt = element("table"), ht = element("table");
      table(versions, r.versions.map((v) => [`Version ${v.version}`, amount(v.size), `${v.sha256.slice(0, 16)}…`]));
      vt.append(element("caption", "Versions", "sr"), versions);
      parts.push(vt);
      if (r.history.length) {
        table(history, r.history.map((h) => [when(h.started), badge(h.status), [h.reason, h.chunk_id && `chunk ${h.chunk_id}`, h.byte_range && `bytes ${h.byte_range}`].filter(Boolean).join("; ")]));
        ht.append(history);
        parts.push(element("p", "Checks", "muted small"), ht);
      } else parts.push(element("p", "L3 has not checked this copy yet.", "muted small"));
    }
    if (!d.replicas.length) parts.push(element("p", "There is no backup of this file yet.", "muted"));
    drawer(name, parts);
    contentView(holder, { name, where: { dataset }, copies: d.replicas.map((r) => r.kind), findings });
  }

  uploader.init((dataset) => load(dataset)).then((n) => { if (n) byId("add-upload").hidden = false; });
  load(new URLSearchParams(location.search).get("dataset"));
})();
