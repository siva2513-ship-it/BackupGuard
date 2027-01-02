"use strict";
/* Shows one file: the original beside the stored copy, as a preview or as bytes.
   Previews are what the browser really makes of the bytes; nothing is drawn to
   look damaged. ``where`` is {dataset} for a lasting backup or {} for the experiment. */

function contentView(box, { name, where = {}, copies, findings = [], injected = null, fault = null }) {
  const ROW = 16, ROWS = 24, PAGE = ROW * ROWS;
  let side = copies[0], offset = 0, mode = "preview", first = null, compared = null, turn = 0;
  const query = (more = {}) => new URLSearchParams({ name, ...where, ...more });
  const bar = element("div", undefined, "row"), body = element("div", undefined, "stack");
  const segment = element("div", undefined, "segment"), choose = element("div", undefined, "segment");
  segment.setAttribute("role", "group");
  segment.setAttribute("aria-label", "How to show the file");
  for (const [id, text] of [["preview", "Preview"], ["bytes", "Compare bytes"]]) {
    const b = element("button", text);
    b.type = "button";
    b.dataset.mode = id;
    b.addEventListener("click", () => { mode = id; show(); });
    segment.append(b);
  }
  choose.setAttribute("role", "group");
  choose.setAttribute("aria-label", "Which backup");
  for (const kind of copies) {
    const b = element("button", REPLICA[kind]);
    b.type = "button";
    b.dataset.side = kind;
    b.addEventListener("click", () => { side = kind; compared = null; show(); });
    choose.append(b);
  }
  bar.append(segment, ...(copies.length > 1 ? [choose] : []));
  body.style.marginTop = ".6rem";
  box.replaceChildren(bar, body);

  function show() {
    for (const b of segment.children) b.setAttribute("aria-pressed", b.dataset.mode === mode);
    for (const b of choose.children) b.setAttribute("aria-pressed", b.dataset.side === side);
    turn++;
    if (mode === "preview") preview(); else bytes();
  }

  /* ---- previews ---- */

  async function preview() {
    const mine = turn, sides = element("div", undefined, "sides");
    const note = element("p", "", "note");
    body.replaceChildren(sides, note);
    const link = { scale: 1, x: 0, y: 0, images: [] };
    const panes = [["original", "Original file"], ...(side ? [[side, `Backup file, ${REPLICA[side]}`]] : [])];
    const results = await Promise.all(panes.map(async ([which, title]) => {
      const pane = element("section", undefined, "pane"), head = element("header", title), view = element("div", undefined, "view");
      pane.append(head, view);
      sides.append(pane);
      view.append(element("p", "Reading…"));
      try {
        const info = await labGet(`/api/preview/${which}?${query()}`);
        head.append(element("span", amount(info.size), "mono muted push"));
        const ok = await draw(view, which, info, link);
        return { ok, kind: info.kind };
      } catch (error) {
        view.replaceChildren(element("p", error.message, "problem"));
        return { ok: false };
      }
    }));
    if (mine !== turn) return;
    const visual = ["image", "video", "audio", "pdf"].includes(results[0].kind);
    const damaged = findings.some((f) => f.status !== "VERIFIED");
    if (results.every((r) => r.ok) && visual) {
      note.textContent = (damaged ? "L3 found that these bytes differ, even if both sides look the same. " : "")
        + "Looking the same does not prove that every byte is the same: one changed bit is often invisible. Compare the bytes or run L3 to know.";
    } else if (results[0].ok && results[1] && !results[1].ok) {
      note.textContent = "The backup file cannot be shown. This is the browser's real answer, not a drawn effect.";
    }
    if (link.images.length) {
      const tools = element("div", undefined, "row");
      const zoom = (factor) => { link.scale = Math.min(32, Math.max(1, link.scale * factor)); if (link.scale === 1) link.x = link.y = 0; move(link); };
      tools.append(button("Zoom in", "sm", () => zoom(1.5)), button("Zoom out", "sm", () => zoom(1 / 1.5)), button("Fit", "sm", () => { link.scale = 1; zoom(1); }),
        element("span", "Drag to move. Both sides move together.", "muted small"));
      body.insertBefore(tools, note);
    }
  }

  function move(link) {
    for (const image of link.images) {
      image.style.transform = `translate(${link.x}px, ${link.y}px) scale(${link.scale})`;
      image.style.imageRendering = link.scale > 4 ? "pixelated" : "auto";
    }
  }

  function draw(view, which, info, link) {
    const source = `/api/content/${which}?${query()}`;
    const fail = (what) => { view.replaceChildren(element("p", `The browser cannot ${what} this file. It may be damaged, or in a format this browser does not know.`, "problem")); return false; };
    if (info.size === 0) { view.replaceChildren(element("p", "This file is empty.")); return true; }
    if (info.kind === "image") return new Promise((done) => {
      const image = new Image();
      image.alt = `${name}, ${which}`;
      image.draggable = false;
      image.onload = () => {
        view.replaceChildren(image);
        link.images.push(image);
        view.addEventListener("wheel", (event) => {
          event.preventDefault();
          const next = Math.min(32, Math.max(1, link.scale * (event.deltaY < 0 ? 1.2 : 1 / 1.2)));
          const frame = view.getBoundingClientRect(), px = event.clientX - frame.left - image.offsetLeft, py = event.clientY - frame.top - image.offsetTop;
          link.x = px - (px - link.x) * next / link.scale;
          link.y = py - (py - link.y) * next / link.scale;
          link.scale = next;
          if (next === 1) link.x = link.y = 0;
          move(link);
        }, { passive: false });
        view.addEventListener("pointerdown", (event) => view.setPointerCapture(event.pointerId));
        view.addEventListener("pointermove", (event) => { if (event.buttons) { link.x += event.movementX; link.y += event.movementY; move(link); } });
        done(true);
      };
      image.onerror = () => done(fail("draw"));
      image.src = source;
    });
    if (info.kind === "video" || info.kind === "audio") return new Promise((done) => {
      const media = document.createElement(info.kind);
      media.controls = true;
      media.preload = "metadata";
      media.addEventListener("loadedmetadata", () => done(true), { once: true });
      media.addEventListener("error", () => done(fail("play")), { once: true });
      media.src = source;
      view.replaceChildren(media);
    });
    if (info.kind === "pdf") {
      const frame = document.createElement("iframe");
      frame.title = `${name}, ${which}`;
      frame.src = source;
      view.replaceChildren(frame);
      return true;
    }
    if (info.kind === "archive") return labGet(`/api/archive/${which}?${query()}`).then((a) => {
      const sheet = element("div", undefined, "sheet"), t = element("table"), tbody = element("tbody");
      table(tbody, a.entries.map((e) => [e.name, amount(e.size)]));
      t.append(element("caption", `${several(a.count, "entry").replace("entrys", "entries")}, ${amount(a.unpacked)} unpacked. Nothing was unpacked.`, "muted small"), tbody);
      sheet.append(t);
      view.replaceChildren(sheet);
      return true;
    });
    return labGet(`/api/text/${which}?${query()}`).then((t) => {
      if (info.kind === "binary") {
        view.replaceChildren(element("p", "There is no preview for this kind of file. Use Compare bytes."));
        return true;
      }
      let node;
      if (info.kind === "csv") {
        node = element("div", undefined, "sheet");
        const grid = element("table"), rows = t.text.split(/\r?\n/).slice(0, 200).filter(Boolean);
        const split = name.toLowerCase().endsWith("tsv") ? "\t" : ",";
        grid.append(...rows.map((line) => { const tr = element("tr"); tr.append(...cut(line, split).map((c) => element("td", c))); return tr; }));
        node.append(grid);
      } else {
        node = element("pre", t.text);
      }
      if (t.length < t.size) node.append(element("div", `The first ${amount(t.length)} of ${amount(t.size)}.`, "muted small"));
      view.replaceChildren(node);
      return true;
    });
  }

  function cut(line, split) {
    const found = [""];
    let quoted = false;
    for (const c of line) {
      if (c === '"') quoted = !quoted;
      else if (c === split && !quoted) found.push("");
      else found[found.length - 1] += c;
    }
    return found;
  }

  /* ---- bytes ---- */

  const decode = (text) => Uint8Array.from(atob(text), (c) => c.charCodeAt(0));
  const damaged = findings.find((f) => f.chunk_id && f.key);
  const reported = damaged ? damaged.byte_range.split(",").map((r) => r.split("-").map(Number)) : [];

  async function bytes(chosen) {
    if (!side) { body.replaceChildren(element("p", "There is no backup to compare with yet.", "muted")); return; }
    const mine = turn;
    let data;
    try { data = await labGet(`/api/bytes/${side}?${query({ offset, length: PAGE })}`); } catch (error) {
      body.replaceChildren(element("p", error.message, "problem"));
      return;
    }
    if (mine !== turn) return;
    const a = decode(data.original.data), b = decode(data.copy.data);
    const size = Math.max(data.original.size || 0, data.copy.size || 0);
    const differ = [];
    for (let n = 0; n < Math.max(a.length, b.length); n++) if (a[n] !== b[n]) differ.push(n);
    if (chosen === undefined || chosen === null) chosen = differ.length ? offset + differ[0] : offset;

    const tools = element("form", undefined, "row"), field = element("input", undefined, "auto sm-input");
    field.type = "text"; field.size = 14; field.value = String(chosen);
    field.setAttribute("aria-label", "Offset, decimal or 0x");
    field.title = "Decimal, or hexadecimal starting with 0x";
    const jump = (to) => { offset = Math.max(0, Math.min(Math.floor(Math.max(0, size - 1) / ROW) * ROW, Math.floor(to / ROW) * ROW - 4 * ROW)); offset = Math.max(0, offset); turn++; bytes(to); };
    const look = (text, action, off) => { const n = button(text, "sm", action); n.disabled = off; return n; };
    const go = element("button", "Go to offset", "btn sm");
    tools.addEventListener("submit", (event) => {
      event.preventDefault();
      const to = Number(field.value.replaceAll(",", ""));
      if (Number.isSafeInteger(to) && to >= 0 && to < Math.max(1, size)) jump(to);
      else toast(`Enter an offset from 0 to ${count(Math.max(0, size - 1))}`, "WARNING");
    });
    const status = element("span", "", "muted small");
    status.setAttribute("role", "status");
    tools.append(look("Previous page", () => { offset = Math.max(0, offset - PAGE); turn++; bytes(); }, offset === 0),
      look("Next page", () => { offset += PAGE; turn++; bytes(); }, offset + PAGE >= size),
      field, go,
      look("Previous difference", () => search("previous", chosen), false), look("Next difference", () => search("next", chosen + 1), false), status);

    async function search(direction, start) {
      const here = turn;
      status.textContent = "Comparing…";
      try {
        for (;;) {
          const r = await labGet(`/api/difference/${side}?${query({ start, direction })}`);
          if (here !== turn) return;
          if (r.found !== null) { compared = r.found; jump(r.found); return; }
          if (r.finished) { status.textContent = direction === "next" ? "No difference after this byte." : "No difference before this byte."; return; }
          start = r.continue_at;
          status.textContent = `Compared up to byte ${count(start)}…`;
        }
      } catch (error) { status.textContent = error.message; }
    }

    const grid = element("table"), rows = element("tbody"), head = element("tr");
    head.append(...["Offset", "Original file", "Text", `Backup file`, "Text"].map((t, n) => { const th = element("th", t, n === 3 ? "other" : ""); th.scope = "col"; return th; }));
    const starts = new Map(data.chunks.map((c) => [c.offset, c.chunk]));
    const inReported = (at) => reported.some(([f, l]) => f <= at && at <= l);
    for (let row = 0; row < Math.max(a.length, b.length, 1); row += ROW) {
      const tr = element("tr"), at = offset + row;
      let edge = null;
      for (let n = 0; n < ROW; n++) if (starts.has(at + n)) edge = starts.get(at + n);
      if (edge !== null) { tr.className = "edge"; tr.title = `Chunk ${edge} starts in this row`; }
      tr.append(element("td", at.toString(16).toUpperCase().padStart(10, "0") + (edge === null ? "" : `  chunk ${edge}`), "off"));
      for (const [own, other, kind] of [[a, b, "was"], [b, a, "other"]]) {
        const codes = element("td", undefined, kind), text = element("td");
        for (let n = row; n < row + ROW; n++) {
          const value = own[n], code = value === undefined ? "  " : hex(value);
          const sign = value === undefined ? " " : value >= 32 && value < 127 ? String.fromCharCode(value) : ".";
          const changed = value !== other[n] && value !== undefined;
          let mark = changed ? element("b", code) : document.createTextNode(code);
          if (kind === "other" && inReported(offset + n)) { const u = element("u"); u.append(mark); mark = u; }
          codes.append(mark, (n + 1) % 8 ? " " : "  ");
          text.append(changed ? element("b", sign) : sign);
        }
        tr.append(codes, text);
      }
      tr.addEventListener("click", () => detail(at));
      rows.append(tr);
    }
    grid.append(head, rows);
    const hexBox = element("div", undefined, "hex pane");
    hexBox.tabIndex = 0;
    hexBox.setAttribute("aria-label", "Bytes of both files");
    hexBox.append(grid);

    const facing = element("div", undefined, "sides"), three = element("dl", undefined, "facts");
    function detail(at) {
      const n = at - offset, x = a[n], y = b[n];
      const bits = x !== undefined && y !== undefined ? [...Array(8).keys()].filter((bit) => ((x ^ y) >> bit) & 1) : [];
      const left = element("div", undefined, "stack");
      left.append(element("p", `Byte at offset ${count(at)} (0x${at.toString(16).toUpperCase()})`, "small"));
      for (const [title, value, kind] of [["Original", x, ""], ["Backup", y, "after"]]) {
        const line = element("div", undefined, "row"), cells = element("span", undefined, `bits ${kind}`);
        for (let bit = 7; bit >= 0; bit--) cells.append(element("span", value === undefined ? "" : (value >> bit) & 1, bits.includes(bit) ? "changed" : ""));
        const label = element("span", title, "muted small"); label.style.width = "3.6rem";
        line.append(label, cells, element("span", value === undefined ? "no byte here" : `0x${hex(value)}`, "mono"));
        left.append(line);
      }
      left.append(element("p", bits.length ? `${several(bits.length, "bit")} of 8 differ (bit ${bits.join(", ")})` : x === y ? "The same in both files" : "One file ends before this byte", bits.length ? "corrupted small" : "muted small"));
      facts(three, [
        ["Damaged by the Lab at", injected ? injected.map((c) => count(c.offset)).slice(0, 8).join(", ") + (injected.length > 8 ? " and more" : "") : fault ? "no single bytes recorded" : null],
        ["Damaged chunk found by L3", damaged ? damaged.chunk_id.split(",").slice(0, 4).map((c, i) => `chunk ${c}, bytes ${reported[i].map(count).join(" to ")}`).join("; ") : findings.length ? "none" : "not checked yet"],
        ["Found by comparing the bytes", compared === null ? differ.length ? `${several(differ.length, "different byte")} on this page` : "no difference on this page" : `offset ${count(compared)}`],
      ]);
      facing.replaceChildren(left, three);
    }
    const note = element("p", "L3 names the damaged chunk. The exact byte and bit come from this separate comparison with the original. "
      + "Dashed lines mark where a chunk starts" + (reported.length ? "; underlined bytes are in a chunk that L3 reported." : "."), "note");
    const lost = [["Original", data.original.problem], ["Backup", data.copy.problem]].filter(([, p]) => p).map(([n, p]) => element("p", `${n}: ${p}`, "problem"));
    body.replaceChildren(tools, ...lost, hexBox, facing, note);
    detail(Math.min(chosen, Math.max(0, size - 1)));
  }

  show();
  return {
    bytesAt(to) { mode = "bytes"; offset = Math.max(0, Math.floor(to / ROW) * ROW - 4 * ROW); for (const b of segment.children) b.setAttribute("aria-pressed", b.dataset.mode === mode); turn++; bytes(to); },
  };
}

/* A drawer at the right side; Escape closes it. */
function drawer(title, content) {
  document.querySelector(".drawer.made")?.remove();
  const before = document.activeElement;
  const node = element("aside", undefined, "drawer made"), head = element("header"), body = element("div", undefined, "body");
  const close = () => { node.remove(); document.removeEventListener("keydown", key); before?.focus?.(); };
  const key = (event) => { if (event.key === "Escape" && !document.querySelector("dialog[open]")) close(); };
  node.setAttribute("aria-label", title);
  head.append(element("h2", title), button("Close", "sm", close));
  body.append(...content);
  node.append(head, body);
  document.body.append(node);
  document.addEventListener("keydown", key);
  head.lastChild.focus();
  return { node, body, close };
}
