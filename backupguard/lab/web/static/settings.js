"use strict";
try { byId("piece").value = localStorage.getItem("piece") || 8; } catch { byId("piece").value = 8; }
byId("form").addEventListener("submit", (event) => {
  event.preventDefault();
  try { localStorage.setItem("piece", byId("piece").valueAsNumber); toast("Saved", "SUCCESS"); } catch { problem("This browser does not keep settings in a private window."); }
});
