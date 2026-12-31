"use strict";
/* The chunk explorer, drawn on one canvas so that 10,000 chunks and more stay
   fast. States come from the server. A cell that stands for several chunks
   shows the worst of them, so it is green only if every one of them matched.

   source: {map(), sizes(), chunk(number)} are promises of what the API returns;
   onBytes(file, offset, replica) opens the byte comparison. */

function chunkExplorer(box, source, { onBytes, checkSeconds } = {}) {
  const STATES = ["matched", "unverified", "pending", "reading", "unable", "mismatch"]; /* best to worst */
  const LABELS = {
    matched: "Verified", unverified: "Not verified", pending: "Waiting", reading: "Being read",
    unable: "Unreadable", mismatch: "Corrupted",
  };
  const COLORS = { matched: "#3FB950", unverified: "#30363D", pending: "#6E7681", reading: "#388BFD", unable: "#DB6D28", mismatch: "#F85149" };
  const FILTERS = [["", "All chunks"], ["mismatch unable", "Corrupted or unreadable"], ["mismatch", "Corrupted"], ["unable", "Unreadable"], ["unverified pending", "Not verified"]];
  const LARGEST = 26, SMALLEST = 5, FEWEST = 8, HEIGHT = 208, LANES = 8, LANE = 26;

  let states = new Uint8Array(0), injected = new Set(), files = [], starts = [0], lengths = [], live = false;
  let shown = null, from = 0, size = 0, view = "grid", filter = "";
  let pitch = LARGEST, columns = 1, per = 1, selected = null, hovered = null, timer = 0, replica = null, details = new Map(), open = null, ready = false;

  /* ---- the pieces ---- */

  const bar = element("div", undefined, "row"), search = element("form", undefined, "row"), range = element("p", "", "mono muted small");
  const area = element("div", undefined, "map-area"), canvas = element("canvas"), tip = element("dl", undefined, "map-tip facts"), legend = element("ul", undefined, "key");
  const views = element("div", undefined, "segment");
  views.setAttribute("role", "group");
  views.setAttribute("aria-label", "View");
  for (const [id, text, title] of [["grid", "Grid", "Every chunk has the same size"], ["bytes", "Byte range", "The width of a chunk is its real length"]]) {
    const b = element("button", text);
    b.type = "button";
    b.title = title;
    b.setAttribute("aria-pressed", id === view);
    b.addEventListener("click", () => { view = id; for (const n of views.children) n.setAttribute("aria-pressed", n === b); hideTip(); draw(); });
    views.append(b);
  }
  const back = button("Back", "sm", () => window_(from - size, size)), next = button("Next", "sm", () => window_(from + size, size));
  const zoomIn = button("Zoom in", "sm", () => zoom(1 / 2)), zoomOut = button("Zoom out", "sm", () => zoom(2));
  const all = button("Show all", "sm", () => window_(0, total()));
  const damage = button("Next damage", "sm", nextDamage);
  const pick = element("select", undefined, "auto sm-input");
  pick.setAttribute("aria-label", "Which chunks to show");
  pick.append(...FILTERS.map(([value, text]) => new Option(text, value)));
  pick.addEventListener("change", () => { filter = pick.value; applyFilter(); window_(0, total()); });
  const kind = element("select", undefined, "auto sm-input");
  kind.setAttribute("aria-label", "Search for");
  kind.append(new Option("Chunk number", "chunk"), new Option("Byte offset", "offset"));
  const file = element("select", undefined, "auto sm-input");
  file.setAttribute("aria-label", "In which file");
  file.hidden = true;
  const field = element("input", undefined, "auto sm-input");
  field.type = "text";
  field.size = 10;
  field.setAttribute("aria-label", "Number to find");
  kind.addEventListener("change", () => { file.hidden = kind.value !== "offset" || files.length < 2; });
  search.append(kind, field, file, element("button", "Find", "btn sm"));
  bar.append(views, pick, back, next, zoomOut, zoomIn, all, damage, search);
  canvas.tabIndex = 0;
  canvas.setAttribute("role", "img");
  tip.hidden = true;
  area.append(canvas, tip);
  legend.style.marginTop = ".6rem";
  range.style.margin = ".5rem 0 .4rem";
  box.replaceChildren(bar, range, area, legend);

  /* ---- data ---- */

  const total = () => shown ? shown.length : states.length;
  const chunkAt = (place) => shown ? shown[place] : place;
  const placeOf = (chunk) => shown ? shown.indexOf(chunk) : chunk;

  async function load({ running = false, fresh = false } = {}) {
    const map = await source.map();
    if (fresh || map.total !== states.length || map.replica !== replica) {
      const sizes = await source.sizes();
      files = sizes.files;
      lengths = sizes.lengths;
      starts = new Float64Array(lengths.length + 1);
      lengths.forEach((n, i) => { starts[i + 1] = starts[i] + n; });
      file.replaceChildren(...files.slice(0, 1000).map((f, n) => new Option(f.file, n)));
      file.hidden = kind.value !== "offset" || files.length < 2;
      states = new Uint8Array(0);
      selected = null;
    }
    const first = states.length !== map.total;
    states = new Uint8Array(map.total);
    replica = map.replica;
    live = running;
    let at = 0;
    for (const [name, length] of map.runs) {
      states.fill(STATES.indexOf(name === "pending" && !running ? "unverified" : name), at, at + length);
      at += length;
    }
    injected = new Set(map.injected);
    details = new Map();
    ready = true;
    applyFilter();
    if (first || size === 0) { from = 0; size = total(); }
    from = Math.max(0, Math.min(from, total() - size));
    size = Math.min(size, total());
    drawLegend();
    draw();
    if (open && !running) inspect(open);
    return map;
  }

  function applyFilter() {
    if (!filter) { shown = null; return; }
    const wanted = new Set(filter.split(" ").map((name) => STATES.indexOf(name)));
    shown = [];
    states.forEach((state, n) => { if (wanted.has(state)) shown.push(n); });
  }

  async function describe(chunk) {
    if (!details.has(chunk)) {
      const asked = details;
      const found = await source.chunk(chunk).catch(() => null);
      if (!found) return null;
      asked.set(chunk, found);
    }
    return details.get(chunk) || null;
  }

  /* ---- drawing ---- */

  function draw() {
    const width = canvas.clientWidth;
    if (!ready || !width) return;
    const empty = !total();
    if (view === "grid") layout(width);
    canvas.style.height = `${empty ? 40 : view === "bytes" ? LANES * LANE : Math.ceil(size / per / columns) * pitch}px`;
    const scale = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(canvas.clientHeight * scale);
    const c = canvas.getContext("2d");
    c.scale(scale, scale);
    if (empty) {
      c.fillStyle = "#8B949E";
      c.font = "13px Inter, sans-serif";
      c.fillText(filter ? "No chunk is in this state." : "These files are empty, so they have no chunks.", 0, 24);
    } else if (view === "grid") drawGrid(c); else drawBytes(c, width);
    const last = from + size - 1;
    range.textContent = empty ? "" : (shown ? `${count(shown.length)} of ${several(states.length, "chunk")} shown` : `Chunks ${count(from)} to ${count(last)} of ${count(states.length)}`)
      + (view === "bytes" ? `, ${amount(starts[chunkAt(last) + 1] - starts[chunkAt(from)])}, widths to scale` : per > 1 ? `, ${count(per)} chunks in each cell` : "");
    zoomIn.disabled = size <= FEWEST;
    zoomOut.disabled = all.disabled = size === total();
    back.disabled = from === 0;
    next.disabled = from + size >= total();
    damage.disabled = !states.some((s) => s >= STATES.indexOf("unable")) && !injected.size;
  }

  function layout(width) {
    for (pitch = LARGEST; pitch >= SMALLEST; pitch--) {
      columns = Math.max(1, Math.floor(width / pitch));
      if (columns * Math.floor(HEIGHT / pitch) >= size) { per = 1; return; }
    }
    pitch = SMALLEST;
    columns = Math.max(1, Math.floor(width / pitch));
    per = Math.ceil(size / (columns * Math.floor(HEIGHT / pitch)));
  }

  function worst(first, end) {
    let state = 0, damaged = false, chosen = false;
    for (let place = first; place < end; place++) {
      const chunk = chunkAt(place);
      if (states[chunk] > state) state = states[chunk];
      if (injected.has(chunk)) damaged = true;
      if (chunk === selected) chosen = true;
    }
    return { state: STATES[state], damaged, chosen };
  }

  function drawGrid(c) {
    const side = pitch - (pitch > 8 ? 2 : 1), important = []; /* too small to notice: drawn last, and larger */
    for (let cell = 0; cell * per < size; cell++) {
      const first = from + cell * per, { state, damaged, chosen } = worst(first, Math.min(first + per, from + size));
      const x = (cell % columns) * pitch, y = Math.floor(cell / columns) * pitch;
      if (side <= 8 && (damaged || chosen || state === "mismatch")) important.push([x, y, state]);
      else drawCell(c, x, y, side, side, state, damaged, chosen);
    }
    for (const [x, y, state] of important) {
      const left = Math.max(0, Math.min(x + side / 2 - 6, canvas.clientWidth - 12)), top = Math.max(0, Math.min(y + side / 2 - 6, canvas.clientHeight - 12));
      c.fillStyle = "#FFFFFF";
      c.fillRect(left, top, 12, 12);
      c.fillStyle = COLORS[state];
      c.fillRect(left + 2, top + 2, 8, 8);
    }
  }

  /* Each state also has its own shape, because red, orange and green look
     alike to some people: solid, crossed, hollow, half filled. */
  function drawCell(c, x, y, w, h, state, damaged, chosen) {
    c.fillStyle = c.strokeStyle = COLORS[state];
    const line = Math.min(w, h) > 8 ? 2 : 1;
    if (state === "unable" && w > 4) {
      c.lineWidth = line;
      c.strokeRect(x + line / 2, y + line / 2, w - line, h - line);
    } else if (state === "reading") {
      c.fillStyle = "#1B3A63";
      c.fillRect(x, y, w, h);
      c.fillStyle = COLORS.reading;
      c.fillRect(x, y + Math.floor(h / 2), w, Math.ceil(h / 2));
    } else {
      c.fillRect(x, y, w, h);
    }
    if (state === "mismatch" && w > 8) {
      const s = Math.min(w, h) * 0.22, mx = x + w / 2, my = y + h / 2;
      c.strokeStyle = "#FFFFFF";
      c.lineWidth = 2;
      c.beginPath();
      c.moveTo(mx - s, my - s); c.lineTo(mx + s, my + s);
      c.moveTo(mx + s, my - s); c.lineTo(mx - s, my + s);
      c.stroke();
    }
    if (damaged) { /* the Lab's own marker: a white corner */
      const s = Math.max(3, Math.min(w, h) * 0.36);
      c.fillStyle = "#FFFFFF";
      c.beginPath();
      c.moveTo(x + w - s, y); c.lineTo(x + w, y); c.lineTo(x + w, y + s);
      c.fill();
    }
    if (chosen) {
      c.strokeStyle = "#FFFFFF";
      c.lineWidth = 2;
      c.strokeRect(x + 1, y + 1, Math.max(1, w - 2), h - 2);
    }
  }

  /* The bytes of the shown chunks run through the lanes like lines of text. */
  function bytesWindow() {
    const low = starts[chunkAt(from)], high = starts[chunkAt(from + size - 1) + 1];
    return { low, high, lane: (high - low) / LANES };
  }

  function drawBytes(c, width) {
    const { low, high, lane } = bytesWindow(), wanted = shown ? new Set(shown) : null;
    c.fillStyle = "#0D1117";
    for (let n = 0; n < LANES; n++) c.fillRect(0, n * LANE, width, LANE - 5);
    /* Chunks thinner than a pixel share it; the worst state wins. */
    const pixel = lane / width, columnsState = new Map(), marks = [];
    for (let chunk = chunkAt(from); chunk <= chunkAt(from + size - 1); chunk++) {
      const seen = !wanted || wanted.has(chunk);
      let start = starts[chunk];
      const end = starts[chunk + 1];
      while (start < end) {
        const n = Math.min(LANES - 1, Math.floor((start - low) / lane)), stop = n === LANES - 1 ? end : Math.min(end, low + (n + 1) * lane);
        const x = (start - low - n * lane) / pixel, w = (stop - start) / pixel, y = n * LANE;
        if (w >= 2) {
          if (seen) drawCell(c, x, y, Math.max(1, w - 1), LANE - 5, STATES[states[chunk]], injected.has(chunk) && w > 6, chunk === selected);
          else { c.fillStyle = "#1A212B"; c.fillRect(x, y, w - 1, LANE - 5); }
        } else if (seen) {
          const key = n * width * 2 + Math.floor(x);
          columnsState.set(key, Math.max(columnsState.get(key) ?? 0, states[chunk]));
        }
        if (seen && w < 6 && (STATES[states[chunk]] === "mismatch" || injected.has(chunk) || chunk === selected)) marks.push([x + w / 2, y, STATES[states[chunk]]]);
        if (stop <= start) break;
        start = stop;
      }
    }
    for (const [key, state] of columnsState) {
      c.fillStyle = COLORS[STATES[state]];
      c.fillRect(key % (width * 2), Math.floor(key / (width * 2)) * LANE, 1, LANE - 5);
    }
    for (const [x, y, state] of marks) {
      c.fillStyle = "#FFFFFF";
      c.fillRect(Math.max(0, x - 3), y - 1, 6, LANE - 3);
      c.fillStyle = COLORS[state];
      c.fillRect(Math.max(0, x - 2), y, 4, LANE - 5);
    }
  }

  function drawLegend() {
    const sums = new Array(STATES.length).fill(0);
    for (const state of states) sums[state]++;
    const item = (name, text) => { const node = element("li"); node.append(element("span", undefined, `mark ${name}`), text); return node; };
    const names = ["matched", "mismatch", "unable", "reading", "pending", "unverified"].filter((name) => live || !["reading", "pending"].includes(name));
    legend.replaceChildren(...names.map((name) => item(name, `${LABELS[name]} ${count(sums[STATES.indexOf(name)])}`)),
      ...(injected.size ? [item("injected", `Damaged by the Lab ${count(injected.size)} (L3 is not told)`)] : []),
      item("sampled", "Sampled (L2, not implemented)"));
    canvas.setAttribute("aria-label", `Chunk map: ${several(states.length, "chunk")} in ${several(files.length, "file")}, `
      + `${count(sums[STATES.indexOf("mismatch")])} corrupted. Arrow keys choose a chunk, Enter opens it, plus and minus zoom.`);
  }

  /* ---- moving around ---- */

  function window_(first, length) {
    size = Math.min(total(), Math.max(Math.min(FEWEST, total()), Math.round(length)));
    from = Math.max(0, Math.min(total() - size, Math.round(first)));
    hideTip();
    draw();
  }
  function zoom(factor, about) {
    const chosen = selected === null ? -1 : placeOf(selected);
    const middle = about ?? (chosen >= from && chosen < from + size ? chosen : from + size / 2);
    const share = size ? (middle - from) / size : 0.5;
    window_(middle - size * factor * share, size * factor);
  }
  function select(chunk, inspectIt) {
    chunk = Math.max(0, Math.min(states.length - 1, chunk));
    if (placeOf(chunk) < 0) { filter = pick.value = ""; applyFilter(); }
    selected = chunk;
    const place = placeOf(chunk);
    if (place < from || place >= from + size) window_(place - size / 2, size); else draw();
    if (inspectIt || open) inspect(chunk);
  }
  function nextDamage() {
    const bad = [];
    states.forEach((state, n) => { if (state >= STATES.indexOf("unable")) bad.push(n); });
    const places = bad.length ? bad : [...injected].sort((a, b) => a - b);
    const chunk = places.find((n) => selected === null || n > selected) ?? places[0];
    if (chunk === undefined) return;
    if (per > 1 && view === "grid" || size > 400) window_(placeOf(chunk) - 100, 200);
    select(chunk, true);
  }
  search.addEventListener("submit", (event) => {
    event.preventDefault();
    const value = Number(field.value.trim().replaceAll(",", ""));
    if (!field.value.trim() || !Number.isSafeInteger(value) || value < 0) { toast("Enter a whole number, such as 120 or 0x1F400", "WARNING"); return; }
    let chunk = value;
    if (kind.value === "offset") {
      const f = files[Number(file.value) || 0];
      if (!f || value >= f.size) { toast(f ? `This file ends at byte ${count(f.size - 1)}` : "There are no chunks", "WARNING"); return; }
      const wanted = starts[f.first] + value;
      let low = f.first, high = states.length - 1;
      while (low < high) { const mid = (low + high + 1) >> 1; if (starts[mid] <= wanted) low = mid; else high = mid - 1; }
      chunk = low;
    } else if (chunk >= states.length) { toast(`The last chunk is ${count(states.length - 1)}`, "WARNING"); return; }
    if (size > 400) window_(placeOf(chunk) - 100, 200);
    select(chunk, true);
  });

  /* ---- describing chunks ---- */

  const name = (state) => LABELS[state === "pending" && !live ? "unverified" : state];
  function summary(d) {
    return [["Chunk", `${count(d.number)} (${count(d.chunk + 1)} of ${count(d.chunks_in_file)} in its file)`], ["File", d.file], ["State", name(d.state), statusClass(d.state)],
      ["Bytes", `${count(d.first_byte)} to ${count(d.last_byte)}`], ["Length", exactly(d.length)]];
  }
  const statusClass = (state) => ({ matched: "healthy", mismatch: "corrupted", unable: "warning", reading: "info" })[state] || "";

  async function inspect(chunk) {
    const d = await describe(chunk);
    if (!d) { toast("This chunk cannot be described now", "WARNING"); return; }
    const list = facts(element("dl", undefined, "facts"), [
      ...summary(d), ["L3's status for the file", d.file_status, statusStyle(d.file_status || "")],
      ["Replica", REPLICA[d.replica]], ["Damaged by the Lab", d.injected ? "yes; L3 was not told" : null],
    ]);
    const hashes = facts(element("dl", undefined, "facts"), [
      ["Expected", hash(d.expected_sha256)], ["Now", d.actual_sha256 ? hash(d.actual_sha256) : d.file_status ? "the bytes cannot be read" : "shown after the check",
        d.actual_sha256 && d.actual_sha256 !== d.expected_sha256 ? "corrupted" : ""],
    ]);
    const f = files.find((x) => x.file === d.file), strip = element("div", undefined, "map-area"), W = 600;
    const drawing = charts.svg("svg", { viewBox: `0 0 ${W} 34`, width: "100%", role: "img", "aria-label": "Where this chunk is in its file" });
    drawing.append(charts.svg("rect", { x: 0, y: 4, width: W, height: 14, fill: "#30363D" }),
      charts.svg("rect", { x: Math.min(W - 3, W * d.first_byte / f.size), y: 1, width: Math.max(3, W * d.length / f.size), height: 20, fill: COLORS[d.state === "pending" ? "pending" : d.state] }),
      charts.svg("text", { x: 0, y: 32, class: "muted", fill: "#8B949E", "font-size": 11 }, "0"),
      charts.svg("text", { x: W, y: 32, fill: "#8B949E", "font-size": 11, "text-anchor": "end" }, amount(f.size)));
    strip.append(drawing);
    const took = checkSeconds?.(d.replica);
    const tools = element("div", undefined, "row");
    const before = button("Previous chunk", "sm", () => select(d.number - 1, true)), after = button("Next chunk", "sm", () => select(d.number + 1, true));
    before.disabled = d.number === 0;
    after.disabled = d.number === states.length - 1;
    tools.append(before, after);
    if (onBytes) tools.append(button("Compare bytes", "sm primary", () => onBytes(d.file, d.first_byte, d.replica)));
    const parts = [tools, list, element("h3", "SHA-256 of this chunk"), hashes, element("h3", "Region of the file"), strip,
      element("p", (took ? `The whole check took ${duration(took)}. ` : "") + "L3 does not time single chunks. FastCDC chose the boundaries from the content, so lengths differ.", "note")];
    if (open === null) {
      const made = drawer(`Chunk ${count(chunk)}`, parts);
      open = chunk;
      new MutationObserver((_, watch) => { if (!made.node.isConnected) { open = null; watch.disconnect(); } }).observe(document.body, { childList: true });
      inspect.body = made.body;
      inspect.title = made.node.querySelector("h2");
    } else {
      open = chunk;
      inspect.title.textContent = `Chunk ${count(chunk)}`;
      inspect.body.replaceChildren(...parts);
    }
  }
  function hash(text) {
    const line = element("span"), copy = button("", "quiet sm square", () => copyText(text));
    copy.append(icon("copy"));
    copy.setAttribute("aria-label", "Copy this hash");
    copy.title = "Copy";
    line.append(text, " ", copy);
    return line;
  }

  /* Returns [first place, end place] under the pointer. */
  function at(event) {
    const frame = canvas.getBoundingClientRect(), x = event.clientX - frame.left, y = event.clientY - frame.top;
    if (!total() || x < 0 || y < 0 || x >= frame.width || y >= frame.height) return null;
    if (view === "bytes") {
      const { low, high, lane } = bytesWindow(), n = Math.floor(y / LANE);
      if (n >= LANES || y % LANE > LANE - 5) return null;
      const byte = Math.min(high - 1, low + (n + x / frame.width) * lane);
      let a = chunkAt(from), b = chunkAt(from + size - 1);
      while (a < b) { const mid = (a + b + 1) >> 1; if (starts[mid] <= byte) a = mid; else b = mid - 1; }
      const place = placeOf(a);
      return place < 0 ? null : [place, place + 1];
    }
    const column = Math.floor(x / pitch), cell = Math.floor(y / pitch) * columns + column;
    if (column >= columns || cell * per >= size) return null;
    return [from + cell * per, Math.min(from + (cell + 1) * per, from + size)];
  }

  function hover(event) {
    const found = at(event);
    canvas.classList.toggle("over", found !== null);
    if (!found) { hideTip(); return; }
    placeTip(event);
    if (found[0] === hovered) return;
    hovered = found[0];
    clearTimeout(timer);
    tip.hidden = true;
    if (found[1] - found[0] > 1) {
      const inside = {};
      for (let place = found[0]; place < found[1]; place++) { const s = LABELS[STATES[states[chunkAt(place)]]]; inside[s] = (inside[s] || 0) + 1; }
      facts(tip, [["Chunks", `${count(chunkAt(found[0]))} to ${count(chunkAt(found[1] - 1))}`], ...Object.entries(inside).map(([s, n]) => [s, count(n)]), ["Click", "to zoom in"]]);
      tip.hidden = false;
      placeTip(event);
      return;
    }
    timer = setTimeout(async () => {
      const d = await describe(chunkAt(found[0]));
      if (!d || hovered !== found[0]) return;
      facts(tip, [...summary(d), ["Expected SHA-256", `${d.expected_sha256.slice(0, 16)}…`], ["SHA-256 now", d.actual_sha256 ? `${d.actual_sha256.slice(0, 16)}…` : null, d.actual_sha256 !== d.expected_sha256 ? "corrupted" : ""]]);
      tip.hidden = false;
      placeTip(event);
    }, 80);
  }
  function placeTip(event) {
    const frame = area.getBoundingClientRect();
    tip.style.left = `${Math.max(0, Math.min(event.clientX - frame.left + 14, frame.width - tip.offsetWidth))}px`;
    tip.style.top = `${event.clientY - frame.top + 18}px`;
  }
  function hideTip() { hovered = null; clearTimeout(timer); tip.hidden = true; }

  /* ---- events ---- */

  let grip = null;
  canvas.addEventListener("pointerdown", (event) => { grip = { x: event.clientX, y: event.clientY, from, moved: false }; });
  canvas.addEventListener("pointermove", (event) => {
    if (grip && event.buttons) { /* drag to pan */
      const wide = canvas.clientWidth, rows = view === "grid" ? canvas.clientHeight / pitch : LANES;
      const cells = view === "grid" ? size / Math.max(1, rows) : size / LANES;
      const by = (event.clientX - grip.x) / wide * cells + Math.round((event.clientY - grip.y) / (view === "grid" ? pitch : LANE)) * cells;
      if (Math.hypot(event.clientX - grip.x, event.clientY - grip.y) > 6) grip.moved = true;
      if (grip.moved && size < total()) window_(grip.from - by, size);
    } else if (event.pointerType === "mouse") hover(event);
  });
  canvas.addEventListener("pointerleave", () => { grip = null; hideTip(); });
  canvas.addEventListener("click", (event) => {
    const moved = grip?.moved, found = at(event);
    grip = null;
    if (moved || !found) return;
    if (found[1] - found[0] > 1) window_((found[0] + found[1]) / 2 - size / 8, size / 4); else select(chunkAt(found[0]), true);
  });
  canvas.addEventListener("wheel", (event) => {
    if (!event.ctrlKey) return; /* plain scrolling moves the page */
    event.preventDefault();
    zoom(event.deltaY < 0 ? 1 / 1.5 : 1.5, at(event)?.[0]);
  }, { passive: false });
  canvas.addEventListener("keydown", (event) => {
    const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -columns * per, ArrowDown: columns * per }[event.key];
    if (step !== undefined) {
      const place = selected === null || placeOf(selected) < 0 ? from : placeOf(selected) + step;
      if (total()) select(chunkAt(Math.max(0, Math.min(total() - 1, place))));
    } else if (event.key === "Home") select(chunkAt(0));
    else if (event.key === "End") select(chunkAt(total() - 1));
    else if (event.key === "Enter" && selected !== null) inspect(selected);
    else if (event.key === "+" || event.key === "=") zoom(1 / 2);
    else if (event.key === "-") zoom(2);
    else return;
    event.preventDefault();
  });
  new ResizeObserver(() => draw()).observe(area);

  return { load, nextDamage };
}
