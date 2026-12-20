"use strict";

const $ = id => document.getElementById(id);
const node = (tag, text, cls) => {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (cls) el.className = cls;
  return el;
};
const fragment = location.hash.slice(1);
if (fragment) history.replaceState(null, "", "/");
const token = fragment || localStorage.getItem("review-access");
let item, check, original, mode, draft, historyRows, busy = false, timer;
const score = {work: null, fit: null};
let active = "work";
$("auto").checked = localStorage.getItem("offer-checks") !== "off";
$("auto").onchange = () => localStorage.setItem("offer-checks", $("auto").checked ? "on" : "off");

function stats(data) {
  $("rated").textContent = data.rated;
  $("target").textContent = data.goal;
  $("progress").max = data.goal;
  $("progress").value = data.rated;
  $("count").textContent = data.pending;
  $("pending").title = data.pending + " questions left · " + data.checked + " of " + data.target + " jobs checked";
}
async function api(action, values = {}) {
  const response = await fetch("/api", {
    method: "POST", headers: {"Content-Type": "application/json", Authorization: "Bearer " + token},
    body: JSON.stringify({...values, action}), signal: AbortSignal.timeout(15000)
  });
  const data = await response.json();
  if (response.status === 403) {
    locked();
    throw new Error("Open the private link from WSL.");
  }
  if (!response.ok) throw new Error(data.error || "Please retry.");
  if (fragment) localStorage.setItem("review-access", token);
  if (action !== "employer") stats(data.stats);
  return data;
}
function say(text, error = false) {
  clearTimeout(timer);
  $("notice").textContent = text;
  $("notice").classList.toggle("error", error);
  $("notice").hidden = false;
  timer = setTimeout(() => { $("notice").hidden = true; }, error ? 5500 : 1500);
}
async function run(fn) {
  if (busy) return;
  busy = true;
  try {
    await fn();
  } catch (err) {
    if ($("drawer").open) $("drawer").close();
    const msg = err instanceof TypeError || err.name === "TimeoutError"
      ? "Couldn’t reach the local service. Refresh to check your last save." : err.message;
    if (!item && $("empty").hidden) empty("Couldn’t open the queue", msg);
    else say(msg, true);
  } finally { busy = false; }
}
function empty(title, copy) {
  item = check = mode = null;
  $("reader").hidden = $("panel").hidden = true;
  $("emptyTitle").textContent = title;
  $("emptyBody").textContent = copy;
  $("retry").hidden = false;
  $("empty").hidden = false;
}
function locked() {
  empty("Private review desk", "Open the private URL from WSL. Run jobagent reviews --interface web to see your service link again.");
  $("retry").hidden = true;
}

