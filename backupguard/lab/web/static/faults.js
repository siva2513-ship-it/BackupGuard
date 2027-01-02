"use strict";
attempt(async () => {
  const [state, { ways }] = await Promise.all([labGet("/api/state"), labGet("/api/faults")]);
  byId("about").textContent = !state.backup ? "There is no experiment with a backup now." : `Now in the Lab: experiment ${state.experiment_id}, ${state.replicas.map((k) => REPLICA[k]).join(" and ")}${state.fault ? `, damaged: ${state.fault.description}` : ", not damaged"}.`;
  for (const cell of document.querySelectorAll("[data-now]")) {
    const reasons = ways.map((w) => w.refused[cell.dataset.now]);
    cell.textContent = !ways.length ? "" : reasons.some((r) => !r) ? "possible" : `not possible: ${reasons[0]}`;
  }
});
