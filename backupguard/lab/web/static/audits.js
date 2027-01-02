"use strict";
(() => {
  let audits = [], record = null;
  function draw() {
    const wanted = byId("filter").value, rows = audits.filter((a) => !wanted || (a.exit_code === 0) === (wanted === "good"));
    byId("total").textContent = several(rows.length, "check");
    if (!rows.length) { byId("list").replaceChildren(empty(audits.length ? "None with this result" : "No checks yet", "Checks started in the Verification Center are kept here for good.")); return; }
    const t = element("table"), body = element("tbody"), here = location.hash.slice(1);
    table(body, rows.map((a) => {
      const link = element("a", when(a.started));
      link.href = `#${a.dataset}/${a.kind}/${a.id}`;
      return [link, a.name, a.kind === "s3" ? "S3" : "Local", badge(a.health, HEALTH[a.health]), whole(a.seconds)];
    }));
    [...body.children].forEach((r, n) => r.classList.toggle("on", `${rows[n].dataset}/${rows[n].kind}/${rows[n].id}` === here));
    t.append(body);
    byId("list").replaceChildren(t);
  }
  async function open() {
    draw();
    const [dataset, kind, id] = location.hash.slice(1).split("/");
    if (!id) return;
    record = await attempt(() => labGet(`/api/library/${encodeURIComponent(dataset)}/audits/${encodeURIComponent(kind)}/${encodeURIComponent(id)}`));
    if (!record) return;
    byId("title").textContent = audits.find((a) => a.id === id)?.name || "Record";
    byId("download").disabled = false;
    auditView(byId("record"), record);
  }
  byId("download").addEventListener("click", () => {
    const link = element("a");
    link.href = URL.createObjectURL(new Blob([JSON.stringify(record, null, 2)], { type: "application/json" }));
    link.download = `backupguard-audit-${record.id}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  });
  byId("filter").addEventListener("change", draw);
  window.addEventListener("hashchange", open);
  attempt(() => labGet("/api/audits")).then((answer) => { if (answer) { audits = answer.audits; open(); } });
})();