// Text from postings, notes and résumé excerpts never becomes HTML.
function external(el, address) {
  el.removeAttribute("href");
  el.removeAttribute("title");
  if (!address || !URL.canParse(address)) return false;
  const url = new URL(address);
  if (!["http:", "https:"].includes(url.protocol)) return false;
  el.href = url.href;
  return true;
}
function paragraphs(text) {
  if (text.length < 480) return [text];
  const parts = [""];
  for (const sentence of text.split(/(?<=[.?!])\s+(?=[A-Z0-9])/u)) {
    if (parts.at(-1).length > 260) parts.push("");
    const index = parts.length - 1;
    parts[index] = (parts[index] + " " + sentence).trim();
  }
  return parts;
}
function renderJob(job) {
  document.activeElement?.blur();
  item = job;
  $("empty").hidden = true;
  $("reader").hidden = $("panel").hidden = false;
  $("title").textContent = job.title;
  $("company").textContent = job.company;
  $("location").textContent = job.location || "Location unavailable";
  $("location").title = job.location;
  $("monogram").textContent = job.company.split(/\s+/).slice(0, 2).map(w => w.charAt(0)).join("").toUpperCase();
  const source = external($("source"), job.url);
  external($("title"), job.url);
  $("source").hidden = !source;
  if (source) {
    const host = new URL(job.url).hostname.replace(/^www\./, "");
    const labels = new Map([["himalayas.app","Himalayas"], ["freehire.me","FreeHire"], ["dice.com","Dice"],
      ["hiring.cafe","HiringCafe"], ["hiringcafe.com","HiringCafe"], ["nextplay.so","Next Play"]]);
    $("sourceName").textContent = labels.get(host) || "Original posting";
    $("source").title = $("title").title = "Open saved source · " + host;
  }
  $("employer").hidden = true;
  $("verify").hidden = $("verify").disabled = false;
  $("verify").querySelector("span").textContent = "Check employer page";
  const body = $("posting");
  body.replaceChildren();
  const targets = new Map();
  for (const block of job.sections) {
    const section = node("section");
    if (block.heading) section.append(node("h2", block.heading));
    const overview = /^(about the role|role overview|the opportunity|overview|about this role)$/i.test(block.heading);
    const group = block.kind !== "other" && !overview;
    const content = node(group ? "ul" : "div");
    for (const line of block.lines) {
      const row = node(group ? "li" : "div");
      for (const part of paragraphs(line)) row.append(node("p", part));
      content.append(row);
    }
    section.append(content);
    body.append(section);
    if (group && block.lines.length && !targets.has(block.kind)) targets.set(block.kind, section);
  }
  if (!body.firstChild) body.append(node("p", "No readable text was saved. Use Can’t judge."));
  $("jump").replaceChildren();
  const buttons = [];
  for (const [key, label] of [["all", "Overview"], ["duty", "Work"], ["required", "Qualifications"], ["preferred", "Preferred"]]) {
    const section = key === "all" ? body.firstChild : targets.get(key);
    if (!section || key === "all" && [...targets.values()].includes(section)) continue;
    const button = node("button", label);
    button.dataset.kind = key;
    button.onclick = () => {
      body.scrollTop += section.getBoundingClientRect().top - body.getBoundingClientRect().top;
      for (const b of buttons) b.classList.toggle("selected", b === button);
    };
    buttons.push(button);
    $("jump").append(button);
  }
  buttons[0]?.classList.add("selected");
  $("jump").hidden = buttons.length === 1;
  body.scrollTop = $("panel").scrollTop = 0;
  window.scrollTo(0, 0);
}
$("verify").onclick = async () => {
  const current = item;
  const button = $("verify");
  button.disabled = true;
  button.querySelector("span").textContent = "Checking…";
  try {
    const result = await api("employer", {id: current.id});
    if (item !== current) return;
    if (external($("employer"), result.url)) {
      external($("title"), result.url);
      $("title").title = "Open verified employer page";
      button.hidden = true;
      $("employer").hidden = false;
    } else {
      button.querySelector("span").textContent = result.status === "closed" ? "Appears closed" : "Couldn’t verify page";
      say("Rate the saved description. Use Can’t judge if details are missing.");
    }
  } catch {
    if (item === current) {
      button.querySelector("span").textContent = "Retry employer check";
      button.disabled = false;
    }
  }
};

