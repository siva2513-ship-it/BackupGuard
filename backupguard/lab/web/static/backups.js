"use strict";
(() => {
  let datasets = [];
  async function load() {
    const answer = await attempt(() => labGet("/api/library"));
    if (!answer) return;
    datasets = answer.datasets;
    const kept = byId("dataset").value || new URLSearchParams(location.search).get("dataset");
    byId("dataset").replaceChildren(...datasets.map((d) => new Option(`${d.name} (${several(d.files, "file")}, ${amount(d.bytes)})`, d.id)));
    if (datasets.some((d) => d.id === kept)) byId("dataset").value = kept;
    byId("start").disabled = !datasets.length;
    const rows = datasets.flatMap((d) => d.replicas.map((r) => {
      const tools = element("span", undefined, "row"), check = element("a", "Check", "btn sm"), map = element("a", "Chunks", "btn sm"), manifests = element("a", "Manifests", "btn sm");
      check.href = `/verification?dataset=${d.id}`;
      map.href = `/chunks?dataset=${d.id}&kind=${r.kind}`;
      manifests.href = `/manifests?dataset=${d.id}&kind=${r.kind}`;
      tools.append(check, map, manifests);
      return [d.name, r.kind === "s3" ? `${REPLICA.s3}, ${r.location}` : REPLICA.local, element("td", `v${r.version}`, "num"), element("td", count(r.files), "num"), element("td", amount(r.bytes), "num"), element("td", amount(r.stored_bytes), "num"), when(r.created), badge(r.health, HEALTH[r.health]), tools];
    }));
    if (!rows.length) { byId("list").replaceChildren(empty("No backups yet", datasets.length ? "Choose a dataset and a storage above, then press Back up." : "Add a dataset on the Datasets page first.")); return; }
    const t = element("table"), head = element("thead"), row = element("tr"), body = element("tbody");
    row.append(...["Dataset", "Storage", "Newest", "Files", "Size", "Stored, all versions", "Made", "Health", ""].map((x, n) => { const th = element("th", x, n > 1 && n < 6 ? "num" : ""); th.scope = "col"; return th; }));
    head.append(row);
    table(body, rows);
    t.append(head, body);
    byId("list").replaceChildren(t);
  }
  const job = libraryJob(load);
  byId("form").addEventListener("submit", (event) => { event.preventDefault(); job(`/api/library/${byId("dataset").value}/backup`, { mode: document.querySelector("[name=mode]:checked").value }); });
  load();
})();
