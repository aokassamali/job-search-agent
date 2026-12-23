"use strict";

// All pages share this origin and the original review desk's saved key.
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

  const picker = byId("colors"), trigger = byId("theme"), menu = byId("color-menu");
  const options = Array.from(menu.querySelectorAll("button"));
  const tile = document.querySelector(".brand .logo-tile");
  trigger.prepend(tile.cloneNode(true));
  let fade;
  function applyTheme(choice, animate = true) {
    const current = options.find(option => option.value === choice) || options[0];
    const root = document.documentElement;
    if (animate && root.dataset.ch !== current.value) {
      clearTimeout(fade);
      root.classList.add("changing-colors");
      fade = setTimeout(() => root.classList.remove("changing-colors"), 650);
    }
    root.dataset.ch = current.value;
    byId("color-name").textContent = current.textContent;
    for (const option of options) option.setAttribute("aria-pressed", String(option === current));
    return current;
  }
  function closeColors(restoreFocus = false) {
    trigger.setAttribute("aria-expanded", "false");
    menu.hidden = true;
    if (restoreFocus) trigger.focus({preventScroll: true});
  }
  for (const option of options) {
    const sample = tile.cloneNode(true);
    sample.dataset.ch = option.value;
    option.prepend(sample);
    option.onclick = () => {
      applyTheme(option.value);
      remember("site-theme", option.value);
      closeColors(true);
    };
  }
  const choice = read("site-theme");
  const initial = applyTheme(choice, false);
  if (choice && choice !== initial.value) remember("site-theme", initial.value);
  window.addEventListener("storage", event => {
    if (event.key === "site-theme" || event.key === null) applyTheme(event.newValue);
  });
  trigger.onclick = () => {
    if (!menu.hidden) return closeColors();
    trigger.setAttribute("aria-expanded", "true");
    menu.hidden = false;
    menu.querySelector('[aria-pressed="true"]').focus({preventScroll: true});
  };
  picker.addEventListener("keydown", event => {
    if (menu.hidden) return;
    event.stopPropagation();
    if (event.key === "Escape") closeColors(true);
  });
  document.addEventListener("click", event => {
    if (!menu.hidden && !picker.contains(event.target)) closeColors();
  });
  picker.addEventListener("focusout", event => {
    if (!menu.hidden && !picker.contains(event.relatedTarget)) closeColors();
  });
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

  async function request(payload, signal, page = document.body.dataset.page) {
    if (!key) throw Error("Open the private link from WSL.");
    const response = await fetch("/api/" + page, {
      method: "POST", headers: {"Content-Type": "application/json", Authorization: "Bearer " + key},
      body: JSON.stringify(payload), redirect: "error", signal
    });
    if (response.status === 403) {
      if (candidate && saved && saved !== key) {
        candidate = false;
        key = saved;
        return request(payload, signal, page);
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
  function emailAddress(address) {
    const span = document.createElement("span");
    span.className = "addr";
    const at = address.indexOf("@");
    span.append(address.slice(0, at), document.createElement("wbr"), address.slice(at));
    return span;
  }
  function idle() {
    return !document.hidden && menu.hidden && !document.activeElement?.isContentEditable &&
      !document.querySelector("dialog[open],details[open],input:focus,textarea:focus,select:focus");
  }
  function badge(count) {
    byId("due").hidden = !count;
    byId("due").textContent = count || "";
  }
  return {request, failed, idle, badge, read, remember, emailAddress, get unlocked() { return Boolean(key); }};
})();