function panels(nextMode) {
  mode = nextMode;
  $("rating").hidden = !["rate", "edit"].includes(mode);
  $("question").hidden = !$("rating").hidden;
  $("pending").classList.toggle("selected", mode === "pending" || mode === "manual");
  $("queue").classList.toggle("selected", !$("pending").classList.contains("selected"));
  $("keys").hidden = $("rating").hidden;
  $("guidance").textContent = $("rating").hidden ? "Your job rating is saved. These checks are optional."
    : "Ignore pay, location and whether you’d apply.";
  $("panel").scrollTop = 0;
}
function refreshScores() {
  for (const key of ["work", "fit"]) {
    $(key).classList.toggle("active", key === active && !(score.work && score.fit));
    $(key).querySelectorAll("button").forEach((b, i) => b.setAttribute("aria-pressed", score[key] === i+1));
  }
  $("save").disabled = !score.work || !score.fit;
}
function choose(key, n) {
  if (busy) return;
  score[key] = n;
  active = key === "work" ? "fit" : "work";
  refreshScores();
}
for (const key of ["work", "fit"]) {
  for (let n=1; n<=10; n++) {
    const b = node("button", n);
    b.onclick = () => choose(key, n);
    $(key).querySelector(".numbers").append(b);
  }
}
function rememberDraft() {
  if (mode === "rate") draft = {id: item.id, values: [score.work, score.fit, $("note").value]};
}
function openJob(data) {
  original = data.original || null;
  const editing = !!original;
  renderJob(data.item);
  panels(editing ? "edit" : "rate");
  $("rateHeading").textContent = editing ? "Edit rating" : "Your rating";
  $("mode").textContent = editing ? "History" : "Blind review";
  $("save").querySelector("span").textContent = editing ? "Save changes" : "Save & next";
  $("skip").hidden = $("auto").parentElement.hidden = editing;
  $("cancel").hidden = !editing;
  const initial = original || (draft?.id === item.id && draft.values) || [null, null, ""];
  [score.work, score.fit, $("note").value] = initial;
  $("toggleNote").setAttribute("aria-expanded", !!$("note").value);
  active = score.work && !score.fit ? "fit" : "work";
  refreshScores();
}
async function next() {
  const data = await api("next");
  if (data.item) return openJob(data);
  if (data.stats.rated >= data.stats.goal) {
    empty("Rating goal reached", "Your blind ratings are saved. You can finish outstanding checks or review your history.");
    $("retry").hidden = true;
  } else {
    empty("Caught up for now", "No other eligible descriptions are waiting. Try again after the next job search.");
  }
}
async function submit(pass = false) {
  if (!pass && $("save").disabled) return;
  const action = pass ? "pass" : mode;
  const data = await api(action, {id: item.id, ...score, note: $("note").value, original});
  if (!original) draft = null;
  say(data.saved);
  if (data.check && $("auto").checked) showCheck(data.check, "follow");
  else await next();
}
$("queue").onclick = $("retry").onclick = $("cancel").onclick = () => run(() => { rememberDraft(); return next(); });
$("toggleNote").onclick = () => {
  const expand = $("toggleNote").getAttribute("aria-expanded") === "false";
  $("toggleNote").setAttribute("aria-expanded", expand);
  if (expand) $("note").focus();
};
$("save").onclick = event => { if (event.detail < 2) run(() => submit()); };
$("skip").onclick = event => { if (event.detail < 2) run(() => submit(true)); };

