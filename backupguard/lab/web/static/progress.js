"use strict";
/* Progress and cost of the steps. Every number is measured by the server;
   what it does not know is shown as such, never filled in. */

const progressView = (() => {
  const NAMES = {
    generate: "Generating files", backup: "Backing up", clean_control: "Clean L3 control",
    second_backup: "Second backup", second_control: "Clean L3 control of the second backup", verify: "L3 check",
  };
  const get = (id) => document.getElementById(id);
  const amount = (bytes) => bytes >= MIB / 10
    ? `${(bytes / MIB).toLocaleString("en", { maximumFractionDigits: 1 })} MiB` : `${bytes.toLocaleString("en")} bytes`;
  const speed = (value) => value === null ? null : `${amount(Math.round(value))}/s`;
  const percent = (value) => value === null ? null : `${value.toFixed(0)}%`;
  const time = (value) => value === null ? null : value < 60 ? `${value.toFixed(1)} s`
    : `${Math.floor(value / 60)} min ${Math.floor(value % 60)} s`;

  /* Each name with its value in one cell. */
  function pairs(list, rows) {
    list.replaceChildren(...rows.filter(([, value]) => value !== null).map(([name, value]) => {
      const cell = element("div");
      cell.append(element("dt", name), element("dd", value));
      return cell;
    }));
  }

  function update(p) {
    get("progress-box").hidden = !p;
    if (!p) return;
    const share = p.total_bytes ? 100 * p.done_bytes / p.total_bytes : null;
    get("progress-step").textContent = NAMES[p.step] || p.step;
    get("progress-share").textContent = !p.running ? "ended" : share === null ? "running" : `${Math.floor(share)}%`;
    const bar = get("progress-bar");
    bar.style.width = `${share || 0}%`;
    bar.parentElement.setAttribute("aria-valuenow", Math.floor(share || 0));
    const unknown = "not known yet";
    pairs(get("progress-facts"), [
      ["Data", `${amount(p.done_bytes)} of ${amount(p.total_bytes)}`],
      ["Files done", p.step === "generate" ? null : `${p.done_files.toLocaleString("en")} of ${p.total_files.toLocaleString("en")}`],
      ["Speed", speed(p.bytes_per_second) || unknown],
      [p.running ? "Time so far" : "Time taken", time(p.elapsed)],
      ["Time left (estimate)", p.running ? time(p.remaining) || unknown : null],
      ...(p.step === "generate" ? [] : [
        ["Processor", p.running ? percent(p.cpu_percent) || unknown : null],
        ["Memory", !p.running ? null : p.memory === null ? unknown : amount(p.memory)],
        ["Highest memory", p.peak_memory === null ? "not measured" : amount(p.peak_memory)],
      ]),
    ]);
  }

  function usage(steps) {
    const names = Object.keys(NAMES).filter((name) => steps[name]);
    get("usage-box").hidden = !names.length;
    get("usage").replaceChildren(...names.map((name) => {
      const u = steps[name], row = element("tr");
      const cells = [time(u.seconds), amount(u.bytes), speed(u.bytes_per_second), percent(u.cpu_percent),
        u.peak_memory === null ? null : amount(u.peak_memory)];
      row.append(element("th", NAMES[name]), ...cells.map((text) => element("td", text || "not measured")));
      row.firstChild.scope = "row";
      return row;
    }));
  }

  return { update, usage, amount, speed, time };
})();
