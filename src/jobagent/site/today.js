"use strict";

const $ = id => document.getElementById(id);
const demo = !$("demo").hidden;
const labels = {applied: "Applied", later: "Later", skip: "Skipped"};
const paths = {
  check: "m5 12.5 4.5 4.5L19 7.5", alert: "M12 8v5M12 16.5v.1M12 3 2.5 20h19z",
  out: "M9 5H5v14h14v-4M14 4h6v6M20 4 11 13", mail: "M3 6h18v13H3zM3 7l9 6.5L21 7",
  x: "M4 4l16 16M20 4 4 20", link: "M4 4h16v16H4zM8 11v5M8 8v.1M12 16v-5M12 13c.5-2.5 4-2.5 4 .5V16"
};
let listing, busy = false, timer;

// All saved text and owner input enter the DOM as text nodes.
function el(tag, cls, ...children) {
  const item = document.createElement(tag);
  if (cls) item.className = cls;
  item.append(...children.flat().filter(v => v != null && v !== false));
  return item;
}
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const path = document.createElementNS(svg.namespaceURI, "path");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  path.setAttribute("d", paths[name]);
  svg.append(path);
  return svg;
}
function button(label, click, cls) {
  const b = el("button", cls, label);
  b.type = "button";
  b.onclick = click;
  return b;
}
function toast(text, action) {
  clearTimeout(timer);
  const box = $("toast");
  box.replaceChildren(text);
  if (action) box.append(action);
  box.hidden = false;
  timer = setTimeout(() => { box.hidden = true; }, 6000);
}
function external(url, label, cls) {
  if (!/^https?:\/\//i.test(url)) return null;
  const link = el("a", cls, label);
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}
const preview = () => toast("Demo only. External profiles and searches stay closed.");
function profile(url, label, cls) {
  return demo ? button(label, preview, cls || "preview") : external(url, label, cls);
}
function localDate(day, weekday = false) {
  return new Date(day + "T12:00:00Z").toLocaleDateString("en-US",
    {month: "long", day: "numeric", weekday: weekday ? "long" : undefined, timeZone: "UTC"});
}

async function run(task) {
  if (busy) return;
  busy = true;
  try {
    await task();
  } catch (error) {
    site.failed();
    if ($("dialog").open) $("problem").textContent = error.message;
    else if (site.unlocked) toast(error.message, button("Refresh", () => run(() => refresh())));
  } finally {
    busy = false;
  }
}
function openChoices(picks) {
  return picks.filter(j => !j.decision).filter(j => !j.closed);
}
async function refresh({reopen, decided} = {}) {
  listing = await site.request({action: "list"});
  const {picks, earlier, previous, day, due, empty} = listing;
  const remaining = openChoices(picks);
  const count = remaining.length;
  $("headline").textContent = !picks.length ? "No matches today." : count ?
    count + (count === 1 ? " job" : " jobs") + " to decide on" : "You're done for today";
  $("date").textContent = localDate(day, true);
  $("left").textContent = count || "";
  $("due").hidden = $("notice").hidden = !due;
  $("due").textContent = due || "";
  $("needs").textContent = due + (due === 1 ? " application needs" : " applications need") + " you";
  $("earlier").hidden = !earlier.length;
  $("rows").replaceChildren(...earlier.map(earlierRow));
  $("previous").hidden = !previous;
  if (previous) $("previous").replaceChildren(button(
    "Last decision: " + labels[previous.decision] + ", " + previous.title + " at " + previous.company,
    () => openEarlier(previous.id)));
  // A posting may have closed while the previous card was open.
  const nextEarlier = decided && decided.day !== day && openChoices(earlier)[0];
  const selected = [...picks, ...earlier].find(j => j.id === reopen) || nextEarlier || remaining[0]
    || picks.find(j => j.id === decided?.id) || picks.find(j => !j.closed);
  showCards(selected?.id);
  $("detail").replaceChildren();
  if (selected) await openJob(selected.id);
  else if (empty.includes("\n")) $("detail").append(el("p", "panel empty", empty.split("\n").slice(1).join("\n")));
}
function scores(job) {
  if (!job.work || !job.fit) return null;
  return el("span", "scores", "Work ", el("b", "", job.work), " Fit ", el("b", "", job.fit));
}
function showCards(id) {
  $("picks").replaceChildren(...listing.picks.map(job => {
    const status = labels[job.decision] || (job.closed ? "Closed" : "");
    const card = button(el("span", "muted small", job.company), () => run(() => openJob(job.id)), "pick");
    card.setAttribute("aria-pressed", String(job.id === id));
    card.append(el("strong", "", job.title));
    if (job.close) card.append(el("span", "close small", ["Close match", job.gap].filter(Boolean).join(" · ")));
    if (job.location) card.append(el("span", "muted small", job.location));
    card.append(el("span", "pay small" + (job.pay === "Pay not listed" ? " muted" : ""), job.pay),
      el("span", "row muted small", el("span", "", job.age.replace(/^Posted /, "")),
        status ? el("span", "done", status) : scores(job)));
    return card;
  }));
}
function earlierRow(job) {
  const yesterday = Date.parse(listing.day) - Date.parse(job.day) === 86400000;
  const note = (job.close ? "Close match " : "Picked ") + (yesterday ? "yesterday" : localDate(job.day))
    + (job.decision === "later" ? ". You chose Later." : ". Posting still open.");
  return el("div", "line", el("div", "", el("strong", "", job.title), el("p", "small muted", job.company)),
    el("p", "small muted", note), button("Open", () => openEarlier(job.id)));
}
function openEarlier(id) {
  run(async () => {
    await openJob(id);
    $("detail").scrollIntoView({block: "start"});
  });
}
function reasons(title, lines, gap) {
  if (!lines.length) return null;
  return el("div", gap ? "gap" : "", el("h3", "", title),
    el("ul", "", lines.map(item => el("li", "", icon(gap ? "alert" : "check"),
      el("span", "", gap ? item : item.line,
        item.excerpt && el("span", "excerpt muted small", "Your resume: " + item.excerpt))))));
}
function article(job) {
  const text = el("article", "panel read", el("p", "muted", job.company), el("h2", "", job.title),
    el("div", "facts", ...[job.location, job.pay, job.age].filter(Boolean).map(v => el("span", "", v)),
      scores(job), job.close && el("span", "close", "Close match")));
  if (job.why.length || job.gaps.length) {
    text.append(el("section", "why", reasons("Why it was picked", job.why),
      reasons("Check before applying", job.gaps, true)));
  }
  for (const {kind, heading, lines} of job.sections) {
    const bullets = ["required", "preferred", "duty"].includes(kind) && lines.length > 1;
    text.append(el("section", "", heading && el("h3", "", heading),
      bullets ? el("ul", "", lines.map(t => el("li", "", t))) : lines.map(t => el("p", "", t))));
  }
  return text;
}
async function openJob(id, person) {
  const job = await site.request({action: "detail", id});
  showCards(id);
  const rail = el("aside", "rail", decisions(job));
  if (!job.undoOnly && !job.final && job.decision !== "skip") {
    const index = Math.max(0, job.people.findIndex(p => p.id === person));
    rail.append(contact(job, index));
  }
  $("detail").replaceChildren(article(job), rail);
}

function modal(title, fields, submit) {
  const form = $("editor");
  $("prompt").textContent = title;
  $("fields").replaceChildren(...fields);
  $("problem").textContent = "";
  $("save").hidden = !submit;
  form.onsubmit = event => {
    event.preventDefault();
    if (submit) submit(Object.fromEntries(new FormData(form)));
  };
  $("dialog").showModal();
  form.querySelector("input,textarea,select,button").focus();
}
$("cancel").onclick = () => $("dialog").close();
function field(label, name, value = "", required = false) {
  const input = el(name === "note" ? "textarea" : "input");
  input.name = name;
  input.value = value;
  input.required = required;
  input.maxLength = {note: 500, profile: 400, name: 100, role: 150}[name] || 254;
  return el("label", "", label, input);
}
function undoButton(id, receipt) {
  if (!receipt) return null;
  return button("Undo", () => run(async () => {
    const data = await site.request({action: "undo", id, receipt});
    await refresh({reopen: id});
    toast(data.notice);
  }));
}
function decide(job, action, extra = {}) {
  const receipt = crypto.randomUUID();
  const save = async () => {
    const result = await site.request({action, id: job.id, receipt, ...extra});
    $("dialog").close();
    await refresh({decided: job});
    toast(result.notice, undoButton(job.id, result.undo));
    window.scrollTo(0, 0);
  };
  run(async () => {
    try { await save(); }
    catch (error) {
      if (!(error instanceof TypeError)) throw error;
      $("dialog").close();
      toast("Couldn’t confirm this save.", button("Retry", () => run(save)));
    }
  });
}
function decisions(job) {
  const closed = job.closed && el("p", "muted", "This posting is closed.");
  const undo = undoButton(job.id, job.undo);
  if (job.undoOnly || job.decision === "applied" || job.decision === "skip") {
    return el("div", "panel stack", closed, el("p", "done", labels[job.decision] + "."), undo);
  }
  const reasons = el("select");
  reasons.setAttribute("aria-label", "Skip this job");
  reasons.add(new Option("Skip", ""));
  reasons.options[0].hidden = true;
  for (const [key, label] of Object.entries(listing.reasons)) reasons.add(new Option(label, key));
  reasons.onchange = () => {
    const reason = reasons.value;
    reasons.value = "";
    if (reason === "other") {
      modal("Other skip reason", [field("Reason", "note", "", true)],
        data => decide(job, "skip", {reason, note: data.note}));
    } else if (reason) decide(job, "skip", {reason});
  };
  const apply = job.apply && external(job.apply.url, job.apply.label, "apply primary");
  if (apply) apply.append(icon("out"));
  return el("div", "panel stack", closed, apply, button("I applied", () => decide(job, "applied")),
    job.closed || job.decision === "later" ? reasons :
      el("div", "two", button("Later", () => decide(job, "later")), reasons), undo);
}

async function copyAddress(address, span) {
  try {
    await navigator.clipboard.writeText(address);
    toast("Email copied.");
  } catch {
    const range = document.createRange();
    range.selectNodeContents(span);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    toast("Press Ctrl+C to copy the email address.");
  }
}
function apollo(name, company) {
  if (demo) return preview();
  const text = name + " " + company;
  try {
    navigator.clipboard.writeText(text).then(() => toast("Name and company copied."),
      () => toast("Copy the name and company into Apollo."));
  } catch {
    toast("Copy the name and company into Apollo.");
  }
  window.open("https://app.apollo.io/", "_blank", "noopener,noreferrer");
}
function saveContact(job, person, action, data) {
  run(async () => {
    const result = await site.request({action, id: job.id, contact: person?.id, version: person?.version,
      receipt: crypto.randomUUID(), ...data});
    $("dialog").close();
    await openJob(job.id, person?.id);
    toast(result.notice);
  });
}
function contactField(job, person, key) {
  const address = key === "email";
  const label = address ? "email" : "X profile";
  const value = person[key];
  const end = el("span", "end");
  const main = el("span", "value");
  if (value) {
    if (address) {
      const span = site.emailAddress(value);
      main.append(span);
      end.append(button("Copy", () => copyAddress(value, span), "copy"));
    } else main.append(profile("https://x.com/" + person.x, "@" + person.x));
    if (person[key + "Added"]) main.append(el("span", "credit muted", "Added by you"));
  } else {
    main.append(el("span", "muted", "No " + label + " yet"));
    if (!address) end.append(profile("https://x.com/search?f=user&q=" +
      encodeURIComponent(person.name + " " + job.company), "Find", "quiet"));
  }
  const edit = value ? "Edit" : "Add";
  const control = button(edit, () => modal(edit + " " + label,
    [field(address ? "Email" : "X handle or profile URL", "value", value),
      el("p", "small muted", "Leave blank to clear.")],
    data => saveContact(job, person, "edit", {field: key, value: data.value})), "quiet");
  control.setAttribute("aria-label", edit + " " + label);
  end.append(control);
  return el("li", "", icon(address ? "mail" : "x"), main, end);
}
function contact(job, index) {
  const person = job.people[index];
  const add = () => modal("Add someone", [field("Name", "name", "", true), field("Role (optional)", "role"),
    field("LinkedIn URL (optional)", "profile"), field("Email (optional)", "email"),
    field("X handle or profile URL (optional)", "x")], data => saveContact(job, null, "add", data));
  if (!person) {
    const url = "https://www.linkedin.com/search/results/people/?keywords=" +
      encodeURIComponent(job.company + " " + job.team);
    return el("div", "panel", el("h3", "", "Contact"),
      el("p", "muted small absent", "No confirmed person for this team yet."),
      el("div", "stack", profile(url, "Search LinkedIn", "search"), button("Add someone", add)));
  }
  const initials = person.name.split(/\s+/).map(s => s.match(/\p{L}/u)?.[0]).filter(Boolean).slice(0, 2).join("");
  const choose = () => modal("How did you reach out?", ["LinkedIn", "Email", "X"].map(label =>
    button(label, () => saveContact(job, person, "contacted", {channel: label === "Email" ? "email" : label}))));
  const next = () => {
    if (job.people[index + 1]) panel.replaceWith(contact(job, index + 1));
    else add();
  };
  const links = el("ul", "reach small");
  if (person.profile) {
    const label = demo || person.profile.startsWith("https://www.linkedin.com/") ? "LinkedIn profile" : "Profile";
    links.append(el("li", "", icon("link"), profile(person.profile, label)));
  }
  links.append(contactField(job, person, "email"), contactField(job, person, "x"));
  const panel = el("div", "panel",
    el("div", "row person", el("div", "face", initials), el("div", "", el("h3", "", person.name),
      el("p", "small muted", [person.role, job.company].filter(Boolean).join(" · ")))),
    el("p", "small about", person.note),
    person.shared.length > 0 && el("p", "small", "Shared background: " + person.shared.join(", ")),
    links, el("div", "stack",
      el("div", "two", person.available ? button("I reached out", choose) : el("span", "done", "Reached out"),
        button("Someone else", next)),
      button("Find on Apollo", () => apollo(person.name, job.company), "quiet small")));
  return panel;
}

if (site.unlocked) run(() => refresh());
