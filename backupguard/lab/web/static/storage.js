"use strict";
(() => {
  let filled = false;
  const answerStyle = (v) => ["OK", "Enabled", "AES256", "aws:kms"].includes(v) ? "healthy" : ["UNKNOWN", "PERMISSION_DENIED", "NOT_TESTED"].includes(v) ? "warning" : "corrupted";
  function show(c, refill) {
    if (!filled || refill) {
      for (const [id, name] of [["bucket", "bucket"], ["region", "region"], ["profile", "profile"], ["max", "max_upload_mib"], ["threads", "upload_threads"]]) byId(id).value = c[name];
      filled = true;
    }
    byId("enabled").checked = c.enabled;
    byId("stop").disabled = !c.enabled;
    byId("test").disabled = !c.enabled || !c.bucket;
    const t = c.test;
    byId("status").replaceChildren(!c.bucket ? badge("NOT_TESTED", "not set up") : !c.enabled ? badge("UNKNOWN", "switched off") : !t ? badge("NOT_TESTED", "not tested") : t.connected ? badge("OK", "connected") : badge("FAILED", "no connection"));
    if (!t) byId("report").replaceChildren(empty(c.bucket ? "Not tested since the start" : "No bucket is set", c.bucket ? "Test connection asks the bucket about its settings. It uploads nothing." : "Enter the name and region of a bucket that you own."));
    else {
      const o = t.operations;
      byId("report").replaceChildren(facts(element("dl", undefined, "facts"), [
        ["Problem", t.problem, "corrupted"], ["Bucket", t.bucket], ["Region", t.region], ["Answer time", t.latency_ms === null ? null : `${t.latency_ms.toFixed(0)} ms`],
        ["Versioning", t.versioning, answerStyle(t.versioning)], ["Encryption", t.encryption, answerStyle(t.encryption)], ["Public access blocked", t.public_access_block, answerStyle(t.public_access_block)],
        ["List objects", o.ListBucket, answerStyle(o.ListBucket)], ["Read objects", o.GetObject, answerStyle(o.GetObject)], ["Write objects", o.PutObject === "NOT_TESTED" ? "NOT_TESTED: a test would have to upload something" : o.PutObject, "warning"],
        ["Tested", when(t.tested)], ["Last success", t.last_success ? when(t.last_success) : "never"],
      ]), ...(Object.values(t).concat(Object.values(o)).includes("PERMISSION_DENIED") ? [element("p", "PERMISSION_DENIED means that your AWS user may not ask this. The setting itself may still be fine.", "note field")] : []));
    }
    const u = c.usage;
    facts(byId("usage"), [["Uploaded", exactly(u.uploaded)], ["Downloaded", exactly(u.downloaded)], ["Requests", count(Object.values(u.requests).reduce((a, n) => a + n, 0))], ...Object.entries(u.requests).map(([k, n]) => [k, count(n)]), ["Retries", count(u.retries)], ["Since", when(u.since)]]);
  }
  const act = async (path, body, refill) => { const c = await attempt(() => labPost(path, body)); if (c) show(c, refill); return c; };
  byId("form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (await act("/api/cloud/settings", { bucket: byId("bucket").value.trim(), region: byId("region").value.trim(), profile: byId("profile").value.trim(), max_upload_mib: byId("max").valueAsNumber, upload_threads: byId("threads").valueAsNumber }, true)) toast("Saved", "SUCCESS");
  });
  byId("test").addEventListener("click", async (event) => { const b = event.currentTarget; b.disabled = true; b.textContent = "Testing…"; await act("/api/cloud/test"); b.disabled = false; b.textContent = "Test connection"; });
  byId("enabled").addEventListener("change", async (event) => { if (!await act("/api/cloud/settings", { enabled: event.target.checked })) event.target.checked = !event.target.checked; });
  byId("stop").addEventListener("click", async () => { const c = await act("/api/cloud/stop"); if (c) toast(`S3 is switched off here; ${several(c.stopped, "operation")} cancelled`, "WARNING"); });
  byId("list").addEventListener("click", async () => {
    const i = await attempt(() => labGet("/api/cloud/inventory"));
    if (!i) return;
    if (!i.experiments.length) { byId("inventory").replaceChildren(empty("No experiment objects", "Experiments that used S3 leave their objects here, under backups/lab-….")); return; }
    const t = element("table"), head = element("thead"), row = element("tr"), body = element("tbody");
    row.append(...["Experiment", "Objects", "Size", "Damaged variants", "Newest", ""].map((x, n) => { const th = element("th", x, n > 0 && n < 4 ? "num" : ""); th.scope = "col"; return th; }));
    head.append(row);
    table(body, i.experiments.map((e) => [e.dataset, element("td", count(e.objects), "num"), element("td", amount(e.bytes), "num"), element("td", count(e.variants), "num"), when(e.newest),
      button("Objects", "sm", () => { const k = element("table"), b = element("tbody"); table(b, e.keys.map((o) => [element("span", o.key, "mono wrap-any"), amount(o.bytes), element("span", o.version || "no version", "mono wrap-any")])); k.append(b); drawer(e.dataset, [k, ...(e.objects > e.keys.length ? [element("p", `The first ${e.keys.length} of ${count(e.objects)}.`, "note")] : [])]); })]));
    t.append(head, body);
    byId("inventory").replaceChildren(t, element("p", `${several(i.objects, "object")}, ${amount(i.bytes)}. Unfinished uploads: ${i.unfinished_uploads}. BackupGuard never deletes objects. You can delete these in the AWS console; keep everything that does not start with backups/lab-.`, "note body"));
  });
  async function refresh() { try { show(await labGet("/api/cloud")); } catch (error) { problem(error.message); } setTimeout(refresh, 3000); }
  refresh();
  attempt(() => labGet("/api/overview")).then((o) => { if (o) facts(byId("local"), [["Backups stored", exactly(o.replicas.filter((r) => r.kind === "local").reduce((a, r) => a + r.stored_bytes, 0))], ["Free on this disk", `${amount(o.disk.free)} of ${amount(o.disk.total)}`]]); });
})();
