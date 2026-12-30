"use strict";
/* The exact bits the Lab changed, beside the range of bytes L3 reported.
   These are two different things: L3 finds the chunk, not the bit. */

const bitView = (() => {
  const get = (id) => document.getElementById(id);
  const number = (value) => value.toLocaleString("en");
  const PLACE = { store: "in the stored backup", source: "in the original" };
  let fault = null, result = null, shown = 0, experiment = "";

  function update(state) {
    if (state.experiment_id !== experiment) { experiment = state.experiment_id; shown = 0; }
    fault = state.fault;
    result = state.result;
    const changes = fault?.changes || [];
    get("bits-box").hidden = !changes.length;
    if (changes.length) draw(changes);
  }

  function draw(changes) {
    const change = changes[shown];
    const total = fault.bytes_changed;
    get("bits-which").textContent = total === 1 ? "The only changed byte"
      : `Changed byte ${number(shown + 1)} of ${number(total)}`
        + (total > changes.length ? ` (the first ${changes.length} are shown)` : "");
    get("bits-steps").hidden = changes.length < 2;
    get("bits-back").disabled = shown === 0;
    get("bits-next").disabled = shown === changes.length - 1;
    row("bits-before", change.original, change.bits);
    row("bits-after", change.modified, change.bits);
    facts(get("bits-facts"), [
      ["Changed byte", `offset ${number(change.offset)} ${fault.file ? PLACE[fault.where] : "in the manifest"}`],
      ["Bits changed", `${change.bits.length} of 8 (bit ${change.bits.join(", ")})`],
      ["File size", fault.size_unchanged ? `unchanged, ${number(fault.size_after)} bytes` : "changed"],
      ["Modified time", fault.time_unchanged ? `unchanged, ${fault.modified_after}` : "changed"],
      ["What L3 reported", reported(change.offset)],
    ]);
  }

  /* Bit 7, the highest, is on the left, as binary numbers are written. */
  function row(id, value, bits) {
    const cells = [];
    for (let bit = 7; bit >= 0; bit--) {
      const cell = document.createElement("span");
      cell.textContent = (value >> bit) & 1;
      if (bits.includes(bit)) cell.className = "changed";
      cells.push(cell);
    }
    get(id).replaceChildren(...cells);
    get(id).setAttribute("aria-label", value.toString(2).padStart(8, "0"));
    get(`${id}-hex`).textContent = `0x${value.toString(16).toUpperCase().padStart(2, "0")}`;
  }

  function reported(offset) {
    if (!result) return "not checked yet";
    if (fault.where !== "store" || !fault.file) return "a problem with the file, not with a chunk";
    const finding = result.l3.problems.find((f) => f.file === fault.file && f.chunk_id);
    if (!finding) return "no damaged chunk";
    const chunks = finding.chunk_id.split(","), ranges = finding.byte_range.split(",");
    const at = ranges.findIndex((range) => {
      const [first, last] = range.split("-").map(Number);
      return first <= offset && offset <= last;
    });
    if (at < 0) return "damage in other chunks, not here";
    const [first, last] = ranges[at].split("-").map(Number);
    return `chunk ${number(Number(chunks[at]))}, bytes ${number(first)} to ${number(last)}. The changed byte is inside it.`;
  }

  function step(by) { shown += by; draw(fault.changes); }
  get("bits-back").addEventListener("click", () => step(-1));
  get("bits-next").addEventListener("click", () => step(1));

  return { update };
})();
