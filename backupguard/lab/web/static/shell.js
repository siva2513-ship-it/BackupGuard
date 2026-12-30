"use strict";
/* The frame around every page: navigation, status line, notifications. */

(() => {
  const root = document.documentElement;
  const narrow = byId("narrow");
  const setNarrow = (on) => { root.classList.toggle("narrow", on); narrow.setAttribute("aria-pressed", on); };
  const kept = { get: (k) => { try { return localStorage.getItem(k); } catch { return null; } }, set: (k, v) => { try { localStorage.setItem(k, v); } catch { /* private window */ } } };
  setNarrow(kept.get("narrow") === "1");
  narrow.addEventListener("click", () => { const on = !root.classList.contains("narrow"); setNarrow(on); kept.set("narrow", on ? "1" : "0"); });

  byId("logout")?.addEventListener("click", async () => { await labPost("/logout"); location.href = "/login"; });

  function fact(id, text, style, title) {
    const node = byId(id);
    if (!node) return;
    node.querySelector("b").textContent = text;
    const dot = node.querySelector(".dot");
    if (dot) dot.className = `dot ${style || ""}`;
    node.title = title || text;
  }

  let seen = Number(kept.get("seen") || 0), events = [];
  async function status() {
    try {
      const s = await labGet("/api/status");
      fact("top-dataset", s.dataset || "none", "", `Current dataset: ${s.dataset || "none"}`);
      fact("top-store", s.backend.map((k) => REPLICA[k]).join(" + ") || "not chosen", "", "Storage of the current backup");
      const c = s.cloud;
      if (c) {
        const [text, style] = !c.bucket ? ["not set up", ""] : !c.enabled ? ["switched off", "warning"]
          : c.connected === null ? ["not tested", ""] : c.connected ? ["connected", "healthy"] : ["no connection", "corrupted"];
        fact("top-cloud", text, style, c.bucket ? `S3 bucket ${c.bucket}: ${text}` : "No bucket is set");
      }
      fact("top-jobs", s.jobs.length ? s.jobs.join(", ") : "none", s.jobs.length ? "processing" : "");
      fact("top-health", s.warnings.length ? s.warnings[0] : "good", s.warnings.length ? "warning" : "healthy", s.warnings.join("; ") || "Disk space and memory are sufficient");
      events = s.notices;
      const fresh = events.filter((e) => Date.parse(e.time) > seen).length;
      byId("bell-count").textContent = fresh ? ` ${fresh}` : "";
    } catch {
      fact("top-health", "server does not answer", "corrupted");
    }
    setTimeout(status, 2500);
  }
  status();

  byId("bell").addEventListener("click", () => {
    const box = byId("notices"), open = box.hidden;
    box.hidden = !open;
    byId("bell").setAttribute("aria-expanded", open);
    if (!open) return;
    seen = Date.now();
    kept.set("seen", String(seen));
    byId("bell-count").textContent = "";
    byId("notice-list").replaceChildren(...(events.length ? events.slice().reverse().map((e) => {
      const line = element("div", undefined, e.level);
      line.append(element("time", when(e.time)), e.message);
      return line;
    }) : [element("p", "Nothing has happened yet.", "muted")]));
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") { byId("notices").hidden = true; byId("bell").setAttribute("aria-expanded", "false"); }
  });
})();
