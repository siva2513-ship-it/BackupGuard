"use strict";
/* The chunk map, drawn on one canvas so that 10,000 chunks stay fast.
   States come from the server. A square that stands for several chunks shows
   the worst of them, so it is green only if every one of them matched. */

const chunkMap = (() => {
  const STATES = ["matched", "pending", "reading", "unable", "mismatch"]; /* best to worst */
  const LABELS = {
    matched: "Hash matched", mismatch: "Hash mismatch", unable: "Unable to compare", pending: "Not checked yet",
    reading: "Being read",
  };
  const COLORS = { matched: "#22C55E", mismatch: "#EF4444", unable: "#F59E0B", pending: "#64748B", reading: "#06B6D4" };
  const SETTLED = ["BACKUP_READY", "FAULT_INJECTED", "COMPLETED", "FAILED", "CANCELLED"];
  const LIVE_PAUSE = 250;
  const LARGEST = 26, SMALLEST = 5, FEWEST = 12, HEIGHT = 208;

  const get = (id) => document.getElementById(id);
  const canvas = get("map"), tip = get("map-tip"), panel = get("map-chunk");
  const number = (value) => value.toLocaleString("en");

  let states = new Uint8Array(0), injected = new Set(), files = 0;
  let from = 0, count = 0, pitch = LARGEST, columns = 1, per = 1;
  let key = "", selected = null, hovered = null, timer = 0;
  let details = new Map();

  /* ---- data ---- */

  async function update(state) {
    if (!state.backup) { key = ""; get("map-box").hidden = true; get("map-empty").hidden = false; return; }
    /* During a backup the last map stays. During the check it follows L3. */
    const live = state.state === "VERIFYING";
    if (!live && !SETTLED.includes(state.state)) return;
    const wanted = `${state.experiment_id} ${state.state}`;
    if (wanted === key) return;
    const sameBackup = key.split(" ")[0] === state.experiment_id;
    key = wanted;
    if (!live) { if (!await load(wanted, sameBackup) && key === wanted) key = ""; return; }
    while (key === wanted) {
      await load(wanted, true);
      await new Promise((done) => setTimeout(done, LIVE_PAUSE));
    }
  }

  async function load(wanted, sameBackup) {
    const response = await fetch("/api/chunks").catch(() => null);
    if (!response?.ok) return false;
    const map = await response.json();
    if (key !== wanted) return true; /* something newer was asked for meanwhile */
    const sameSize = sameBackup && states.length === map.total;
    states = new Uint8Array(map.total);
    let at = 0;
    for (const [name, length] of map.runs) { states.fill(STATES.indexOf(name), at, at + length); at += length; }
    injected = new Set(map.injected);
    files = map.files;
    details = new Map();
    if (!sameSize) { from = 0; count = states.length; selected = null; }
    get("map-box").hidden = false;
    get("map-empty").hidden = true;
    hideTip();
    legend();
    draw();
    showSelected();
    return true;
  }

  async function describe(chunk) {
    if (!details.has(chunk)) {
      const asked = details;
      const response = await fetch(`/api/chunks/${chunk}`);
      if (!response.ok) return null;
      asked.set(chunk, await response.json());
      if (asked !== details) return null;
    }
    return details.get(chunk);
  }

  /* ---- drawing ---- */

  function layout() {
    const width = canvas.clientWidth;
    for (pitch = LARGEST; pitch >= SMALLEST; pitch--) {
      columns = Math.max(1, Math.floor(width / pitch));
      if (columns * Math.floor(HEIGHT / pitch) >= count) { per = 1; return; }
    }
    pitch = SMALLEST;
    columns = Math.max(1, Math.floor(width / pitch));
    per = Math.ceil(count / (columns * Math.floor(HEIGHT / pitch)));
  }

  function draw() {
    if (get("map-box").hidden || !canvas.clientWidth) return;
    layout();
    canvas.style.height = `${Math.ceil(count / per / columns) * pitch}px`;
    const scale = window.devicePixelRatio || 1;
    canvas.width = Math.round(canvas.clientWidth * scale);
    canvas.height = Math.round(canvas.clientHeight * scale);
    const c = canvas.getContext("2d");
    c.scale(scale, scale);
    const side = pitch - (pitch > 8 ? 2 : 1);
    const important = []; /* too small to notice: drawn last, and larger */
    for (let square = 0; square * per < count; square++) {
      const first = from + square * per, end = Math.min(first + per, from + count);
      let worst = 0, damaged = false;
      for (let chunk = first; chunk < end; chunk++) {
        if (states[chunk] > worst) worst = states[chunk];
        if (injected.has(chunk)) damaged = true;
      }
      const x = (square % columns) * pitch, y = Math.floor(square / columns) * pitch;
      const chosen = selected !== null && selected >= first && selected < end;
      if (side <= 8 && (damaged || chosen || STATES[worst] === "mismatch")) important.push([x, y, STATES[worst]]);
      else drawSquare(c, x, y, side, STATES[worst], damaged, chosen);
    }
    for (const [x, y, state] of important) drawLarge(c, x + side / 2, y + side / 2, state);
    const last = from + count - 1;
    get("map-range").textContent = `Chunks ${number(from)} to ${number(last)} of ${number(states.length)}`
      + (per > 1 ? `, ${per} in each square` : "");
    get("map-in").disabled = count <= FEWEST;
    get("map-all").disabled = count === states.length;
    get("map-out").disabled = count === states.length;
    get("map-back").disabled = from === 0;
    get("map-next").disabled = from + count >= states.length;
    get("map-damage").disabled = firstDamage() < 0;
  }

  /* Each state also has its own shape, because red, orange and green look
     alike to some people: solid, crossed, hollow, half filled. */
  function drawSquare(c, x, y, side, state, damaged, chosen) {
    c.fillStyle = c.strokeStyle = COLORS[state];
    const line = side > 8 ? 2 : 1;
    if (state === "unable") {
      c.lineWidth = line;
      c.strokeRect(x + line / 2, y + line / 2, side - line, side - line);
    } else if (state === "reading") {
      c.fillRect(x, y + Math.floor(side / 2), side, Math.ceil(side / 2));
    } else {
      c.fillRect(x, y, side, side);
    }
    if (state === "mismatch") {
      c.fillStyle = c.strokeStyle = "#FFFFFF";
      const gap = side * 0.28;
      c.lineWidth = 2;
      c.beginPath();
      c.moveTo(x + gap, y + gap); c.lineTo(x + side - gap, y + side - gap);
      c.moveTo(x + side - gap, y + gap); c.lineTo(x + gap, y + side - gap);
      c.stroke();
    }
    if (damaged) { /* the Lab's own marker: a white corner */
      const size = Math.max(3, side * 0.36);
      c.fillStyle = "#FFFFFF";
      c.beginPath();
      c.moveTo(x + side - size, y); c.lineTo(x + side, y); c.lineTo(x + side, y + size);
      c.fill();
    }
    if (chosen) {
      c.strokeStyle = "#FFFFFF";
      c.lineWidth = 1.5;
      c.strokeRect(x - 0.25, y - 0.25, side + 0.5, side + 0.5);
    }
  }

  function drawLarge(c, x, y, state) {
    const half = 6;
    const left = Math.max(0, Math.min(x - half, canvas.clientWidth - 2 * half));
    const top = Math.max(0, Math.min(y - half, canvas.clientHeight - 2 * half));
    c.fillStyle = "#FFFFFF";
    c.fillRect(left, top, 2 * half, 2 * half);
    c.fillStyle = COLORS[state];
    c.fillRect(left + 2, top + 2, 2 * half - 4, 2 * half - 4);
  }

  function legend() {
    const totals = new Array(STATES.length).fill(0);
    for (const state of states) totals[state]++;
    const items = ["pending", "reading", "matched", "mismatch", "unable"].map((name) => item(name, LABELS[name], totals[STATES.indexOf(name)]));
    items.push(item("injected", "Damaged by the Lab (L3 is not told)", injected.size));
    get("map-legend").replaceChildren(...items);
    const wrong = totals[STATES.indexOf("mismatch")];
    canvas.setAttribute("aria-label", `Chunk map: ${number(states.length)} chunks in ${number(files)} files, `
      + `${number(wrong)} with a hash mismatch. Use the arrow keys to read single chunks.`);
  }

  function item(name, label, total) {
    const node = document.createElement("li");
    const mark = document.createElement("i");
    mark.className = `mark ${name}`;
    node.append(mark, `${label}: ${number(total)}`);
    return node;
  }

  /* ---- moving around ---- */

  function view(first, length) {
    count = Math.min(states.length, Math.max(Math.min(FEWEST, states.length), Math.round(length)));
    from = Math.max(0, Math.min(states.length - count, Math.round(first)));
    hideTip();
    draw();
  }
  const middle = () => selected !== null && selected >= from && selected < from + count ? selected : from + count / 2;
  const zoom = (factor) => view(middle() - (count * factor) / 2, count * factor);

  function firstDamage() {
    for (const name of ["mismatch", "unable"]) {
      const found = states.indexOf(STATES.indexOf(name));
      if (found >= 0) return found;
    }
    return injected.size ? Math.min(...injected) : -1;
  }

  function select(chunk) {
    selected = Math.max(0, Math.min(states.length - 1, chunk));
    if (selected < from || selected >= from + count) view(selected - count / 2, count); else draw();
    showSelected();
  }

  /* ---- describing chunks ---- */

  function lines(chunk) {
    const matches = chunk.actual_sha256 === null ? "" : chunk.actual_sha256 === chunk.expected_sha256 ? "" : "corrupted";
    const seen = chunk.file_status !== null;
    return [
      ["Chunk", `${number(chunk.chunk)} of file ${chunk.file}`],
      ["Result", LABELS[chunk.state] + (chunk.file_status ? `. L3 says the file is ${chunk.file_status}` : "")],
      ["Bytes", `${number(chunk.first_byte)} to ${number(chunk.last_byte)} (${number(chunk.length)} bytes)`],
      ["SHA-256 in the manifest", chunk.expected_sha256],
      ["SHA-256 now, read by the Lab", !seen ? "shown after the check" : chunk.actual_sha256 || "cannot be read", matches],
      ["Damaged by the Lab", chunk.injected ? "yes" : null],
    ];
  }

  async function showSelected() {
    if (selected === null) { panel.hidden = true; return; }
    const wanted = selected;
    const chunk = await describe(wanted);
    if (!chunk || wanted !== selected) return;
    facts(panel, lines(chunk));
    panel.hidden = false;
  }

  function at(event) {
    const box = canvas.getBoundingClientRect();
    const column = Math.floor((event.clientX - box.left) / pitch);
    const square = Math.floor((event.clientY - box.top) / pitch) * columns + column;
    if (column < 0 || column >= columns || square < 0 || square * per >= count) return null;
    return square;
  }

  function hover(event) {
    const square = at(event);
    canvas.classList.toggle("over", square !== null);
    if (square === null) { hideTip(); return; }
    placeTip(event);
    if (square === hovered) return;
    hovered = square;
    clearTimeout(timer);
    tip.hidden = true;
    const first = from + square * per;
    if (per > 1) {
      const end = Math.min(first + per, from + count);
      const inside = Array.from(states.subarray(first, end), (state) => LABELS[STATES[state]]);
      const summary = [...new Set(inside)].map((label) => [label, inside.filter((l) => l === label).length]);
      facts(tip, [["Chunks", `${number(first)} to ${number(end - 1)}`], ...summary, ["", "Click to zoom in"]]);
      tip.hidden = false;
      placeTip(event);
      return;
    }
    timer = setTimeout(async () => {
      const chunk = await describe(first);
      if (!chunk || hovered !== square) return;
      facts(tip, lines(chunk));
      tip.hidden = false;
      placeTip(event);
    }, 80);
  }

  function placeTip(event) {
    const box = get("map-area").getBoundingClientRect();
    const x = event.clientX - box.left, y = event.clientY - box.top;
    tip.style.left = `${Math.max(0, Math.min(x + 14, box.width - tip.offsetWidth))}px`;
    tip.style.top = `${y + 18}px`;
  }
  function hideTip() { hovered = null; clearTimeout(timer); tip.hidden = true; }

  /* ---- events ---- */

  canvas.addEventListener("pointermove", (event) => { if (event.pointerType === "mouse") hover(event); });
  canvas.addEventListener("pointerleave", hideTip);
  canvas.addEventListener("click", (event) => {
    const square = at(event);
    if (square === null) return;
    const first = from + square * per;
    if (per > 1) { selected = null; panel.hidden = true; view(first + per / 2 - count / 8, count / 4); } else select(first);
  });
  canvas.addEventListener("keydown", (event) => {
    const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -columns * per, ArrowDown: columns * per }[event.key];
    if (step !== undefined) select(selected === null ? from : selected + step);
    else if (event.key === "Home") select(0);
    else if (event.key === "End") select(states.length - 1);
    else return;
    event.preventDefault();
  });
  get("map-in").addEventListener("click", () => zoom(1 / 4));
  get("map-out").addEventListener("click", () => zoom(4));
  get("map-all").addEventListener("click", () => view(0, states.length));
  get("map-back").addEventListener("click", () => view(from - count, count));
  get("map-next").addEventListener("click", () => view(from + count, count));
  get("map-damage").addEventListener("click", () => {
    const chunk = firstDamage();
    if (per > 1) view(chunk - 200, 400);
    select(chunk);
  });
  new ResizeObserver(() => draw()).observe(get("map-area"));

  return { update };
})();
