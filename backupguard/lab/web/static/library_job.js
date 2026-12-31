"use strict";
/* Shows the running backup, check or generation of a dataset, on every page
   that has the job box. onDone is called when one has ended. */

function libraryJob(onDone) {
  let before = null;
  const cancel = byId("job-cancel");
  cancel.addEventListener("click", () => attempt(() => labPost("/api/library/cancel")));
  const send = poll("/api/library/job", (live) => {
    const c = live.current, p = live.progress;
    byId("job").hidden = !c;
    if (c) {
      const what = { backup: "Backing up", verify: "Checking", generate: "Generating" }[c.action];
      byId("job-title").textContent = c.state === "RUNNING" ? `${what} ${c.name}${p ? `: ${(STEP_NAMES[p.step] || p.step).toLowerCase()}${p.share === null ? "" : `, ${Math.floor(100 * p.share)}%`}` : ""}` : `${c.name}: ${c.message} (${duration(c.seconds) || ""})`;
      byId("job-title").className = c.state === "RUNNING" ? "" : c.state === "DONE" && !c.message.startsWith("PROBLEMS") ? "healthy" : c.state === "CANCELLED" ? "warning" : "corrupted";
      cancel.hidden = c.state !== "RUNNING";
      byId("job-bar").style.width = `${p?.share ? 100 * p.share : c.state === "DONE" ? 100 : 0}%`;
      if (p) progressFacts(byId("job-facts"), p); else byId("job-facts").replaceChildren();
      const log = byId("job-log");
      if (log) { log.replaceChildren(...live.log.map((line) => element("div", line))); log.scrollTop = log.scrollHeight; }
    }
    const key = c && `${c.started} ${c.state}`;
    if (before !== null && key !== before && c?.state !== "RUNNING") onDone(c);
    before = key || "";
  }, 2000);
  return send;
}
