"use strict";
/* Shared by the stress test and benchmark pages. */

const MIB = 1024 * 1024;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

/* rows: [name, value]; empty values are left out */
function facts(list, rows) {
  list.replaceChildren(...rows.filter(([, value]) => value !== null && value !== undefined && value !== "")
    .flatMap(([name, value]) => [element("dt", name), element("dd", String(value))]));
}

function problem(text) {
  const box = document.getElementById("problem");
  box.textContent = text || "";
  box.hidden = !text;
}

/* Horizontal bars on one scale from zero. rows: {name, value, text, note};
   a value that was not measured has no bar, only its text. */
function bars(box, rows, largest) {
  const most = largest || Math.max(...rows.map((r) => r.value || 0));
  box.replaceChildren(...rows.map((r) => {
    const row = element("div", undefined, "bar-row"), track = element("div", undefined, "bar-track");
    if (r.value) {
      const bar = element("div", undefined, "bar");
      /* The same room is kept for every text, so that lengths stay true. */
      bar.style.width = `calc((100% - 7rem) * ${r.value / most})`;
      track.append(bar);
    }
    track.append(element("span", r.text, r.value === null || r.value === undefined ? "bar-text lab-muted" : "bar-text"));
    row.append(element("div", r.name, "bar-name"), track);
    if (r.note) row.append(element("div", r.note, "bar-note"));
    return row;
  }));
}

/* rows: arrays of texts; the first cell of each row is its heading */
function table(body, rows) {
  body.replaceChildren(...rows.map(([first, ...rest]) => {
    const row = element("tr"), head = element("th", first);
    head.scope = "row";
    row.append(head, ...rest.map((cell) => cell instanceof Node ? cell : element("td", cell)));
    return row;
  }));
}

/* Asks again after a while, sooner while something is running. */
function poll(path, show) {
  let timer = 0;
  async function refresh() {
    clearTimeout(timer);
    let pause = 3000;
    try {
      const response = await fetch(path);
      if (response.status === 401) { location.reload(); return; }
      if (!response.ok) throw new Error();
      const state = await response.json();
      show(state);
      if (state.busy) pause = 400;
    } catch {
      problem("The Lab server does not answer.");
    }
    clearTimeout(timer);
    timer = setTimeout(refresh, pause);
  }
  refresh();
  return async (action, body) => {
    problem("");
    try { await labPost(action, body); } catch (error) { problem(error.message); }
    refresh();
  };
}
