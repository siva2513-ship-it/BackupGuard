"use strict";
document.getElementById("login").addEventListener("submit", async (event) => {
  event.preventDefault();
  const problem = document.getElementById("login-problem");
  const response = await fetch("/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ password: document.getElementById("password").value }),
  });
  if (response.ok) { location.href = "/"; return; }
  const { detail } = await response.json();
  problem.textContent = typeof detail === "string" ? detail : "Could not log in";
  problem.hidden = false;
});
