"use strict";
/* Line charts in SVG. Every point is a measured value; a missing one is a gap. */

const charts = (() => {
  const NS = "http://www.w3.org/2000/svg";
  const COLORS = ["#388BFD", "#C28A1A"]; /* told apart with every kind of colour vision */

  function svg(tag, attributes, text) {
    const node = document.createElementNS(NS, tag);
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
    if (text !== undefined) node.textContent = text;
    return node;
  }

  /* Round steps from zero up to at least ``most``. */
  function ticks(most, wanted, base = 10) {
    if (!(most > 0)) return [0, 1];
    const raw = most / wanted, power = base ** Math.floor(Math.log(raw) / Math.log(base));
    const step = (base === 10 ? [1, 2, 5, 10] : [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024]).map((s) => s * power).find((s) => s >= raw);
    const found = [];
    for (let at = 0; at < most + step * 0.999; at += step) found.push(at);
    return found;
  }

  function legend(names) {
    const list = element("ul", undefined, "key");
    names.forEach((name, n) => {
      const item = element("li"), mark = element("i", undefined, "linekey");
      mark.style.background = COLORS[n];
      item.append(mark, name);
      list.append(item);
    });
    return list;
  }

  /* series: [{name, points: [[x, y or null], …]}] with the same x values.
     options: format (of y), formatX, most (of y), bytes, dots, height, xTicks, label */
  function lines(box, series, options) {
    const o = { height: 150, format: String, formatX: String, ...options };
    box.classList.add("chart");
    const width = box.clientWidth;
    if (!width) return;
    const all = series.flatMap((s) => s.points), ys = all.map((p) => p[1]).filter((y) => y !== null);
    const xs = series[0].points.map((p) => p[0]);
    if (!ys.length) { box.replaceChildren(element("p", o.empty || "Nothing measured yet.", "muted small")); return; }
    const steps = o.most ? [0, o.most / 2, o.most] : ticks(Math.max(...ys), 3, o.bytes ? 1024 : 10);
    const top = steps.at(-1), left = 8 + 6.4 * Math.max(...steps.map((t) => o.format(t).length)), right = 10, head = 8, foot = 20;
    const low = o.from ?? Math.min(...xs), high = o.to ?? Math.max(...xs);
    const x = (v) => left + (width - left - right) * (high === low ? 0.5 : (v - low) / (high - low));
    const y = (v) => head + (o.height - head - foot) * (1 - v / top);
    const root = svg("svg", { width, height: o.height, viewBox: `0 0 ${width} ${o.height}`, role: "img",
      "aria-label": o.label || series.map((s) => s.name).join(", ") });
    for (const t of steps) {
      root.append(svg("line", { class: "gridline", x1: left, x2: width - right, y1: y(t), y2: y(t) }),
        svg("text", { class: "axis", x: left - 6, y: y(t) + 4, "text-anchor": "end" }, o.format(t)));
    }
    let last = -Infinity;
    const marks = o.xTicks || xs;
    marks.forEach((v, n) => {
      const text = o.formatX(v), half = text.length * 3.1;
      const at = Math.min(Math.max(x(v), left), width - right);
      const anchor = at + half > width ? "end" : "middle";
      const start = anchor === "end" ? at - 2 * half : at - half;
      if (start < last + 6) return;
      last = anchor === "end" ? at : at + half;
      root.append(svg("text", { class: "axis", x: at, y: o.height - 4, "text-anchor": anchor }, text));
    });
    series.forEach((s, n) => {
      let d = "", pen = false;
      for (const [px, py] of s.points) {
        if (py === null) { pen = false; continue; }
        d += `${pen ? "L" : "M"}${x(px).toFixed(1)} ${y(py).toFixed(1)}`;
        pen = true;
      }
      root.append(svg("path", { d, fill: "none", stroke: COLORS[n], "stroke-width": 2, "stroke-linejoin": "round" }));
      if (o.dots) for (const [px, py] of s.points) if (py !== null) {
        root.append(svg("circle", { cx: x(px), cy: y(py), r: 4, fill: COLORS[n], stroke: "#111720", "stroke-width": 2 }));
      }
    });
    const cross = svg("line", { y1: head, y2: o.height - foot, stroke: "#8B949E", visibility: "hidden" });
    root.append(cross);
    const tip = element("div", undefined, "chart-tip");
    tip.hidden = true;
    root.addEventListener("pointermove", (event) => {
      const at = event.clientX - box.getBoundingClientRect().left;
      const n = xs.reduce((best, v, i) => Math.abs(x(v) - at) < Math.abs(x(xs[best]) - at) ? i : best, 0);
      cross.setAttribute("x1", x(xs[n]));
      cross.setAttribute("x2", x(xs[n]));
      cross.setAttribute("visibility", "visible");
      const text = [element("div", (o.formatTip || o.formatX)(xs[n]), "muted")];
      for (const s of series) {
        const point = s.points[n];
        text.push(element("div", `${series.length > 1 ? `${s.name}: ` : ""}${point && point[1] !== null ? o.format(point[1]) : "not measured"}`));
      }
      tip.replaceChildren(...text);
      tip.hidden = false;
      tip.style.top = "4px";
      const after = x(xs[n]) + 10;
      tip.style.left = `${after + tip.offsetWidth > width ? x(xs[n]) - 10 - tip.offsetWidth : after}px`;
    });
    root.addEventListener("pointerleave", () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); });
    box.replaceChildren(...(series.length > 1 ? [legend(series.map((s) => s.name))] : []), root, tip);
  }

  return { lines, legend, svg, COLORS };
})();

/* The last minutes of the computer and of this program, measured each second. */
const liveMonitor = (() => {
  const KEPT = 180; /* seconds */
  let samples = [], after = 0, total = 1, step = null;
  const watchers = [];

  function time(name, ...names) {
    return [name, ...names].map((n) => samples.map((s) => [s.time, s[n]]));
  }
  function draw(box, title, names, format, options = {}) {
    const last = samples.at(-1);
    if (!last) return;
    const now = last.time, columns = time(...names.map(([key]) => key));
    charts.lines(box, names.map(([, name], n) => ({ name, points: columns[n] })), {
      format, label: `${title}, last ${KEPT / 60} minutes`, from: now - KEPT, to: now,
      xTicks: [now - KEPT, now - KEPT * 2 / 3, now - KEPT / 3, now],
      formatX: (t) => t >= now - 0.5 ? "now" : `−${Math.round((now - t))} s`,
      formatTip: (t) => new Date(t * 1000).toLocaleTimeString("en-GB"), ...options,
    });
  }
  async function refresh() {
    try {
      const report = await labGet(`/api/monitor?after=${after}`);
      samples = [...samples, ...report.samples].filter((s) => s.time > Date.now() / 1000 - KEPT - 5);
      total = report.memory_total;
      step = report.step;
      if (samples.length) after = samples.at(-1).time;
      if (!document.hidden) for (const show of watchers) show({ samples, last: samples.at(-1), total, step, processors: report.processors });
    } catch { /* the status line says that the server does not answer */ }
    setTimeout(refresh, 1000);
  }
  return { watch(show) { if (!watchers.length) refresh(); watchers.push(show); }, draw, get total() { return total; } };
})();
