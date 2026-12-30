"use strict";
/* Shared by every page: sending changes, and logging out. */

async function labPost(path, body) {
  const headers = { "X-Lab-Token": document.querySelector("meta[name=lab-token]").content };
  if (body !== undefined && !(body instanceof Blob)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const response = await fetch(path, { method: "POST", headers, body });
  if (response.status === 401) location.reload();
  if (!response.ok) throw new Error(await labProblem(response));
  return response.json();
}

async function labProblem(response) {
  try {
    const { detail } = await response.json();
    if (typeof detail === "string") return detail;
    return "Check the values: " + detail.map((d) => `${d.loc.at(-1)}: ${d.msg}`).join("; ");
  } catch {
    return `The server answered ${response.status}`;
  }
}

document.getElementById("logout")?.addEventListener("click", async () => {
  await labPost("/logout");
  location.href = "/login";
});
