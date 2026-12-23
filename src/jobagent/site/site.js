"use strict";

// Both pages share this origin and the original review desk's saved key.
const site = (() => {
  // Pasting a private link into the same tab can change only the fragment.
  window.addEventListener("hashchange", () => {
    if (location.hash.slice(1)) location.reload();
  });
  const fragment = location.hash.slice(1);
  if (fragment) history.replaceState(null, "", location.pathname + location.search);
  const byId = id => document.getElementById(id);
  function read(name) {
    try { return localStorage.getItem(name); } catch { return null; }
  }
  function remember(name, value) {
    try { localStorage.setItem(name, value); } catch { /* Private browsing may block storage. */ }
  }

  const theme = byId("theme");
  function applyTheme(dark) {
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    theme.textContent = dark ? "Use light theme" : "Use dark theme";
  }
  const choice = read("site-theme");
  applyTheme(choice ? choice === "dark" : matchMedia("(prefers-color-scheme: dark)").matches);
  theme.onclick = () => {
    applyTheme(document.documentElement.dataset.theme !== "dark");
    remember("site-theme", document.documentElement.dataset.theme);
  };
  for (const link of document.querySelectorAll(".side a")) {
    if (link.pathname === location.pathname) link.setAttribute("aria-current", "page");
  }

  const saved = read("review-access");
  let key = fragment || saved;
  let candidate = Boolean(fragment);
  function lock() {
    key = null;
    for (const dialog of document.querySelectorAll("dialog[open]")) dialog.close();
    byId("workspace").hidden = true;
    byId("opening").hidden = true;
    byId(byId("demo").hidden ? "signIn" : "demoSignIn").hidden = false;
    byId("access").hidden = false;
  }
  if (!key) lock();

  async function request(payload, signal) {
    if (!key) throw Error("Open the private link from WSL.");
    const response = await fetch("/api/" + document.body.dataset.page, {
      method: "POST", headers: {"Content-Type": "application/json", Authorization: "Bearer " + key},
      body: JSON.stringify(payload), redirect: "error", signal
    });
    if (response.status === 403) {
      if (candidate && saved && saved !== key) {
        candidate = false;
        key = saved;
        return request(payload, signal);
      }
      lock();
      throw Error("Open the private link from WSL.");
    }
    const data = await response.json();
    if (!response.ok) throw Error(data.error || "Please retry.");
    if (candidate) {
      remember("review-access", key);
      candidate = false;
    }
    byId("access").hidden = true;
    byId("workspace").hidden = false;
    return data;
  }
  function failed() {
    if (key && !byId("access").hidden) {
      byId("opening").textContent = "Couldn’t open the local site. Check the service and refresh.";
    }
  }
  return {request, failed, read, remember, get unlocked() { return Boolean(key); }};
})();
