"use strict";
/* The overview. Everything is worked out from the signed manifests and the audits. */

(() => {
  const card = (name, value, small, style) => {
    const box = element("div", undefined, "stat"), dd = element("dd", value, style);
    if (small) dd.append(element("small", small));
    box.append(element("dt", name), dd);
    return box;
  };
  const COLORS = { VERIFIED: "#3FB950", NOT_CHECKED: "#484F58" };
  const colorOf = (s) => COLORS[s] || (COULD_NOT_CHECK.includes(s) ? "#D29922" : "#F85149");
  const head = (...names) => { const t = element("table"), h = element("thead"), r = element("tr"); r.append(...names.map((n) => { const th = element("th", n); th.scope = "col"; return th; })); h.append(r); t.append(h); return t; };
  function fill(box, t, rows) { const body = element("tbody"); table(body, rows); t.append(body); box.replaceChildren(t); }

  let drawn = "";
  async function refresh() {
    try {
      const o = await labGet("/api/overview"), key = JSON.stringify(o);
      if (key !== drawn) { drawn = key; show(o); }
    } catch (error) { problem(error.message); }
    setTimeout(refresh, 4000);
  }

  function show(o) {
    const last = o.last_success, bad = o.history.filter((a) => a.exit_code !== 0);
    byId("cards").replaceChildren(
      card("Protected data", amount(o.protected_bytes), `${several(o.datasets, "dataset")} in the list`), card("Files", count(o.files), "in the newest backups"),
      card("Backup replicas", count(o.replicas.length), `${o.replicas.filter((r) => r.kind === "local").length} local, ${o.replicas.filter((r) => r.kind === "s3").length} in AWS S3`),
      card("Verified copies", count(o.verified_files), "in the last check of each replica", o.verified_files ? "healthy" : ""),
      card("Integrity failures", count(o.failures), o.failures ? "copies damaged or missing" : "none found", o.failures ? "corrupted" : ""),
      card("Last check that passed", last ? when(last.started).replace(/:\d\d$/, "") : "none yet", last ? `${last.name}, ${REPLICA[last.kind]}` : "run a check to see it here"));

    const statuses = Object.entries(o.statuses), all = statuses.reduce((a, [, n]) => a + n, 0);
    if (!all) byId("health").replaceChildren(empty("No backups yet", "Add your files on the Datasets page and back them up. Their health appears here after the first check."));
    else {
      const strip = element("div", undefined, "stacked"), list = element("ul", undefined, "key");
      strip.setAttribute("aria-hidden", "true");
      for (const [status, n] of statuses) {
        const part = element("i"), item = element("li"), mark = element("i");
        part.style.flexGrow = n;
        part.style.background = mark.style.background = colorOf(status);
        part.title = `${status}: ${count(n)}`;
        strip.append(part);
        item.append(mark, `${status === "NOT_CHECKED" ? "Not checked yet" : status} ${count(n)} (${(100 * n / all).toFixed(n / all < 0.1 ? 1 : 0)}%)`);
        list.append(item);
      }
      list.style.marginTop = ".7rem";
      byId("health").replaceChildren(strip, list);
    }

    if (!o.history.length) byId("history").replaceChildren(empty("No checks yet", "Run a check in the Verification Center. Each one appears here with its result."));
    else {
      const days = new Map();
      for (const a of o.history) { const day = new Date(a.started).toLocaleDateString("en-CA"); if (!days.has(day)) days.set(day, []); days.get(day).push(a); }
      const rows = [...days].slice(0, 7).map(([day, audits]) => {
        const row = element("div", undefined, "bar-row"), track = element("div", undefined, "row");
        for (const a of audits.slice().reverse().slice(-60)) {
          const mark = element("a");
          mark.href = `/audits#${a.dataset}/${a.kind}/${a.id}`;
          mark.className = "tick";
          mark.style.background = a.exit_code === 0 ? "#3FB950" : a.exit_code === 2 ? "#D29922" : "#F85149";
          mark.title = `${when(a.started)}: ${a.name}, ${REPLICA[a.kind]}: ${HEALTH[a.health]}`;
          mark.setAttribute("aria-label", mark.title);
          track.append(mark);
        }
        row.append(element("div", `${new Date(`${day}T00:00Z`).toLocaleDateString("en-GB", { day: "numeric", month: "short", timeZone: "UTC" })}: ${several(audits.length, "check")}, ${audits.filter((a) => a.exit_code !== 0).length} not passed`, "bar-name"), track);
        return row;
      });
      byId("history").replaceChildren(...rows);
      byId("history").classList.add("bars");
    }

    if (!o.replicas.length) byId("replicas").replaceChildren(empty("No replicas yet", "A replica is one stored copy of a dataset: on this computer or in your S3 bucket."));
    else fill(byId("replicas"), head("Dataset", "Storage", "Health", "Files", "Last check"), o.replicas.map((r) => [r.name, REPLICA[r.kind], badge(r.health, HEALTH[r.health]), count(r.files), r.last_audit ? when(r.last_audit.started) : "never"]));

    const sum = (kind) => o.replicas.filter((r) => r.kind === kind).reduce((a, r) => a + r.stored_bytes, 0), local = sum("local"), s3 = sum("s3");
    const holder = element("div");
    if (!local && !s3) byId("storage").replaceChildren(empty("Nothing stored yet", `${amount(o.disk.free)} of ${amount(o.disk.total)} is free on this disk.`));
    else {
      bars(holder, [{ name: "Local storage", value: local, text: amount(local) }, { name: "AWS S3", value: s3, text: amount(s3) }]);
      const note = element("p", `All versions of the files. Free on this disk: ${amount(o.disk.free)} of ${amount(o.disk.total)}.`, "note");
      note.style.marginTop = ".7rem";
      byId("storage").replaceChildren(holder, note);
    }

    if (!bad.length) byId("failed").replaceChildren(empty(o.history.length ? "Every check passed" : "No checks yet", o.history.length ? "Checks that find damage are listed here." : "Checks that find damage will be listed here."));
    else fill(byId("failed"), head("Dataset", "Storage", "Found", "When"), bad.slice(0, 8).map((a) => { const link = element("a", a.name); link.href = `/audits#${a.dataset}/${a.kind}/${a.id}`; return [link, REPLICA[a.kind], element("span", Object.entries(a.counts).filter(([s]) => s !== "VERIFIED").map(([s, n]) => `${s} ${n}`).join(", ") || HEALTH[a.health], a.exit_code === 2 ? "warning" : "corrupted"), when(a.started)]; }));
  }

  liveMonitor.watch(({ last, total, step }) => {
    const box = byId("running");
    if (step?.running) {
      let list = box.querySelector("dl");
      if (!list) { box.replaceChildren(element("p"), element("dl", undefined, "facts flow")); list = box.querySelector("dl"); }
      box.firstChild.textContent = `${STEP_NAMES[step.step] || step.step}${step.share === null ? "" : `, ${Math.floor(100 * step.share)}%`}`;
      progressFacts(list, step);
    } else if (!box.querySelector(".empty")) box.replaceChildren(empty("Nothing is running", "Backups, checks and experiments show their real progress here."));
    if (!last) return;
    byId("now-cpu").textContent = `${percent(last.app_cpu)} of ${percent(last.system_cpu)}`;
    byId("now-memory").textContent = `${amount(last.system_memory)} of ${amount(total)}`;
    byId("now-net").textContent = `${speed(last.sent)} up, ${speed(last.received)} down`;
    liveMonitor.draw(byId("chart-cpu"), "Processor", [["app_cpu", "BackupGuard"], ["system_cpu", "Whole computer"]], (v) => `${Math.round(v)}%`, { most: 100 });
    liveMonitor.draw(byId("chart-memory"), "Memory", [["app_memory", "BackupGuard"], ["system_memory", "Whole computer"]], (v) => amount(v), { most: total });
    liveMonitor.draw(byId("chart-net"), "Network", [["sent", "Sent"], ["received", "Received"]], (v) => speed(v), { bytes: true });
  });
  refresh();
})();
