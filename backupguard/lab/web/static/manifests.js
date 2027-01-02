"use strict";
(() => {
  const asked = new URLSearchParams(location.search);
  let shown = null;
  async function start() {
    const answer = await attempt(() => labGet("/api/library"));
    if (!answer) return;
    const all = answer.datasets.flatMap((d) => d.replicas.map((r) => [`${d.name}, ${REPLICA[r.kind]}`, `${d.id}/${r.kind}`]));
    byId("dataset").replaceChildren(...all.map(([text, value]) => new Option(text, value)));
    byId("dataset").hidden = !all.length;
    if (!all.length) { byId("versions").replaceChildren(empty("No manifests yet", "Every backup writes a signed manifest: the list of its files with a SHA-256 for each file and chunk.")); return; }
    const wanted = `${asked.get("dataset")}/${asked.get("kind")}`;
    if (all.some(([, v]) => v === wanted)) byId("dataset").value = wanted;
    versions();
  }
  const base = () => { const [dataset, kind] = byId("dataset").value.split("/"); return `/api/library/${dataset}/manifests/${kind}`; };
  async function versions() {
    byId("manifest").hidden = true;
    const answer = await attempt(() => labGet(base()));
    if (!answer) { byId("versions").replaceChildren(); return; }
    const t = element("table"), head = element("thead"), row = element("tr"), body = element("tbody");
    row.append(...["Version", "Made", "Files", "Size", "Chunks", "Changes", "Manifest hash", "Signature"].map((x, n) => { const th = element("th", x, n > 1 && n < 5 ? "num" : ""); th.scope = "col"; return th; }));
    head.append(row);
    table(body, answer.versions.map((v) => [button(`Version ${v.version}`, "quiet sm", () => open(v)), when(v.created), element("td", count(v.files), "num"), element("td", amount(v.bytes), "num"), element("td", count(v.chunks), "num"),
      `${v.added} added, ${v.changed} changed, ${v.removed} removed`, element("span", `${v.hash.slice(0, 16)}…`, "mono"), badge("OK", "authentic")]));
    t.append(head, body);
    byId("versions").replaceChildren(t);
    open(answer.versions[0]);
  }
  async function open(v) {
    const m = await attempt(() => labGet(`${base()}/${v.version}`));
    if (!m) return;
    shown = m;
    byId("manifest").hidden = false;
    byId("title").textContent = `Version ${v.version}`;
    byId("download").href = `${base()}/${v.version}`;
    byId("download").download = `manifest-v${v.version}.json`;
    facts(byId("about"), [["Manifest hash", v.hash], ["Hash of the version before", v.previous || "none, this is the first"], ["Signed with key", v.key_id], ["Signature (HMAC-SHA-256)", v.tag]]);
    files();
  }
  function files() {
    const text = byId("search").value.toLowerCase(), entries = Object.values(shown.files).map((f, n) => ({ path: f.path ?? Object.keys(shown.files)[n], ...f })).filter((f) => f.path.toLowerCase().includes(text));
    const t = element("table"), head = element("thead"), row = element("tr"), body = element("tbody");
    row.append(...["File", "Size", "Chunks", "SHA-256"].map((x, n) => { const th = element("th", x, n === 1 || n === 2 ? "num" : ""); th.scope = "col"; return th; }));
    head.append(row);
    table(body, entries.slice(0, 500).map((f) => [f.path, element("td", amount(f.size), "num"), element("td", count(f.chunks.length), "num"), element("span", f.sha256, "mono wrap-any")]));
    t.append(head, body);
    byId("files").replaceChildren(t, ...(entries.length > 500 ? [element("p", `The first 500 of ${count(entries.length)}. Search or download to see the others.`, "note body")] : []));
  }
  byId("dataset").addEventListener("change", versions);
  byId("search").addEventListener("input", files);
  start();
})();