const choices = [
  ["supported", "Supported", "Clear evidence"], ["partial", "Partial", "Some evidence"],
  ["missing", "Missing", "No evidence"], ["skip", "Skip", "Unsure"], ["irrelevant", "Bad line", "Replace question"]
];
function highlight(text) {
  const body = $("posting");
  for (const mark of body.querySelectorAll("mark")) {
    const parent = mark.parentNode;
    mark.replaceWith(mark.textContent);
    parent.normalize();
  }
  for (const p of body.querySelectorAll("p")) {
    const start = p.textContent.indexOf(text);
    if (start < 0) continue;
    const end = start + text.length;
    const mark = node("mark", text);
    p.replaceChildren(p.textContent.slice(0, start), mark, p.textContent.slice(end));
    body.scrollTop += mark.getBoundingClientRect().top - body.getBoundingClientRect().top - body.clientHeight/3;
    break;
  }
}
function showCheck(row, view) {
  document.activeElement?.blur();
  check = row;
  panels(view);
  $("position").textContent = row.position + " / " + row.total;
  $("kind").textContent = row.kind === "preferred" ? "Preferred" : "Required";
  for (const button of $("jump").children) button.classList.toggle("selected", button.dataset.kind === row.kind);
  $("quote").textContent = row.requirement;
  $("choices").replaceChildren();
  choices.forEach(([value,label,help], i) => {
    const b = node("button");
    b.append(node("kbd", i+1), label, node("span", help));
    b.classList.toggle("selected", row.answer === value);
    b.onclick = event => { if (event.detail < 2) run(() => answer(value)); };
    $("choices").append(b);
  });
  $("evidence").hidden = false;
  $("evidence").textContent = row.linked ? "Change linked résumé bullet" : "Link a résumé bullet (optional)";
  $("facts").replaceChildren();
  $("facts").hidden = $("fact").hidden = true;
  $("later").textContent = view === "follow" ? "Finish later · Next job" : "Return to rating jobs";
  highlight(row.requirement);
}
async function pending() {
  const data = await api("pending");
  if (!data.check) {
    if (mode === "pending" || !item) await next();
    say("No outstanding qualification checks.");
    return;
  }
  renderJob(data.item);
  showCheck(data.check, "pending");
}
$("pending").onclick = () => run(() => { rememberDraft(); return pending(); });
$("later").onclick = () => run(next);
$("evidence").onclick = () => run(async () => {
  const data = await api("evidence", {id: item.id, ...check});
  const select = $("facts");
  select.replaceChildren(new Option("No linked bullet", ""));
  if (check.linked) select.prepend(new Option("Keep linked bullet", "keep", true, true));
  for (const [hash, id, text] of data.options) select.append(new Option(id + " · " + text, hash));
  $("evidence").hidden = true;
  select.hidden = false;
  select.focus();
  select.onchange = () => {
    $("fact").hidden = !select.value;
    $("fact").textContent = select.selectedOptions[0].textContent;
  };
});
async function answer(verdict) {
  const link = $("facts").hidden && check.linked ? "keep" : $("facts").value;
  const evidence = ["supported","partial"].includes(verdict) && link || null;
  const data = await api("answer", {id: item.id, ...check, verdict, evidence});
  if (data.check) return showCheck(data.check, mode);
  say("Checks saved");
  if (mode === "pending") await pending();
  else await next();
}
function historyList() {
  const filter = $("search").value.trim().toLowerCase();
  $("list").replaceChildren();
  for (const row of historyRows) {
    if (!(row.company + " " + row.title).toLowerCase().includes(filter)) continue;
    const entry = node("div", undefined, "entry");
    const label = node("div");
    label.append(node("strong", row.company + " · " + row.title),
      node("p", row.day + " · Work " + row.work + " · Fit " + row.fit));
    entry.append(label);
    for (const [action, name] of [["open","Edit"], ["manual","Checks"]]) {
      const button = node("button", name);
      button.onclick = () => run(async () => {
        const data = await api(action, {id: row.id});
        $("drawer").close();
        rememberDraft();
        if (action === "open") openJob(data);
        else { renderJob(data.item); showCheck(data.check, "manual"); }
      });
      entry.append(button);
    }
    $("list").append(entry);
  }
  if (!$("list").children.length) $("list").append(node("p", filter ? "No matching ratings." : "No independent ratings yet."));
}
$("history").onclick = () => run(async () => {
  historyRows = (await api("history")).history;
  $("search").value = "";
  historyList();
  $("drawer").showModal();
  $("search").focus();
});
$("search").oninput = historyList;
$("close").onclick = () => $("drawer").close();
document.addEventListener("keydown", event => {
  if (busy || !item || event.repeat || event.metaKey || event.altKey || event.ctrlKey || $("drawer").open ||
      event.target.closest("input:not([type=checkbox]), textarea, select, [contenteditable]")) return;
  if (/^[0-9]$/.test(event.key)) {
    event.preventDefault();
    document.activeElement?.blur();
    const n = Number(event.key) || 10;
    if (mode === "rate" || mode === "edit") choose(active, n);
    else if (n <= choices.length) run(() => answer(choices[n-1][0]));
  } else if (event.key === "Enter" && (mode === "rate" || mode === "edit")
        && !event.target.closest("button:not(.numbers button), a")) {
    event.preventDefault();
    run(() => submit());
  }
});
if (token) run(next);
else locked();
