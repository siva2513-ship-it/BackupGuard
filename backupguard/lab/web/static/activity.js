"use strict";
(() => {
  let events = [];
  function draw() {
    const text = byId("search").value.toLowerCase(), area = byId("area").value, level = byId("level").value;
    const rows = events.filter((e) => (!area || e.area === area) && (!level || e.level === level) && (!text || e.message.toLowerCase().includes(text)));
    byId("total").textContent = several(rows.length, "entry").replace("entrys", "entries");
    byId("log").replaceChildren(...(rows.length ? rows.slice().reverse().map((e) => { const line = element("div", undefined, e.level); line.append(element("time", when(e.time)), element("b", e.level), `${e.area}: ${e.message}`); return line; }) : [element("p", events.length ? "Nothing matches." : "Nothing has been done yet.", "muted")]));
  }
  async function refresh() {
    try {
      const answer = await labGet("/api/activity");
      if (JSON.stringify(answer.events.at(-1)) !== JSON.stringify(events.at(-1))) {
        events = answer.events;
        const kept = byId("area").value;
        byId("area").replaceChildren(new Option("Every area", ""), ...[...new Set(events.map((e) => e.area))].sort().map((a) => new Option(a, a)));
        byId("area").value = kept;
        draw();
      } else if (!events.length) draw();
    } catch (error) { problem(error.message); }
    setTimeout(refresh, 2500);
  }
  for (const id of ["search", "area", "level"]) byId(id).addEventListener("input", draw);
  refresh();
})();
