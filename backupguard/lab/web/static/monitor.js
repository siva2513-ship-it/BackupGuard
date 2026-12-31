"use strict";
(() => {
  const speeds = [];
  let peak = 0;
  const card = (name, value, small) => { const box = element("div", undefined, "stat"), dd = element("dd", value); if (small) dd.append(element("small", small)); box.append(element("dt", name), dd); return box; };
  const share = (v) => `${Math.round(v)}%`;
  liveMonitor.watch(({ last, total, step, processors, samples }) => {
    byId("share").textContent = step?.running && step.share !== null ? `${Math.floor(100 * step.share)}%` : "";
    const box = byId("step");
    if (step) {
      let list = box.querySelector("dl");
      if (!list) { box.replaceChildren(element("p"), element("dl", undefined, "facts flow")); list = box.querySelector("dl"); }
      box.firstChild.textContent = `${STEP_NAMES[step.step] || step.step}${step.running ? "" : " (ended)"}`;
      progressFacts(list, step);
    } else if (!box.querySelector(".empty")) box.replaceChildren(empty("Nothing has run yet", "Start a backup, a check or an experiment to see what it costs."));
    if (!last) return;
    speeds.push([last.time, step?.running ? step.bytes_per_second : null]);
    while (speeds.length && speeds[0][0] < last.time - 180) speeds.shift();
    peak = Math.max(peak, ...samples.map((s) => s.app_memory));
    byId("app").replaceChildren(card("Processor", percent(last.app_cpu), `of ${processors} processors`), card("Memory", amount(last.app_memory), `highest since this page opened: ${amount(peak)}`), card("Running commands", count(last.workers), "separate processes"),
      card("Uploaded in this step", amount(step?.cloud.uploaded || 0), "to S3"), card("Downloaded in this step", amount(step?.cloud.downloaded || 0), "from S3"));
    liveMonitor.draw(byId("a-cpu"), "Processor of BackupGuard", [["app_cpu", "BackupGuard"]], share, { most: 100 });
    liveMonitor.draw(byId("a-memory"), "Memory of BackupGuard", [["app_memory", "BackupGuard"]], (v) => amount(v), { bytes: true });
    charts.lines(byId("a-speed"), [{ name: "Speed", points: speeds }], { format: (v) => speed(v) || "0", bytes: true, from: last.time - 180, to: last.time, xTicks: [last.time - 180, last.time], empty: "Nothing is running.",
      formatX: (t) => t > last.time - 1 ? "now" : "−180 s", formatTip: (t) => new Date(t * 1000).toLocaleTimeString("en-GB"), label: "Speed of the running step" });
    liveMonitor.draw(byId("s-cpu"), "Processor of the computer", [["system_cpu", "Whole computer"]], share, { most: 100 });
    liveMonitor.draw(byId("s-memory"), "Memory of the computer", [["system_memory", "Whole computer"]], (v) => amount(v), { most: total });
    liveMonitor.draw(byId("s-disk"), "Disk of the computer", [["disk_read", "Read"], ["disk_write", "Written"]], (v) => speed(v), { bytes: true });
    liveMonitor.draw(byId("s-net"), "Network of the computer", [["sent", "Sent"], ["received", "Received"]], (v) => speed(v), { bytes: true });
  });
})();
