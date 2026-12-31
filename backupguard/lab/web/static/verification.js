"use strict";
(() => {
  const asked = new URLSearchParams(location.search).get("dataset");
  async function load(done) {
    const answer = await attempt(() => labGet("/api/library"));
    if (!answer) return;
    const rows = [];
    for (const d of answer.datasets) {
      if (d.replicas.length > 1) rows.push([d.name, "Every replica", "", "", "", button("Check all", "sm primary", () => job(`/api/library/${d.id}/verify`, {}))]);
      for (const r of d.replicas) {
        const a = r.last_audit;
        rows.push([d.name, REPLICA[r.kind], badge(r.health, HEALTH[r.health]), a ? when(a.started) : "never", a ? `${count(a.files_verified)} of ${count(a.files_expected)} verified, ${whole(a.seconds)}` : "", button("Check", "sm primary", () => job(`/api/library/${d.id}/verify`, { replica: r.kind }))]);
      }
    }
    if (!rows.length) byId("list").replaceChildren(empty("There is nothing to check yet", "Make a backup of a dataset first. Experiments in the Lab have their own checks."));
    else {
      const t = element("table"), head = element("thead"), row = element("tr"), body = element("tbody");
      row.append(...["Dataset", "Storage", "Health", "Last check", "Result", ""].map((x) => { const th = element("th", x); th.scope = "col"; return th; }));
      head.append(row);
      table(body, rows);
      t.append(head, body);
      byId("list").replaceChildren(t);
    }
    const wanted = done?.dataset || asked, d = answer.datasets.find((x) => x.id === wanted) || null;
    const newest = d?.replicas.map((r) => r.last_audit).filter(Boolean).sort((a, b) => (b.exit_code !== 0) - (a.exit_code !== 0) || b.started.localeCompare(a.started))[0];
    if (!newest) return;
    const audit = await attempt(() => labGet(`/api/library/${newest.dataset}/audits/${newest.kind}/${newest.id}`));
    if (!audit) return;
    byId("result").hidden = false;
    byId("result-title").textContent = `Last check of ${d.name}, ${REPLICA[newest.kind]}`;
    byId("result-link").href = `/audits#${newest.dataset}/${newest.kind}/${newest.id}`;
    auditView(byId("result-body"), audit);
  }
  const job = libraryJob(load);
  load();
})();
