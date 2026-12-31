"use strict";
/* Copies files to the server in pieces. What has arrived stays, so an upload
   can be paused, and continued after the page was closed by choosing the same files again. */

const uploader = (() => {
  const PARALLEL = 3, TRIES = 5;
  const pieceSize = () => { let kept = 8; try { kept = Number(localStorage.getItem("piece")) || 8; } catch { /* not kept */ } return Math.min(64, Math.max(1, kept)) * MIB; };
  const active = new Map();
  let onReady = () => {};

  async function sendPiece(id, number, offset, blob, abort) {
    const response = await fetch(`/api/uploads/${id}/files/${number}?offset=${offset}`, {
      method: "POST", body: blob, signal: abort.signal, headers: { "X-Lab-Token": document.querySelector("meta[name=lab-token]").content } });
    const answer = await response.json().catch(() => ({}));
    if (response.ok || response.status === 409) return answer.received;
    throw Object.assign(new Error(typeof answer.detail === "string" ? answer.detail : `The server answered ${response.status}`), { final: response.status < 500 });
  }

  function add(record, files) {
    const box = element("section", undefined, "pane"), head = element("header"), body = element("div", undefined, "upload-body"), state = element("span", "", "muted small push");
    const meter = element("div", undefined, "meter"), fill = element("i"), list = element("dl", undefined, "facts flow"), told = element("p", "", "problem");
    meter.append(fill);
    told.hidden = true;
    const total = record.files.reduce((a, f) => a + f.size, 0);
    const u = { id: record.id, record, files, box, running: false, abort: null };
    const resume = button("Resume", "sm primary", () => files ? start(u) : reconnect(u)), pause = button("Pause", "sm", () => stop(u, "Paused"));
    const cancel = button("Cancel upload", "sm danger", () => drop(u));
    head.append(record.name, state);
    const buttons = element("div", undefined, "row");
    buttons.append(resume, pause, cancel);
    body.append(meter, list, told, buttons);
    box.append(head, body);
    byId("uploads").append(box);
    active.set(u.id, u);
    let sample = [];
    u.show = (text) => {
      const done = record.files.reduce((a, f) => a + f.received, 0), now = performance.now();
      sample = [...sample.filter(([t]) => now - t < 5000), [now, done]];
      const [t0, d0] = sample[0], rate = now - t0 > 500 ? (done - d0) / (now - t0) * 1000 : null;
      fill.style.width = `${total ? 100 * done / total : 100}%`;
      state.textContent = text || (u.running ? "Uploading" : "Paused");
      resume.hidden = u.running;
      pause.hidden = !u.running;
      cells(list, [["Data", `${amount(done)} of ${amount(total)}`], ["Files", `${count(record.files.filter((f) => f.received === f.size).length)} of ${count(record.files.length)}`],
        ["Speed", u.running && rate ? speed(rate) : null], ["Time left (estimate)", u.running && rate ? duration((total - done) / rate) : null]]);
    };
    u.tell = (text) => { told.textContent = text || ""; told.hidden = !text; };
    u.reset = () => { sample = []; };
    u.show(files ? "" : "Interrupted");
    if (!files) u.tell("Press Resume and choose the same files again. Only the missing part is sent.");
    return u;
  }

  async function start(u) {
    if (u.running) return;
    u.running = true;
    u.abort = new AbortController();
    u.tell("");
    u.reset();
    u.show();
    const queue = u.record.files.map((f, n) => n).filter((n) => u.record.files[n].received < u.record.files[n].size);
    async function work() {
      while (queue.length && u.running) {
        const n = queue.shift(), item = u.record.files[n], file = u.files[n];
        let tries = 0;
        while (item.received < item.size && u.running) {
          try {
            const next = await sendPiece(u.id, n, item.received, file.slice(item.received, item.received + pieceSize()), u.abort);
            if (next === undefined) throw new Error("The server gave no answer");
            item.received = next;
            tries = 0;
            u.show();
          } catch (error) {
            if (!u.running) return;
            if (error.name === "NotReadableError") throw new Error(`${file.name} cannot be read any more. Was it changed or moved?`);
            if (error.final || ++tries >= TRIES) throw error;
            u.show(`Connection lost, try ${tries + 1} of ${TRIES}`);
            await new Promise((done) => setTimeout(done, 500 * 2 ** tries));
          }
        }
      }
    }
    try {
      await Promise.all(Array.from({ length: Math.min(PARALLEL, Math.max(1, queue.length)) }, work));
      if (!u.running) return;
      const { dataset } = await labPost(`/api/uploads/${u.id}/finish`);
      u.running = false;
      active.delete(u.id);
      u.box.remove();
      toast(`${u.record.name} was added`, "SUCCESS");
      onReady(dataset);
    } catch (error) {
      if (!u.running) return;
      stop(u, "Stopped");
      u.tell(error instanceof TypeError ? "The server does not answer. Press Resume to continue where it stopped." : error.message);
    }
  }
  function stop(u, text) { u.running = false; u.abort?.abort(); u.show(text); }

  async function drop(u) {
    if (!await ask({ title: "Cancel this upload?", body: element("p", "The copied part is deleted. Your own files stay as they are."), agree: "Delete the copy", style: "danger" })) return;
    stop(u, "Cancelling");
    for (let n = 0; n < 20; n++) { /* a piece may still be arriving */
      try { await labPost(`/api/uploads/${u.id}/discard`); break; } catch (error) { if (n === 19) { u.tell(error.message); return; } await new Promise((done) => setTimeout(done, 250)); }
    }
    active.delete(u.id);
    u.box.remove();
  }

  function reconnect(u) {
    const input = element("input");
    input.type = "file";
    input.multiple = true;
    if (u.record.files.some((f) => f.from.includes("/"))) input.webkitdirectory = true;
    input.addEventListener("change", () => {
      const found = new Map([...input.files].map((f) => [f.webkitRelativePath || f.name, f]));
      const files = u.record.files.map((f) => found.get(f.from));
      const wrong = u.record.files.filter((f, n) => !files[n] || files[n].size !== f.size);
      if (wrong.length) { u.tell(`${several(wrong.length, "file")} not found with the same name and size, such as ${wrong[0].from}. Choose the same ones as before.`); return; }
      u.files = files;
      start(u);
    });
    input.click();
  }

  async function begin(items) { /* [{path, file}] */
    if (!items.length) return;
    const first = items[0].path.split("/"), name = first.length > 1 ? first[0] : items.length === 1 ? items[0].file.name : `${items.length} files`;
    const record = await attempt(() => labPost("/api/uploads", { name, files: items.map((i) => ({ path: i.path, size: i.file.size })) }));
    if (record) start(add(record, items.map((i) => i.file)));
  }

  async function dropped(transfer) {
    const entries = [...transfer.items].map((i) => i.webkitGetAsEntry?.()).filter(Boolean), found = [];
    async function walk(entry) {
      if (entry.isFile) { found.push({ path: entry.fullPath.slice(1), file: await new Promise((ok, no) => entry.file(ok, no)) }); return; }
      const reader = entry.createReader();
      for (;;) {
        const part = await new Promise((ok, no) => reader.readEntries(ok, no));
        if (!part.length) return;
        for (const e of part) await walk(e);
      }
    }
    for (const entry of entries) await walk(entry);
    return found;
  }

  async function init(ready) {
    onReady = ready;
    const area = byId("drop");
    for (const id of ["files", "folder"]) byId(id).addEventListener("change", (event) => {
      begin([...event.target.files].map((file) => ({ path: file.webkitRelativePath || file.name, file })));
      event.target.value = "";
    });
    for (const [name, on] of [["dragenter", true], ["dragover", true], ["dragleave", false], ["drop", false]]) area.addEventListener(name, (event) => { event.preventDefault(); area.classList.toggle("over", on); });
    area.addEventListener("drop", async (event) => { const items = await attempt(() => dropped(event.dataTransfer)); if (items) begin(items); });
    for (const name of ["dragover", "drop"]) document.addEventListener(name, (event) => event.preventDefault()); /* or the browser would open the file */
    window.addEventListener("beforeunload", (event) => { if ([...active.values()].some((u) => u.running)) event.preventDefault(); });
    const { uploads } = await labGet("/api/uploads").catch(() => ({ uploads: [] }));
    for (const record of uploads) add(record, null);
    return uploads.length;
  }
  return { init };
})();
