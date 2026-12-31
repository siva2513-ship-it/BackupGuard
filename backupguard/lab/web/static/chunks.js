"use strict";
(() => {
  const asked = new URLSearchParams(location.search);
  let explorer = null, turn = 0, seconds = null, now = null;
  const LIVE = "experiment";
  async function start() {
    const lab = await labGet("/api/state"), options = [];
    if (lab.backup) for (const kind of lab.replicas) options.push([`Lab experiment, ${REPLICA[kind]}`, `${LIVE}/${kind}`]);
    const library = await labGet("/api/library").catch(() => ({ datasets: [] }));
    for (const d of library.datasets) for (const r of d.replicas) options.push([`${d.name}, ${REPLICA[r.kind]}`, `${d.id}/${r.kind}`]);
    byId("source").replaceChildren(...options.map(([text, value]) => new Option(text, value)));
    byId("source").hidden = !options.length;
    byId("nothing").hidden = options.length > 0;
    if (!options.length) { byId("nothing").replaceChildren(empty("There are no chunks to show", "Make a backup in the Lab or on the Backups page. Each of its chunks appears here.")); return; }
    const wanted = `${asked.get("dataset")}/${asked.get("kind")}`;
    if (options.some(([, v]) => v === wanted)) byId("source").value = wanted;
    open();
  }
  async function open() {
    const mine = ++turn, [id, kind] = byId("source").value.split("/"), lab = id === LIVE;
    const base = lab ? "/api" : `/api/library/${id}`, tail = lab ? `?replica=${kind}` : "", mid = lab ? "" : `/${kind}`;
    byId("explorer").hidden = false;
    explorer = chunkExplorer(byId("explorer"), { map: () => labGet(`${base}/chunks${mid}${tail}`), sizes: () => labGet(`${base}/chunk-sizes${mid}${tail}`), chunk: (n) => labGet(`${base}/chunks${mid}/${n}${tail}`) }, {
      checkSeconds: () => seconds,
      onBytes(file, offset) {
        const holder = element("div");
        document.querySelector(".drawer.made")?.remove();
        drawer(file, [holder]);
        const problems = now?.result?.replicas.find((r) => r.kind === kind)?.l3.problems.filter((f) => f.file === file) || [];
        contentView(holder, { name: file, where: lab ? {} : { dataset: id }, copies: [kind], findings: problems, injected: lab && now?.fault?.file === file && now.fault.changes.length ? now.fault.changes : null }).bytesAt(offset);
      },
    });
    let before = "";
    while (mine === turn) { /* an experiment changes while this page is open */
      try {
        now = lab ? await labGet("/api/state") : null;
        const running = now?.state === "VERIFYING", key = lab ? `${now.experiment_id} ${now.state}` : "kept";
        if (running || key !== before) {
          const map = await explorer.load({ running, fresh: before === "" });
          seconds = now?.result?.replicas.find((r) => r.kind === kind)?.l3.seconds ?? null;
          byId("about").textContent = lab ? now.state : map.checked ? `Version ${map.version}, last checked ${when(map.checked)}` : `Version ${map.version}, not checked yet`;
          before = key;
        }
        if (!lab) return;
        await new Promise((done) => setTimeout(done, running ? 300 : 1500));
      } catch (error) { byId("about").textContent = error.message; await new Promise((done) => setTimeout(done, 2000)); }
    }
  }
  byId("source").addEventListener("change", open);
  attempt(start);
})();
