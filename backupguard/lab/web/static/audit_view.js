"use strict";
/* Shows one audit record as the verifier wrote it. Used by two pages. */

function auditView(box, a) {
  const wrong = a.findings.filter((f) => f.status !== "VERIFIED"), counts = {};
  for (const f of a.findings) counts[f.status] = (counts[f.status] || 0) + 1;
  const parts = [facts(element("dl", undefined, "facts"), [
    ["Result", Object.entries(counts).map(([s, n]) => `${count(n)} ${s}`).join(", ") || "no findings", a.exit_code === 0 ? "healthy" : a.exit_code === 2 ? "warning" : "corrupted"],
    ["Storage", REPLICA[a.kind]], ["Level", a.level], ["Started", when(a.started)], ["Ended", when(a.finished)], ["Took", whole((Date.parse(a.finished) - Date.parse(a.started)) / 1000)],
    ["Files verified", `${count(a.files_verified)} of ${count(a.files_expected)}`], ["Contents read", exactly(a.bytes_read)], ["Manifest", `version ${a.manifest_version}`], ["Manifest hash", a.manifest_hash], ["Exit code", a.exit_code],
  ])];
  if (!wrong.length) parts.push(element("p", "Every stored copy matches the signed manifest.", "healthy field"));
  for (const f of wrong.slice(0, 200)) {
    const d = element("details"), head = element("summary"), tools = element("div", undefined, "row");
    d.open = wrong.length < 4;
    head.append(badge(f.status), " ", element("span", f.file || "the whole backup", "mono"));
    d.append(head, facts(element("dl", undefined, "facts"), [["Reason", f.reason], ["Damaged chunk", f.chunk_id], ["Bytes", f.byte_range], ["Expected SHA-256", f.expected_sha256], ["Observed SHA-256", f.observed_sha256], ["Last intact", f.last_verified && when(f.last_verified)], ["Stored as", f.key], ["Expected version", f.expected_version_id], ["Observed version", f.observed_version_id], ["What to do", f.suggested_action]]), tools);
    if (f.file && f.key) tools.append(button("Compare with the original", "sm", () => {
      const holder = element("div");
      drawer(f.file, [holder]);
      const view = contentView(holder, { name: f.file, where: { dataset: a.dataset }, copies: [a.kind], findings: [f] });
      if (f.byte_range) view.bytesAt(Number(f.byte_range.split("-")[0]));
    }));
    parts.push(d);
  }
  if (wrong.length > 200) parts.push(element("p", `${count(wrong.length - 200)} more are in the downloaded record.`, "muted small"));
  box.replaceChildren(...parts);
}
