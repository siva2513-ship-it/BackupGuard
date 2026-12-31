"use strict";
/* The stress test page. */

(() => {
  const $ = byId, time = duration;
  const STYLE = { PASSED: "healthy", FAILED: "corrupted", ERROR: "corrupted", CANCELLED: "warning" };
  const STEPS = { generate: "Generating files", backup: "Backing up", clean_control: "Clean L3 control", verify: "L3 check" };
  let drawn = "", listed = "";

  function show({ busy, running, live, workloads, runs }) {
    if (workloads) list(workloads);
    for (const button of document.querySelectorAll("[data-workload]")) button.disabled = busy || button.dataset.blocked === "yes";
    $("custom-run").disabled = busy;
    $("cancel").disabled = !running;
    $("running").textContent = live ? `Running: ${live.name} (${live.state})` : busy ? "Another page of the Lab is working." : "Nothing is running.";
    const p = live && live.progress;
    $("progress-box").hidden = !p;
    if (p) {
      $("progress-step").textContent = STEP_NAMES[p.step] || p.step;
      $("progress-bar").style.width = `${100 * (p.share || 0)}%`;
      progressFacts($("progress-facts"), p);
    }
    const key = JSON.stringify(runs);
    if (key !== drawn) { drawn = key; results(runs); }
  }

  function list(workloads) {
    const key = JSON.stringify(workloads);
    if (key === listed) return;
    listed = key;
    table($("workloads"), workloads.map((w) => {
      const cell = element("td"), button = element("button", "Run", "btn sm");
      button.type = "button";
      button.dataset.workload = w.id;
      button.dataset.blocked = w.problem ? "yes" : "no";
      button.setAttribute("aria-label", `Run ${w.name}`);
      button.addEventListener("click", () => send("/api/stress/run", { workload: w.id }));
      cell.append(button);
      return [w.name, amount(w.bytes), amount(w.space_needed), w.problem || "yes", cell];
    }));
  }

  function results(runs) {
    $("results").hidden = !runs.length;
    if (!runs.length) return;
    const last = runs[0];
    $("last-name").textContent = `Time of each step: ${last.name}`;
    bars($("chart-steps"), Object.keys(STEPS).filter((s) => last.steps[s]).map((s) => ({
      name: STEPS[s], value: last.steps[s].seconds, text: time(last.steps[s].seconds), note: speed(last.steps[s].bytes_per_second),
    })));
    /* The newest finished run of every workload. */
    const names = new Set(), newest = runs.filter((r) => r.steps.verify && !names.has(r.name) && names.add(r.name));
    $("charts").hidden = !newest.length;
    bars($("chart-memory"), newest.map((r) => ({
      name: r.name, value: r.steps.verify.peak_memory, text: amount(r.steps.verify.peak_memory), note: `${amount(r.bytes)} backed up`,
    })));
    bars($("chart-speed"), newest.map((r) => ({
      name: r.name, value: r.steps.verify.bytes_per_second, text: speed(r.steps.verify.bytes_per_second), note: `${r.files.toLocaleString("en")} file${r.files === 1 ? "" : "s"}`,
    })));
    table($("runs"), runs.map((r) => {
      const state = element("td");
      state.append(element("span", r.state, `badge ${STYLE[r.state]}`));
      const step = (name) => r.steps[name] ? time(r.steps[name].seconds) : "not reached";
      return [r.name, state, r.problem || (r.observed.length ? `${r.observed.join(", ")}${r.located ? ", right chunk" : ""}` : "no answer"),
        amount(r.bytes), r.chunks === null ? "not reached" : r.chunks.toLocaleString("en"), step("backup"), step("verify"),
        r.steps.verify ? amount(r.steps.verify.peak_memory) : "not reached"];
    }));
  }

  function fields() {
    $("size-box").hidden = $("kind").value === "mixed";
    $("count-box").hidden = $("kind").value === "single";
  }
  $("kind").addEventListener("change", fields);
  $("custom").addEventListener("submit", (event) => {
    event.preventDefault();
    const kind = $("kind").value;
    send("/api/stress/run", {
      workload: "custom", kind, seed: $("seed").valueAsNumber,
      ...(kind !== "mixed" && { size: Math.round($("size").valueAsNumber * 1024) }),
      ...(kind !== "single" && { count: $("count").valueAsNumber }),
    });
  });
  $("cancel").addEventListener("click", () => send("/api/stress/cancel"));
  fields();
  const send = poll("/api/stress", show);
})();
